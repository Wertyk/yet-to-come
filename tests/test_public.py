"""Public checks use invented data, including an isolated, imported Git history."""

import os
import shutil
import subprocess
import sys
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
        "data/keeper.sqlite3",
        "data/keeper.sqlite3-wal",
        "data/keeper.sqlite3-shm",
        "dinner.json",
        "measurements/labels.json",
        "demo/.DS_Store",
        ".idea/workspace.xml",
        ".vscode/settings.json",
    }
    public = {".env.example", "packages/.env.example", "demo/dinner.json", "demo/measurements/labels.json"}
    # An exported tree has no index and may already contain local files.
    local_files = (".env", ".env.*", "*.py[cod]", ".coverage", "*.sqlite3", "*.sqlite3-*", ".DS_Store")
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
