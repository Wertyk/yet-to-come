import os
import stat
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path, PureWindowsPath

from ytc_contract.messages import FILE_BYTES

from ghost.application.ports import ToolRefused

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _filename(leaf: Path, number: int, limit: int) -> str:
    marker = "" if number == 1 else f"-{number}"
    stem, ending = leaf.stem, marker + leaf.suffix
    if limit < 0:
        return stem + ending
    if len(ending.encode()) >= limit:
        stem, ending = leaf.name, marker
    space = limit - len(ending.encode())
    return stem.encode()[:space].decode("utf-8", errors="ignore") + ending


class Disk:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve(strict=True)

    def _relative(self, path: str) -> Path:
        target = (self.root / path).resolve()
        if not target.is_relative_to(self.root):
            raise ToolRefused("Choose a path inside the folder of this life.")
        return target.relative_to(self.root)

    @contextmanager
    def _directory(self, path: Path) -> Generator[int]:
        # Follow in-folder links during resolution, then pin each directory while opening its child.
        fd = os.open(self.root, _DIRECTORY)
        try:
            for part in path.parts:
                child = os.open(part, _DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    def save(self, name: str, content: bytes) -> str:
        leaf = Path(PureWindowsPath(name).name)
        if leaf.name in {"", ".", ".."}:
            raise ToolRefused("The downloaded file needs a filename.")
        with self._directory(Path()) as root, suppress(FileExistsError):
            os.mkdir("files", mode=0o700, dir_fd=root)
        with self._directory(self._relative("files")) as folder:
            limit = os.fpathconf(folder, "PC_NAME_MAX")
            number = 1
            while True:
                candidate = _filename(leaf, number, limit)
                try:
                    fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=folder)
                    break
                except FileExistsError:
                    number += 1
            try:
                with os.fdopen(fd, "wb") as file:
                    file.write(content)
            except OSError:
                os.unlink(candidate, dir_fd=folder)
                raise
        return f"files/{candidate}"

    def read(self, path: str) -> bytes:
        relative = self._relative(path)
        if not relative.name:
            raise ToolRefused("Choose a regular file inside the folder of this life.")
        with self._directory(relative.parent) as parent:
            fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ToolRefused("Choose a regular file inside the folder of this life.")
            if info.st_size > FILE_BYTES:
                raise ToolRefused("Choose a file of at most 256 KiB.")
            data = file.read(FILE_BYTES + 1)
        if len(data) > FILE_BYTES:
            raise ToolRefused("Choose a file of at most 256 KiB.")
        return data
