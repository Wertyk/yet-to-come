"""Owner inbox built from get_received/get_sent_reply. The probe did not record CDN bytes or a second owner page."""

import re
from datetime import datetime
from typing import Any

import httpx

from tests.adapters.support import body, response, route

OWNER = "owner@inbox.example"
FAMILY = "family@inbox.example"
MESSAGES = f"/v0/inboxes/{OWNER}/messages"
INCOMING = "<msg-e0ef@mail.example>"
REPLY = "<msg-ec10@mail.example>"


class MailService:
    def __init__(self) -> None:
        self.letters = [body("agentmail/get_received"), body("agentmail/get_sent_reply")]
        self.requests: list[httpx.Request] = []
        self.download_url: str = body("agentmail/get_attachment")["download_url"]
        self.content = bytes(range(25))
        self.page_size = 100
        self.redirect: str | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "cdn.agentmail.to":
            if self.redirect is not None:
                return httpx.Response(302, headers={"Location": self.redirect})
            return httpx.Response(200, content=self.content)
        path = route(request)
        if path == MESSAGES:
            return self.page(request)
        mid, _, attachment = path.removeprefix(MESSAGES + "/").partition("/attachments/")
        assert request.method == "GET"
        if attachment:
            info = next(
                a
                for m in self.letters
                if m["message_id"] == mid
                for a in m.get("attachments", [])
                if a["attachment_id"] == attachment
            )
            return httpx.Response(
                200, json={**body("agentmail/get_attachment"), **info, "download_url": self.download_url}
            )
        for letter in self.letters:
            if letter["message_id"] == mid:
                return httpx.Response(200, json=letter)
        return response("agentmail/get_missing")

    def page(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        rows = sorted(self.letters, key=lambda m: m["timestamp"], reverse=params.get("ascending") != "true")
        if (after := params.get("after")) is not None:
            if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", after):
                return httpx.Response(400, json={"code": "validation_error", "message": "Invalid after timestamp"})
            cutoff = datetime.fromisoformat(after)
            rows = [m for m in rows if datetime.fromisoformat(m["timestamp"]) > cutoff]
        if params.get("include_spam") != "true":
            rows = [m for m in rows if "spam" not in m["labels"]]
        labels = params.get_list("labels")
        rows = [m for m in rows if set(labels).issubset(m["labels"])]
        offset = int(params.get("page_token", "0").removeprefix("page-token-"))
        size = min(self.page_size, int(params.get("limit", 100)))
        page = [
            {k: v for k, v in m.items() if k not in {"text", "html", "extracted_text", "extracted_html"}}
            for m in rows[offset : offset + size]
        ]
        data: dict[str, Any] = {**body("agentmail/list"), "count": len(page), "messages": page}
        if offset + size < len(rows):
            data.update(limit=size, next_page_token=f"page-token-{offset + size}")
        return httpx.Response(200, json=data)
