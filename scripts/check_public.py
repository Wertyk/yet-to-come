"""Check files or all revisions reachable from a repository's refs before publication."""

import argparse
import codecs
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

MAX_BYTES = 5_000_000
SKIP = {".git", ".venv", "__pycache__", ".ruff_cache", ".pytest_cache", ".ty_cache", ".import_linter_cache"}
EMAIL = re.compile(r'(?<![\w.+%-])([\w.+%-]+|"[^"\r\n]+")@([\w-]+(?:\.[\w-]+)+)')
EXAMPLES = {"example.com", "example.net", "example.org"}
# This invented mailbox tests replacement of an AgentMail address with a public alias.
FIXTURE = "holiday-family-482" + "@agentmail.to"
CYRILLIC = re.compile(r"[\U00000400-\U0000052f\U00001c80-\U00001c8f\U00002de0-\U00002dff\U0000a640-\U0000a69f\U0001e030-\U0001e08f]")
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


def allowed(match: re.Match[str], path: str, *, commit: bool) -> bool:
    local, domain = (part.casefold() for part in match.groups())
    if domain.endswith(".example") or domain in EXAMPLES:
        return True
    if commit and (local in {"noreply", "no-reply"} or domain == "users.noreply.github.com"):
        return True
    return path == "tests/adapters/test_commit.py" and match[0].casefold() == FIXTURE


def inspect(path: str, data: bytes, *, commit: bool = False) -> Iterator[tuple[int, str]]:
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        text = data.decode("utf-32", "replace")
    elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = data.decode("utf-16", "replace")
    else:
        text = data.decode("utf-8", "replace")
    # Also look for ASCII secrets in binary assets. Random bytes are not Cyrillic prose.
    binary = "\0" in text
    if binary:
        text = re.sub(r"[^\x20-\x7e\n]+", " ", text)
    elif not path.startswith("tests/") and (match := CYRILLIC.search(text)):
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


def history(repository: Path) -> int:
    git = shutil.which("git")
    if not git:
        raise OSError("Git unavailable")

    def read(*args: str) -> bytes:
        return subprocess.check_output(  # noqa: S603
            [git, "--no-replace-objects", "-C", str(repository), *args], stderr=subprocess.DEVNULL
        )

    issues = 0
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
    args = parser.parse_args()
    if args.history and args.paths:
        parser.error("Pass either paths or --history.")
    try:
        issues = history(args.history) if args.history else sum(tree(path) for path in args.paths or [Path(".")])
    except OSError, subprocess.CalledProcessError:
        sys.stderr.write("Could not read all requested files or Git history.\n")
        return 2
    if issues:
        return 1
    sys.stdout.write("Public check passed.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
