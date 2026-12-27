"""Public checks use invented data, including an isolated, imported Git history."""

import json
import os
import shutil
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/check_public.py"


def scan(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT), *args], cwd=root, capture_output=True, text=True, timeout=15, check=False
    )


@pytest.mark.parametrize(
    ("sample", "reason"),
    [
        ("Mia+tag@" + "family.invalid", "email"),
        ('"Mia Berg"@' + "family.invalid", "email"),
        ("noreply@" + "github.com", "email"),
        ("other@" + "agentmail.to", "email"),
        ("utm_content=sample-mailbox%40" + "agentmail.to", "email"),
        ("utm_content=sample-mailbox%2540" + "agentmail.to", "email"),
        (r"mail\u0040" + r"agentmail\u002eto", "email"),
        ("mail&#64;" + "agentmail.to", "email"),
        ("mail&commat;" + "agentmail.to", "email"),
        (r"mail%255Cu0040" + "agentmail.to", "email"),
        ("ghp%5F" + "a" * 36, "GitHub"),
        ("https://house.example/invite/" + "aB_-" * 4, "invitation link"),
        ("%252Finvite%252F" + "AB9_" * 6, "invitation link"),
        (r"\u002finvite\/" + "a" * 22, "invitation link"),
        ("mail@" + "family.example.invalid", "email"),
        ("FlyV1 " + "x" * 36, "Fly"),
        ("fm2_" + "Xy9-" * 12, "Fly"),
        ("am_us_" + "x5" * 20, "AgentMail"),
        ("AGENTMAIL_API_KEY=" + "a" * 24, "AgentMail"),
        ("ollama_" + "x" * 32, "Ollama"),
        ("OLLAMA_API_KEY=" + "a1b2." * 12, "Ollama"),
        ('"box_access_token": "' + "a4" * 16 + '"', "Box"),
        ("box_" + "x" * 32, "Box"),
        ("BOX_DEVELOPER_TOKEN=" + "A" * 32, "Box"),
        ("Authorization: Bearer " + "A" * 32, "token"),
        ("ghp_" + "a" * 36, "GitHub"),
        ("GitHub_pat_" + "Ab9_" * 14, "GitHub"),
        ("-----BEGIN " + "OPENSSH PRIVATE KEY-----", "private key"),
        ("-----BEGIN " + "PRIVATE KEY-----", "private key"),
        ("conn_" + "gh789abc012", "connector"),
        ("http://sprite.internal/v1/gateway/box/" + "abc123" * 3, "connector"),
        ('"agentmail_connector": "' + "a21b" * 8 + '"', "connector"),
        ("/Users/" + "sample/Documents", "home"),
        ("/home/" + "person/private", "home"),
        ("/root/" + "private", "home"),
        (r"C:\Users" + r"\somebody\file", "home"),
        ("\u0414\u043e\u043c", "Cyrillic"),
    ],
)
def test_public_check_finds_each_kind(tmp_path: Path, sample: str, reason: str) -> None:
    path = tmp_path / "nested" / "note.txt"
    path.parent.mkdir()
    path.write_text(f"First line.\n{sample}\n")
    result = scan(tmp_path, ".")
    assert result.returncode == 1
    assert "nested/note.txt:2" in result.stderr
    assert reason.casefold() in result.stderr.casefold()
    assert sample not in result.stderr + result.stdout


def test_public_check_scopes_exceptions_and_accepts_multiple_files(tmp_path: Path) -> None:
    folder = tmp_path / "tests/adapters"
    folder.mkdir(parents=True)
    old = folder / "test_commit.py"
    alias = "holiday-family-482" + "@agentmail.to"
    old.write_text(alias + "\n\u0414\u043e\u043c")
    note = tmp_path / "note"
    note.write_text(
        "Mia@Family.Example m@example.com m@EXAMPLE.net m@example.org\n"
        "/invite/<token> /invite/example\n"
        "https://agentmail.to https://api.box.com https://ollama.com /Users/*/Contacts.csv"
    )
    result = scan(tmp_path, "note", "tests")
    assert result.returncode == 0, result.stderr
    note.write_text(alias)
    assert scan(tmp_path, "note").returncode == 1
    old.write_text("someone-else@" + "agentmail.to")
    assert scan(tmp_path, "tests").returncode == 1
    assert scan(tmp_path, "missing").returncode != 0


def test_public_check_handles_binary_and_hidden_files(tmp_path: Path) -> None:
    (tmp_path / ".notes").write_bytes(b"\xff\0ghs_" + b"A" * 36)
    (tmp_path / "large.bin").write_bytes(bytes(5_000_001))
    result = scan(tmp_path, ".")
    assert result.returncode == 1
    assert ".notes" in result.stderr
    assert "GitHub" in result.stderr
    assert "large.bin" in result.stderr
    assert "5 MB" in result.stderr


@pytest.mark.parametrize("key", ["connections", "organization_id", "org_id", "inbox_id", "pod_id"])
def test_public_check_finds_provider_ids(tmp_path: Path, key: str) -> None:
    value = "843654a8-1111-2222-3333-111111111111"
    item = [{"provider": "box", "id": value}] if key == "connections" else value
    (tmp_path / "response.json").write_text(json.dumps([{"body": {key: item}}], indent=2))
    result = scan(tmp_path, ".")
    assert result.returncode == 1
    assert ("connector" if key == "connections" else key) in result.stderr
    assert value not in result.stderr


def test_public_check_allows_only_the_recorded_ids(tmp_path: Path) -> None:
    path = tmp_path / "response.json"
    path.write_text(json.dumps({"connections": [{"id": "local"}], "unrelated": {"provider": "box", "id": 1}}))
    assert scan(tmp_path, ".", str(ROOT / "tests/fixtures/agentmail")).returncode == 0
    for key, value in (("pod_id", "pod_id-12"), ("inbox_id", "other@inbox.example"), ("org_id", 12)):
        path.write_text(json.dumps({key: value}))
        assert scan(tmp_path, ".").returncode == 1


def picture_or_sound(kind: str, samples: bytes, metadata: bytes) -> bytes:
    def png(key: bytes, value: bytes) -> bytes:
        return len(value).to_bytes(4) + key + value + zlib.crc32(key + value).to_bytes(4)

    def webp(key: bytes, value: bytes) -> bytes:
        return key + len(value).to_bytes(4, "little") + value + bytes(len(value) % 2)

    if kind in {"png", "zTXt"}:
        note = (
            png(b"zTXt", b"Comment\0\0" + zlib.compress(metadata))
            if kind == "zTXt"
            else png(b"tEXt", b"Comment\0" + metadata)
        )
        return b"\x89PNG\r\n\x1a\n" + png(b"IDAT", samples) + note + png(b"IEND", b"")
    if kind == "webp":
        body = b"WEBP" + webp(b"VP8 ", samples) + webp(b"XMP ", metadata)
        return b"RIFF" + len(body).to_bytes(4, "little") + body
    if kind == "jpeg":
        exif = b"Exif\0\0" + metadata
        return b"\xff\xd8\xff\xe1" + (len(exif) + 2).to_bytes(2) + exif + b"\xff\xda\0\2" + samples + b"\xff\xd9"
    frame = b"\xff\xfb\x90\x00" + samples + bytes(400)
    if kind == "id3v1":
        return frame + b"TAG" + metadata.ljust(125, b"\0")
    return b"ID3\4\0\0" + len(metadata).to_bytes(4) + metadata + frame


@pytest.mark.parametrize("kind", ["png", "zTXt", "webp", "jpeg", "id3v1", "id3v2"])
def test_public_check_reads_media_metadata_without_scanning_samples(tmp_path: Path, kind: str) -> None:
    path = tmp_path / ("asset.mp3" if kind.startswith("id3") else "asset." + kind)
    sample = b" mail@" + b"family.invalid "
    path.write_bytes(picture_or_sound(kind, sample, b"artist"))
    assert scan(tmp_path, ".").returncode == 0
    path.write_bytes(picture_or_sound(kind, b"pixels", sample))
    assert scan(tmp_path, ".").returncode == 1
    path.write_bytes(b"\x00unknown" + sample)
    assert scan(tmp_path, ".").returncode == 1


def test_public_check_reads_utf16_id3(tmp_path: Path) -> None:
    note = ("mail@" + "family.invalid").encode("utf-16")
    (tmp_path / "asset.mp3").write_bytes(picture_or_sound("id3v2", b"music", b"TIT2\0\0\0\0\0\1" + note))
    assert scan(tmp_path, ".").returncode == 1


def test_public_check_preserves_png_text_boundaries(tmp_path: Path) -> None:
    (tmp_path / "asset.png").write_bytes(picture_or_sound("png", b"pixels", b"ghp_" + b"x" * 36))
    result = scan(tmp_path, ".")
    assert result.returncode == 1
    assert "GitHub" in result.stderr


def test_public_check_reserves_only_the_recorded_home_paths(tmp_path: Path) -> None:
    record = tmp_path / "evaluation/results/first/mia-1.json"
    record.parent.mkdir(parents=True)
    command = "mkdir -p /home/" + "user/work 2>/dev/null; echo ok"
    record.write_text(command)
    script = tmp_path / "scripts/install_release.sh"
    script.parent.mkdir()
    install = "/home/" + "sprite/ytc"
    script.write_text(install + "/current\n")
    assert scan(tmp_path, ".").returncode == 0
    record.write_text(command.replace("user/work", "someone/work"))
    script.write_text(install + "-private")
    result = scan(tmp_path, ".")
    assert result.returncode == 1
    assert "install_release.sh" in result.stderr
    assert "mia-1.json" in result.stderr
    (tmp_path / "other").write_text(command + "\n" + install)
    assert scan(tmp_path, "other").returncode == 1


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-32"])
def test_public_check_reads_unicode_text(tmp_path: Path, encoding: str) -> None:
    path = tmp_path / "notes"
    path.write_text("Header\n\u0414\u043e\u043c", encoding=encoding)
    result = scan(tmp_path, ".")
    assert result.returncode == 1
    assert "notes:2: Cyrillic" in result.stderr


def test_public_gitignore(tmp_path: Path) -> None:
    from scripts.check_public import files

    git = shutil.which("git")
    assert git
    env = {"HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run([git, "init", "-q"], cwd=tmp_path, env=env, check=True)  # noqa: S603
    shutil.copyfile(ROOT / ".gitignore", tmp_path / ".gitignore")

    local = {
        ".env",
        ".env.local",
        "packages/.env.production",
        ".venv/bin/python",
        "scripts/__pycache__/data",
        "tests/example.pyc",
        ".pytest_cache/README.md",
        ".ruff_cache/data",
        ".ty_cache/data",
        ".import_linter_cache/data",
        ".coverage",
        *(
            name + ending
            for name in ("data/keeper.sqlite3", "demo.sqlite")
            for ending in ("", "-wal", "-shm", "-journal", ".lock")
        ),
        "dinner.json",
        "measurements/labels.json",
        "demo/.DS_Store",
        ".idea/workspace.xml",
        ".vscode/settings.json",
    }
    public = {".env.example", "packages/.env.example", "demo/dinner.json", "demo/measurements/labels.json"}
    # An exported tree has no index and may already contain local files.
    local_files = (
        ".env",
        ".env.*",
        "*.py[cod]",
        ".coverage",
        ".DS_Store",
        *(name + ending for name in ("*.sqlite3", "*.sqlite") for ending in ("", "-*", ".lock")),
    )
    for path in files(ROOT):
        relative = path.relative_to(ROOT)
        if relative.parts[0] in {"dinner.json", "measurements"} or {".idea", ".vscode"}.intersection(relative.parts):
            continue
        if not any(relative.match(pattern) for pattern in local_files):
            public.add(relative.as_posix())

    ignored = subprocess.check_output(  # noqa: S603
        [git, "check-ignore", "--no-index", "--stdin", "-z"],
        cwd=tmp_path,
        env=env,
        input="".join(f"{path}\0" for path in public | local),
        text=True,
    )
    assert set(ignored.rstrip("\0").split("\0")) == local


def test_public_check_rejects_renamed_sqlite_and_detached_sidecars(tmp_path: Path) -> None:
    (tmp_path / "saved.bin").write_bytes(b"SQLite format 3\0" + bytes(100))
    for extension in ("sqlite", "sqlite3"):
        for suffix in ("-wal", "-shm", "-journal", ".lock"):
            (tmp_path / f"demo.{extension}{suffix}").touch()
    result = scan(tmp_path, ".")
    assert result.returncode == 1
    for path in tmp_path.iterdir():
        assert any(path.name in line and "SQLite" in line for line in result.stderr.splitlines())


def test_release_requires_all_three_https_links_only_when_requested(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text("[Demo](DEMO_URL) [Video](VIDEO_URL)")
    assert scan(tmp_path, ".").returncode == 0
    result = scan(tmp_path, "--release", ".")
    assert result.returncode == 1
    assert all(label in result.stderr for label in ("Demo", "Video", "Code"))
    links = "[Demo](https://house.example) [Video](https://watch.example/1) [Code](https://git.example/project)"
    readme.write_text(links + "\n[Instructions](docs/operating.md)")
    assert scan(tmp_path, "--release").returncode == 0
    for bad in (
        links.replace("https://house.example", "/demo"),
        links.replace("https://watch.example", "http://watch.example"),
        links.replace("https://git.example", "https://"),
        links.replace("git.example", "git.example:bad"),
        links.replace("git.example", "CODE_URL"),
        links + "\n[More](OTHER_URL)",
    ):
        readme.write_text(bad)
        assert scan(tmp_path, "README.md", "--release").returncode == 1
    readme.unlink()
    assert scan(tmp_path, "--release").returncode == 1


def test_public_check_reads_old_versions(tmp_path: Path) -> None:
    git = shutil.which("git")
    assert git
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    repo = tmp_path / "history.git"
    subprocess.run([git, "init", "--bare", str(repo)], check=True, env=env, capture_output=True)  # noqa: S603
    # Import fixtures into a disposable bare repository. There is no checkout to fall back on.
    author = "Fixture <7+writer@" + "users.noreply.github.com>"
    bad = "private@" + "house.invalid"
    fixture = (
        "commit refs/heads/main\n"
        f"committer {author} 1000000000 +0000\n"
        "data 3\none\nM 100644 inline tests/story\ndata 2\n\u0414\n\n"
        "commit refs/heads/main\n"
        f"committer {author} 1000000001 +0000\n"
        "data 3\ntwo\nD tests/story\n\n"
    )

    def load(data: str) -> subprocess.CompletedProcess[str]:
        subprocess.run(  # noqa: S603
            [git, "-C", str(repo), "fast-import", "--quiet"], input=data.encode(), env=env, check=True
        )
        return scan(tmp_path, "--history", repo.name)

    ok = load(fixture)
    assert ok.returncode == 0, ok.stderr
    subprocess.run([git, "-C", str(repo), "symbolic-ref", "HEAD", "refs/heads/main"], check=True, env=env)  # noqa: S603
    draft = "[Demo](DEMO_URL)"
    final = "[Demo](https://house.example) [Video](https://watch.example/1) [Code](https://git.example/project)"
    for i, contents in enumerate((draft, final)):
        base = "from refs/heads/main^0\n"
        assert (
            load(
                "commit refs/heads/main\n"
                f"committer {author} 100000000{2 + i} +0000\ndata 4\ndocs\n{base}"
                f"M 100644 inline README.md\ndata {len(contents)}\n{contents}\n\n"
            ).returncode
            == 0
        )
        assert scan(tmp_path, "--history", repo.name, "--release").returncode == 1 - i
    catalogue = json.dumps({"connections": [{"provider": "box", "id": "hidden-id"}]})
    address = "mail%2540" + "agentmail.to"
    note = f"Setup {catalogue}\n{address}"
    invitation = "/invite/" + "Xy9-" * 6
    old = json.dumps({"org_id": "hidden-id", "link": address, "invitation": invitation})
    removed = load(
        "commit refs/heads/catalogue\n"
        f"committer {author} 1000000002 +0000\ndata {len(note)}\n{note}\n"
        f"M 100644 inline old.json\ndata {len(old)}\n{old}\n\n"
        "commit refs/heads/catalogue\n"
        f"committer {author} 1000000003 +0000\ndata 4\ngone\ndeleteall\n\n"
    )
    assert removed.returncode == 1
    for name, reason in (("commit", "connector"), ("old.json", "org_id"), ("old.json", "email"), ("commit", "email")):
        assert any(name in line and reason in line for line in removed.stderr.splitlines())
    assert "hidden-id" not in removed.stderr
    assert "old.json:1: invitation link" in removed.stderr
    assert invitation not in removed.stderr + removed.stdout
    # The same blob gets a non-test path on another branch. Both bad files are then removed.
    result = load(
        "commit refs/heads/side\n"
        f"author Fixture <{bad}> 1000000002 +0000\ncommitter {author} 1000000002 +0000\n"
        "data 5\nthree\nM 100644 inline public-story\ndata 2\n\u0414\n"
        f"M 100644 inline old file.txt\ndata {len(bad)}\n{bad}\n\n"
        "commit refs/heads/side\n"
        f"committer {author} 1000000003 +0000\n"
        "data 4\nfour\ndeleteall\n\n"
        "tag before-publication\nfrom refs/heads/side\n"
        f"tagger Fixture <{bad}> 1000000004 +0000\ndata 4\nnote\n"
    )
    assert result.returncode == 1
    assert "old file.txt" in result.stderr
    assert "public-story" in result.stderr
    assert "commit" in result.stderr
    assert "tag" in result.stderr
    assert "Cyrillic" in result.stderr
    assert bad not in result.stderr + result.stdout
