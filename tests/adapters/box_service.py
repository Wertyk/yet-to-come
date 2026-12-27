"""Stateful folder listings and downloads derived from the probe's single folder and file."""

import json
from email import policy
from email.parser import BytesParser
from typing import Any

import httpx

from tests.adapters.support import body, route
from tests.application.fakes import digest


class BoxService:
    def __init__(self) -> None:
        self.nodes: dict[str, dict[str, Any]] = {}
        self.contents: dict[str, bytes] = {}
        self.requests: list[tuple[str, str]] = []
        self.page_size = 1000

    def add(self, parent: str, kind: str, name: str, content: bytes = b"") -> str:
        identifier = str(len(self.requests) + len(self.nodes) + 1)
        self.nodes[identifier] = {
            "id": identifier,
            "etag": "0",
            "type": kind,
            "name": name,
            "parent": parent,
            "sha1": digest(content),
            "size": len(content),
        }
        self.contents[identifier] = content
        return identifier

    def version(self, identifier: str, content: bytes) -> None:
        item = self.nodes[identifier]
        item.update(etag=str(int(item["etag"]) + 1), sha1=digest(content), size=len(content))
        self.contents[identifier] = content

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "files.box.example":
            return httpx.Response(200, content=self.contents[request.url.path.strip("/")])
        path = route(request)
        self.requests.append((request.method, path))
        if path.startswith("/2.0/folders/") and path.endswith("/items"):
            parent = path.split("/")[3]
            fields = request.url.params["fields"].split(",")
            assert fields == ["id", "type", "name", "sha1", "size", "etag"]
            assert request.url.params["limit"] == "1000"
            offset = int(request.url.params.get("offset", "0"))
            children = [v for v in self.nodes.values() if v["parent"] == parent]
            return httpx.Response(
                200,
                json={
                    **body("box/folder_items"),
                    "entries": [
                        {k: v for k, v in item.items() if k in fields}
                        for item in children[offset : offset + self.page_size]
                    ],
                    "offset": offset,
                    "limit": self.page_size,
                    "total_count": len(children),
                },
            )
        if path.startswith("/2.0/files/") and path.endswith("/content"):
            identifier = path.split("/")[3]
            if identifier not in self.nodes:
                return httpx.Response(404, json={"message": "File not found"})
            return httpx.Response(302, headers={"Location": f"https://files.box.example/{identifier}"})
        assert request.method == "POST"
        if path == "/2.0/folders":
            attributes = json.loads(request.content)
            parent, name = attributes["parent"]["id"], attributes["name"]
            existing = self.child(parent, name)
            if existing:
                data = body("box/folder_conflict")
                data["context_info"]["conflicts"] = [{**existing, "parent": {"id": parent}}]
                return httpx.Response(409, json=data)
            identifier = self.add(parent, "folder", name)
            return httpx.Response(201, json={**body("box/folder_create"), "id": identifier, "name": name})
        assert path.startswith("/upload/files/")
        assert path.endswith("/content")
        mime = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + request.headers["Content-Type"].encode() + b"\r\n\r\n" + request.content
        )
        attrs, file = mime.iter_parts()
        assert [p.get_param("name", header="content-disposition") for p in (attrs, file)] == ["attributes", "file"]
        raw = attrs.get_payload(decode=True)
        assert isinstance(raw, bytes)
        attributes = json.loads(raw)
        content = file.get_payload(decode=True)
        assert isinstance(content, bytes)
        if path == "/upload/files/content":
            parent, name = attributes["parent"]["id"], attributes["name"]
            existing = self.child(parent, name)
            if existing:
                data = body("box/file_conflict")
                # The conflict includes the current digest and etag but can omit size.
                data["context_info"]["conflicts"] = {k: v for k, v in existing.items() if k not in {"parent", "size"}}
                return httpx.Response(409, json=data)
            identifier = self.add(parent, "file", name, content)
            data = body("box/file_upload")
        else:
            identifier = path.split("/")[3]
            if identifier not in self.nodes:
                return httpx.Response(404, json={"message": "File not found"})
            match = request.headers.get("If-Match")
            if match is not None and match != self.nodes[identifier]["etag"]:
                return httpx.Response(412, json={"code": "precondition_failed", "status": 412})
            self.version(identifier, content)
            data = body("box/file_new_version")
        data["entries"][0].update(self.nodes[identifier], parent={"id": self.nodes[identifier]["parent"]})
        return httpx.Response(201, json=data)

    def child(self, parent: str, name: str) -> dict[str, Any] | None:
        return next(
            (v for v in self.nodes.values() if v["parent"] == parent and v["name"].casefold() == name.casefold()), None
        )
