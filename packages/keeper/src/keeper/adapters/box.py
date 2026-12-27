import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from hashlib import sha1
from urllib.parse import quote

from pydantic import BaseModel, Field
from ytc_contract.messages import FILE_BYTES

from keeper.adapters.gateway import Gateway, Multipart, ReadFailure, WriteRejected
from keeper.application.errors import DeliveryUnknown
from keeper.domain.world import StoredFile, check_path, path_key


class _Parent(BaseModel):
    id: str


class _Item(BaseModel):
    parent: _Parent | None = None
    type: str
    id: str = Field(min_length=1)
    name: str
    sha1: str | None = None
    size: int | None = Field(default=None, ge=0)
    etag: str | None = None

    def file(self, path: str) -> StoredFile:
        if self.type != "file" or not self.sha1 or self.size is None or not self.etag:
            raise ValueError("Missing file metadata.")
        return StoredFile(self.id, path, self.sha1, self.size, etag=self.etag)


class _Page(BaseModel):
    entries: list[_Item]
    offset: int = Field(ge=0)
    limit: int = Field(gt=0)
    total_count: int = Field(ge=0)


class _Conflicts(BaseModel):
    conflicts: _Item | list[_Item]


class _Conflict(BaseModel):
    context_info: _Conflicts

    @staticmethod
    def item(data: bytes, kind: str, name: str) -> _Item:
        conflicts = _Conflict.model_validate_json(data).context_info.conflicts
        items = conflicts if isinstance(conflicts, list) else [conflicts]
        for item in items:
            if item.type == kind and path_key(item.name) == path_key(name):
                return item
        raise ValueError("Another kind of item occupies the name.")


class _Upload(BaseModel):
    entries: list[_Item] = Field(min_length=1, max_length=1)


@dataclass(frozen=True, slots=True)
class _Folder:
    id: str
    path: str


@dataclass
class _Index:
    directories: dict[str, _Folder] = field(default_factory=lambda: {"": _Folder("0", "")})
    files: dict[str, StoredFile] = field(default_factory=dict)


def _join(parent: str, name: str) -> str:
    return f"{parent}/{name}" if parent else name


class _Tree:
    def __init__(self, gateway: Gateway, root: str, *, exclude: str | None = None, limit: int = FILE_BYTES) -> None:
        if root:
            check_path(root)
        self._gateway = gateway
        self._root = root
        self._exclude = path_key(exclude) if exclude else None
        self._limit = limit
        self._depth = len(root.split("/")) if root else 0
        self._slots = asyncio.Semaphore(5)
        self._index = _Index()

    def _check(self, path: str) -> None:
        check_path(path)
        if path_key(path.partition("/")[0]) == self._exclude:
            raise ValueError("The book is outside the world.")

    def _relative(self, path: str) -> str:
        return "/".join(path.split("/")[self._depth :])

    async def _pages(self, parent: _Folder) -> AsyncIterator[_Page]:
        offset = 0
        while True:
            page = await self._gateway.read_json(
                "list a Box folder",
                f"/2.0/folders/{quote(parent.id, safe='')}/items",
                _Page.model_validate_json,
                params={"fields": "id,type,name,sha1,size,etag", "limit": "1000", "offset": str(offset)},
            )
            if page.offset != offset or (not page.entries and offset < page.total_count):
                raise ReadFailure(
                    "Could not list a Box folder. The page did not advance.", operation="list a Box folder"
                )
            yield page
            offset += page.limit
            if offset >= page.total_count:
                return

    async def _scan(self) -> _Index:
        index = _Index()
        count = 0

        async def children(parent: _Folder) -> list[_Item]:
            nonlocal count
            entries = []
            async with self._slots:
                async for page in self._pages(parent):
                    count += len(page.entries)
                    if count > 2000 or page.total_count > 2000:
                        raise ReadFailure("Cannot list more than 2000 Box entries.", operation="list a Box folder")
                    entries.extend(page.entries)
            return entries

        async def find_folder(parent: _Folder, name: str) -> _Item | None:
            nonlocal count
            async with self._slots:
                async for page in self._pages(parent):
                    for item in page.entries:
                        count += 1
                        if count > 2000:
                            raise ReadFailure(
                                "Cannot search more than 2000 Box entries for the configured root.",
                                operation="find the Box root",
                            )
                        if item.type == "folder" and path_key(item.name) == path_key(name):
                            return item
            return None

        def directory(parent: _Folder, item: _Item) -> _Folder:
            folder = _Folder(item.id, _join(parent.path, item.name))
            index.directories[path_key(folder.path)] = folder
            return folder

        root = index.directories[""]
        for part in self._root.split("/") if self._root else ():
            found = await find_folder(root, part)
            if found is None:
                return index
            root = directory(root, found)
        # Entries outside the configured root do not consume its listing budget.
        count = 0
        level = [root]
        while level:
            following = []
            for start in range(0, len(level), 5):
                parents = level[start : start + 5]
                pages = await asyncio.gather(*(children(folder) for folder in parents))
                for parent, items in zip(parents, pages, strict=True):
                    for item in items:
                        if parent == root and path_key(item.name) == self._exclude:
                            continue
                        if item.type not in {"file", "folder"}:
                            continue
                        try:
                            check_path(item.name)
                            if "/" in item.name:
                                raise ValueError("Invalid path segment.")
                            if item.type == "folder":
                                following.append(directory(parent, item))
                            else:
                                file = item.file(self._relative(_join(parent.path, item.name)))
                                index.files[path_key(file.path)] = file
                        except ValueError:
                            raise ReadFailure(
                                "Could not list a Box folder. Invalid item metadata.", operation="list a Box folder"
                            ) from None
            level = following
        return index

    async def _snapshot(self) -> _Index:
        try:
            return await self._scan()
        except ReadFailure as error:
            if error.status != 404:
                raise
        # A folder could disappear between listing its parent and reading its items.
        return await self._scan()

    async def _refresh(self) -> _Index:
        self._index = await self._snapshot()
        return self._index


class FileReader(_Tree):
    async def files(self) -> tuple[StoredFile, ...]:
        index = await self._refresh()
        return tuple(sorted(index.files.values(), key=lambda f: path_key(f.path)))

    async def folders(self) -> tuple[str, ...]:
        index = await self._snapshot()
        return tuple(sorted((p for f in index.directories.values() if (p := self._relative(f.path))), key=path_key))

    async def read(self, path: str) -> bytes:
        self._check(path)
        key = path_key(path)
        if key not in self._index.files:
            await self._refresh()
        for attempt in range(2):
            file = self._index.files.get(key)
            if file is None:
                raise ReadFailure("Could not read a file. It is missing from the Box listing.", operation="read a file")
            try:
                content = await self._gateway.download(
                    "read a file", f"/2.0/files/{quote(file.id, safe='')}/content", self._limit
                )
            except ReadFailure as error:
                if attempt or error.status != 404:
                    raise
                await self._refresh()
            else:
                if sha1(content, usedforsecurity=False).hexdigest() != file.sha1.casefold():
                    raise ReadFailure(
                        "Could not read a file. Its SHA-1 differs from the Box listing.", operation="read a file"
                    )
                return content
        raise AssertionError("Unreachable file read")


class FileWriter(_Tree):
    @staticmethod
    def _folder_receipt(data: bytes, name: str) -> _Item:
        item = _Item.model_validate_json(data)
        if item.type != "folder" or path_key(item.name) != path_key(name):
            raise ValueError("The created folder differs.")
        return item

    async def _directory(self, path: str) -> _Folder:
        parent = self._index.directories[""]
        for part in path.split("/") if path else ():
            key = path_key(_join(parent.path, part))
            existing = self._index.directories.get(key)
            if existing is None:
                item = await self._gateway.write_json(
                    "create a folder",
                    "/2.0/folders",
                    lambda data, name=part: self._folder_receipt(data, name),
                    json={"name": part, "parent": {"id": parent.id}},
                    conflict=lambda data, name=part: _Conflict.item(data, "folder", name),
                )
                existing = _Folder(item.id, _join(parent.path, item.name))
                self._index.directories[key] = existing
            parent = existing
        return parent

    async def _with_current_ids[T](self, write: Callable[[], Awaitable[T]]) -> T:
        await self._refresh()
        try:
            return await write()
        except WriteRejected as error:
            if error.status != 404:
                raise
        await self._refresh()
        return await write()

    async def create_folder(self, path: str) -> None:
        self._check(path)
        await self._with_current_ids(lambda: self._directory(_join(self._root, path)))

    async def put(self, path: str, content: bytes, *, replace_ids: frozenset[str] | None = None) -> StoredFile:
        self._check(path)
        return await self._with_current_ids(lambda: self._put(path, content, replace_ids))

    async def put_if_unchanged(self, path: str, content: bytes, previous_sha1: str | None) -> StoredFile:
        self._check(path)
        allowed = frozenset({previous_sha1}) if previous_sha1 is not None else frozenset()
        return await self._with_current_ids(lambda: self._put(path, content, None, allowed))

    async def _put(
        self,
        path: str,
        content: bytes,
        replace_ids: frozenset[str] | None,
        replace_digests: frozenset[str] | None = None,
    ) -> StoredFile:
        directory, _, name = path.rpartition("/")
        parent = await self._directory(_join(self._root, directory) if directory else self._root)
        checksum = sha1(content, usedforsecurity=False).hexdigest()

        def receipt(data: bytes, expected_id: str | None = None) -> StoredFile:
            item = _Upload.model_validate_json(data).entries[0]
            if item.parent is not None and item.parent.id != parent.id:
                raise ValueError("The uploaded file is in a different folder.")
            if expected_id is not None and item.id != expected_id:
                raise ValueError("The version belongs to a different file.")
            if path_key(item.name) != path_key(name):
                raise ValueError("The uploaded name differs.")
            file = item.file(self._relative(_join(parent.path, item.name)))
            if file.sha1.casefold() != checksum or file.size != len(content):
                raise ValueError("The uploaded contents differ.")
            return file

        def parts(attributes: dict[str, object]) -> Multipart:
            return [
                ("attributes", (None, json.dumps(attributes))),
                ("file", (name, content, "application/octet-stream")),
            ]

        key = path_key(path)
        known = self._index.files.get(key)
        if known is None:
            result = await self._gateway.write_json(
                "upload a file",
                "/upload/files/content",
                receipt,
                files=parts({"name": name, "parent": {"id": parent.id}}),
                conflict=lambda data: _Conflict.item(data, "file", name),
            )
            if isinstance(result, StoredFile):
                self._index.files[key] = result
                return result
            if result.parent is not None and result.parent.id != parent.id:
                raise DeliveryUnknown("The conflicting file is in a different folder.")
            identifier, spelling = result.id, result.name
            etag, digest, size = result.etag, result.sha1, result.size
        else:
            identifier, spelling = known.id, known.path.rpartition("/")[2]
            etag, digest, size = known.etag, known.sha1, known.size
        if replace_ids is not None and identifier not in replace_ids:
            raise ValueError("An unmanaged file occupies a seed path.")
        if not etag or etag == "*" or not digest:
            raise DeliveryUnknown("Missing Box file version metadata.")
        if digest.casefold() == checksum:
            # A creation conflict may omit size. Its digest identifies our completed upload.
            if size is not None and size != len(content):
                raise DeliveryUnknown("The file size differs.")
            actual = self._relative(_join(parent.path, spelling))
            file = StoredFile(identifier, actual, checksum, len(content), etag=etag)
        else:
            if replace_digests is not None and digest.casefold() not in replace_digests:
                raise DeliveryUnknown("The file changed before the upload.")
            file = await self._gateway.write_json(
                "upload a file version",
                f"/upload/files/{quote(identifier, safe='')}/content",
                lambda data: receipt(data, identifier),
                files=parts({"name": spelling}),
                if_match=etag,
            )
        self._index.files[key] = file
        return file
