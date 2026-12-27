"""Check files or all revisions reachable from a repository's refs before publication."""

import argparse
import codecs
import html
import json
import os
import re
import shutil
import subprocess
import sys
import zlib
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import unquote, urlsplit

MAX_BYTES = 5_000_000
SKIP = {".git", ".venv", "__pycache__", ".ruff_cache", ".pytest_cache", ".ty_cache", ".import_linter_cache"}
EMAIL = re.compile(r'(?<![\w.+%-])([\w.+%-]+|"[^"\r\n]+")@([\w-]+(?:\.[\w-]+)+)')
EXAMPLES = {"example.com", "example.net", "example.org"}
# This invented mailbox tests replacement of an AgentMail address with a public alias.
FIXTURE = "holiday-family-482" + "@agentmail.to"
CYRILLIC = re.compile(
    r"[\U00000400-\U0000052f\U00001c80-\U00001c8f\U00002de0-\U00002dff"
    r"\U0000a640-\U0000a69f\U0001e030-\U0001e08f]"
)
HOME = re.compile(r"(?i)(?<![\w.-])(?:/(?:Users|home|root)/|[a-z]:\\+Users\\+)[\w.-]+")
# The fixed Sprite installation prefix is part of the deployment contract.
INSTALL = re.compile(r"/home/" r"sprite/ytc(?![\w.-])")
INSTALL_FILES = {
    "README.md",
    "scripts/check_seal.sh",
    "scripts/install_release.sh",
    "scripts/provision.sh",
    "scripts/seal_probes.py",
    "packages/keeper/src/keeper/adapters/settings.py",
    "tests/provision/first-run.txt",
    "tests/provision/fly_stub.py",
}
# Keep the original synthetic command in the measurement, including its generic scratch directory.
SCRATCH = "mkdir -p /home/" + "user/work 2>/dev/null; echo ok"
VALUE = r"""['"]?\s*[:=]\s*['"]?[a-z0-9_./+=-]{8,}"""
PATTERNS = {
    "invitation link": r"/invite/[a-z0-9_-]{16,}",
    "Fly token": r"\b(?:FlyV1\s+|f[mo][12]_|fly[_-])[a-z0-9_./+=-]{16,}",
    "AgentMail key": r"\b(?:am[_-]|agentmail[_-])[a-z0-9_-]{16,}",
    "Ollama key": r"\bollama[_-][a-z0-9_.-]{16,}",
    "Box token": r"\bbox[_-][a-z0-9_-]{16,}",
    "GitHub token": r"\b(?:gh[pousr]_|github_pat_)[a-z0-9_]{12,}",
    "bearer token": r"\bbearer\s+[a-z0-9_./+=-]{16,}",
    "private key": r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----",
    "connector ID": (
        r"\bconn[_-][a-z0-9_-]{6,}|\b(?:connector|connection)[_-]id"
        + VALUE
        + r"|\b(?:ytc_)?(?:agentmail|box|ollama)_connector"
        + VALUE
        + r"|/v1/gateway/(?:agentmail|box|ollama)/[a-z0-9_-]{8,}"
    ),
}
for provider in ("Fly", "AgentMail", "Ollama", "Box", "GitHub"):
    PATTERNS[provider + " API key or token"] = (
        rf"\b{provider}[_-](?:api[_-]?key|(?:api_|access_|refresh_|developer_)?token|client_secret)" + VALUE
    )
CHECKS = [(reason, re.compile(pattern, re.I)) for reason, pattern in PATTERNS.items()]
JSON_ESCAPE = re.compile(r'\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt])')
PROVIDER_FIELD = re.compile(r'"(connections|organization_id|org_id|inbox_id|pod_id)"\s*:\s*')
FIXTURE_IDS = {
    "organization_id": ("pod_id-1",),
    "pod_id": ("pod_id-1",),
    "inbox_id": ("owner@inbox.example", "family@inbox.example"),
}


def provider_ids(text: str) -> Iterator[tuple[int, str]]:
    # Decode just the field value so a catalogue pasted into a commit message counts too.
    decoder = json.JSONDecoder()
    for field in PROVIDER_FIELD.finditer(text):
        try:
            value, _ = decoder.raw_decode(text, field.end())
        except ValueError, RecursionError:
            continue
        key = field[1]
        if key == "connections":
            if isinstance(value, list) and any(
                isinstance(entry, dict) and "provider" in entry and "id" in entry for entry in value
            ):
                yield text.count("\n", 0, field.start()) + 1, "connector ID"
        elif value not in (None, "", *FIXTURE_IDS.get(key, ())):
            yield text.count("\n", 0, field.start()) + 1, key


def allowed(match: re.Match[str], path: str, *, commit: bool) -> bool:
    local, domain = (part.casefold() for part in match.groups())
    if domain.endswith(".example") or domain in EXAMPLES:
        return True
    if commit and (local in {"noreply", "no-reply"} or domain == "users.noreply.github.com"):
        return True
    return path == "tests/adapters/test_commit.py" and match[0].casefold() == FIXTURE


def png_metadata(kind: bytes, chunk: bytes, limit: int) -> bytes:
    if kind not in (b"zTXt", b"iTXt", b"iCCP"):
        return chunk
    _, _, body = chunk.partition(b"\0")
    if kind == b"iTXt":
        if not body.startswith(b"\1\0"):
            return chunk
        body = body[2:].partition(b"\0")[2].partition(b"\0")[2]
    else:
        body = body[1:]
    try:
        plain = zlib.decompressobj().decompress(body, limit + 1)
    except zlib.error:
        return chunk
    return chunk[: -len(body)] + plain


def media_metadata(data: bytes) -> bytes:
    """Skip compressed samples only in recognised containers. Keep unknown data intact."""
    meta = bytearray()
    png = data.startswith(b"\x89PNG\r\n\x1a\n")
    if png or (data.startswith(b"RIFF") and data[8:12] == b"WEBP"):
        pos = 8 if png else 12
        while pos + 8 <= len(data):
            first, second = data[pos : pos + 4], data[pos + 4 : pos + 8]
            kind, size = (second, int.from_bytes(first)) if png else (first, int.from_bytes(second, "little"))
            start = pos + 8
            pos = start + size + (4 if png else size % 2)
            if pos > len(data):
                return data
            if png and kind != b"IDAT":
                meta.extend(png_metadata(kind, data[start : start + size], MAX_BYTES - len(meta)) + b"\0")
                if len(meta) > MAX_BYTES or kind == b"IEND":
                    break
            elif not png and kind in (b"EXIF", b"XMP ", b"ICCP"):
                meta.extend(data[start : start + size] + b"\0")
        meta.extend(data[pos:])
    elif data.startswith(b"\xff\xd8\xff"):
        pos = 2
        # Skip entropy-coded scans (including escaped FFs and restart markers).
        marker = re.compile(rb"\xff([^\x00\xff\xd0-\xd7])")
        while match := marker.search(data, pos):
            if match[1] == b"\xd9":
                meta.extend(data[match.end() :])
                break
            start = match.end()
            pos = start + int.from_bytes(data[start : start + 2])
            if pos < start + 2 or pos > len(data):
                return data
            if b"\xe0" <= match[1] <= b"\xef" or match[1] == b"\xfe":
                meta.extend(data[start + 2 : pos] + b"\0")
    elif data.startswith(b"ID3") or re.match(rb"\xff[\xfb\xfa\xf3\xf2\xe3\xe2]", data):
        pos = 0
        while data.startswith(b"ID3", pos):
            header = data[pos : pos + 10]
            if len(header) < 10 or header[3] not in (2, 3, 4) or max(header[6:]) >= 128:
                return data
            size = 0
            for byte in header[6:]:
                size = size * 128 + byte
            pos += 10 + size
        meta.extend(data[:pos])
        if data[-128:-125] == b"TAG":
            meta.extend(data[-128:])
    else:
        return data
    # Decode runs of UTF-16 in ID3 and EXIF without joining null-separated metadata fields.
    return re.sub(rb"(?:[ -~]\0){3,}[ -~]?", lambda match: b"\0" + match[0].replace(b"\0", b""), bytes(meta))


def inspect(path: str, data: bytes, *, commit: bool = False) -> Iterator[tuple[int, str]]:
    data = media_metadata(data)
    if len(data) > MAX_BYTES:
        yield 1, "metadata exceeds 5 MB"
        return
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        text = data.decode("utf-32", "replace")
    elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = data.decode("utf-16", "replace")
    else:
        text = data.decode("utf-8", "replace")
    binary = "\0" in text
    if binary:
        text = re.sub(r"[^\x20-\x7e\n]+", " ", text)
    seen = set()
    for _ in range(3):
        for issue in inspect_text(path, text, binary=binary, commit=commit):
            if issue not in seen:
                seen.add(issue)
                yield issue
        decoded = JSON_ESCAPE.sub(lambda match: json.loads(f'"{match[0]}"'), html.unescape(unquote(text)))
        if text == decoded:
            break
        text = decoded


def inspect_text(path: str, text: str, *, binary: bool, commit: bool) -> Iterator[tuple[int, str]]:
    if commit or path == "tag" or path.lower().endswith(".json") or text.lstrip("\ufeff \r\n\t").startswith(("{", "[")):
        yield from provider_ids(text)
    if not binary and not path.startswith("tests/") and (match := CYRILLIC.search(text)):
        yield text.count("\n", 0, match.start()) + 1, "Cyrillic text"
    for match in EMAIL.finditer(text):
        if binary and not match[2].rsplit(".", 1)[-1].isalpha():
            continue
        if not allowed(match, path, commit=commit):
            yield text.count("\n", 0, match.start()) + 1, "email address"
    for match in HOME.finditer(text):
        if path in INSTALL_FILES and INSTALL.match(text, match.start()):
            continue
        if path == "evaluation/results/first/mia-1.json" and text.startswith(SCRATCH, match.start() - len("mkdir -p ")):
            continue
        yield text.count("\n", 0, match.start()) + 1, "absolute home path"
    for reason, pattern in CHECKS:
        if match := pattern.search(text):
            yield text.count("\n", 0, match.start()) + 1, reason


def check(path: str, data: bytes | None, revision: str = "", *, commit: bool = False) -> int:
    prefix = f"{revision[:12]}:" if revision else ""
    if not commit and any(inspect(path, os.fsencode(path))):
        sys.stderr.write(f"{prefix}[redacted]: private file name\n")
        return 1
    if data is None:
        sys.stderr.write(f"{prefix}{path}: exceeds 5 MB\n")
        return 1
    if data.startswith(b"SQLite format 3\0") or re.search(r"\.sqlite3?(?:-[^/]*|\.lock)$", path, re.I):
        sys.stderr.write(f"{prefix}{path}: SQLite database, journal or lock\n")
        return 1
    issues = 0
    for line, reason in inspect(path, data, commit=commit):
        sys.stderr.write(f"{prefix}{path}:{line}: {reason}\n")
        issues += 1
    return issues


def files(root: Path) -> Iterator[Path]:
    if root.is_symlink() or not root.is_dir():
        yield root
        return
    for child in sorted(root.iterdir()):
        if child.name not in SKIP:
            yield from files(child)


def tree(root: Path) -> int:
    issues = 0
    for path in files(root):
        try:
            name = path.absolute().relative_to(Path.cwd())
        except ValueError:
            name = path.relative_to(root) if root.is_dir() else Path(path.name)
        if path.is_symlink():
            data = os.fsencode(os.readlink(path))
        else:
            data = path.read_bytes() if path.stat().st_size <= MAX_BYTES else None
        issues += check(name.as_posix(), data)
    return issues


def release_links(data: bytes) -> int:
    links = re.findall(r"\[([^\]\n]+)\]\(([^)\n]*)\)", data.decode("utf-8", "replace"))
    issues = 0
    for _, target in links:
        if re.search(r"\b(?:[A-Z][A-Z0-9_]*_(?:URL|LINK)|TODO|TBD|PLACEHOLDER)\b", unquote(target)):
            sys.stderr.write("README.md: placeholder link\n")
            issues += 1
    for name in ("Demo", "Video", "Code"):
        targets = [target for label, target in links if label.casefold() == name.casefold()]
        if not targets or not all(absolute_https(target) for target in targets):
            sys.stderr.write(f"README.md: {name} needs an absolute HTTPS link\n")
            issues += 1
    return issues


def absolute_https(target: str) -> bool:
    try:
        url = urlsplit(target)
        return url.scheme == "https" and bool(url.hostname) and url.port != 0 and not re.search(r"[\s<>\\]", target)
    except ValueError:
        return False


def history(repository: Path, *, release: bool = False) -> int:
    git = shutil.which("git")
    if not git:
        raise OSError("Git unavailable")

    def read(*args: str) -> bytes:
        return subprocess.check_output(  # noqa: S603
            [git, "--no-replace-objects", "-C", str(repository), *args], stderr=subprocess.DEVNULL
        )

    # Earlier revisions can legitimately predate publication.
    issues = release_links(read("cat-file", "blob", "HEAD:README.md")) if release else 0
    # Annotated tags have their own message and tagger identity outside the commit graph.
    for ref in read("for-each-ref", "--format=%(objecttype) %(objectname)", "refs/tags").decode().splitlines():
        kind, oid = ref.split()
        if kind == "tag":
            issues += check("tag", read("cat-file", "tag", oid), oid)
    # A blob can move from tests to a public page. Its name matters as much as its content.
    seen: set[tuple[bytes, bytes]] = set()
    for revision in read("rev-list", "--all").decode().splitlines():
        issues += check("commit", read("cat-file", "commit", revision), revision, commit=True)
        for entry in read("ls-tree", "-rlz", revision).split(b"\0"):
            if not entry:
                continue
            meta, name = entry.split(b"\t", 1)
            _, entry_kind, blob, size = meta.split()
            if entry_kind != b"blob" or (blob, name) in seen:
                continue
            seen.add((blob, name))
            data = read("cat-file", "blob", blob.decode()) if int(size) <= MAX_BYTES else None
            issues += check(os.fsdecode(name), data, revision)
    return issues


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", type=Path)
    parser.add_argument("--history", type=Path, metavar="REPOSITORY")
    parser.add_argument("--release", action="store_true", help="Require final README links (at HEAD for --history).")
    args = parser.parse_args()
    if args.history and args.paths:
        parser.error("Pass either paths or --history.")
    try:
        if args.history:
            issues = history(args.history, release=args.release)
        else:
            paths = args.paths or [Path(".")]
            issues = sum(tree(path) for path in paths)
            if args.release:
                readmes = [path / "README.md" if path.is_dir() else path for path in paths]
                found = [path for path in readmes if path.name == "README.md" and path.is_file()]
                if not found:
                    sys.stderr.write("Missing README.md for release\n")
                    return 1
                issues += sum(release_links(path.read_bytes()) for path in found)
    except OSError, subprocess.CalledProcessError:
        sys.stderr.write("Could not read all requested files or Git history.\n")
        return 2
    if issues:
        return 1
    sys.stdout.write("Public check passed.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
