"""Keep public instructions, measurements and package credits tied to the release."""

import json
import re
import shlex
import subprocess
import sys
import tomllib
from datetime import date
from functools import cache
from importlib.metadata import distribution
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "evaluation/results"


def test_readme_numbers_match_the_results() -> None:
    from scripts.readme_results import updated

    readme = (ROOT / "README.md").read_text()
    assert readme == updated(readme), "Refresh the numbers with scripts/readme_results.py"
    assert (RESULTS / "table.md").read_text() in readme
    for folder in ("first", "ticket-office"):
        failures = (RESULTS / folder / "table.md").read_text().split("## Failures and disagreements")[1]
        assert failures.strip() in readme
    first = json.loads((RESULTS / "first/table.json").read_bytes())["seen"]["ghosts"]["future"]
    assert f"{first['done']} of {first['n']}" in readme
    runs = json.loads((RESULTS / "real-runs.json").read_bytes())["runs"]
    last_day = date.fromisoformat(runs[-1]["started day (UTC)"])
    assert f"By {last_day.day} {last_day:%B} we had given the deployed keeper [these {len(runs)} errands]" in readme
    for errand in {run["errand"] for run in runs}:
        group = [run for run in runs if run["errand"] == errand]
        row = next(line for line in readme.splitlines() if line.startswith(f"| {errand} |"))
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        assert cells[1:] == [
            str(len(group)),
            str(sum(run["futures"] == "failed" for run in group)),
            str(sum(run["futures"] == "ready" and not run["chosen"] for run in group)),
            str(sum(bool(run["chosen"]) for run in group)),
            str(sum(run.get("changes written", 0) for run in group)),
            f"{sum(run.get('came true', 0) for run in group)} of {sum(run.get('promises', 0) for run in group)}",
        ]


def test_readme_links_and_paths_exist() -> None:
    readme = ROOT / "README.md"
    for doc in (readme, ROOT / "docs/operating.md", ROOT / "THIRD_PARTY_NOTICES.md"):
        text = doc.read_text()
        links = re.findall(r"!?\[[^\]\n]+\]\(([^)]+)\)", text)
        assert links
        for link in links:
            url = urlsplit(link)
            if url.scheme:
                assert url.scheme == "https", link
                assert url.hostname, link
                continue
            path = (doc.parent / unquote(url.path)).resolve() if url.path else doc
            assert path.is_relative_to(ROOT), link
            assert path.exists(), link
            if url.fragment:
                assert path.is_file()
                headings = re.findall(r"^#+ (.+)$", path.read_text(), re.M)
                assert url.fragment in [re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in headings]
        for path in re.findall(r"`((?:scripts|packages|evaluation|docs|tests|demo)/[\w./-]+)`", text):
            assert (ROOT / path).exists(), path
    assert re.search(r"!\[[^\]]+\]\(docs/house.png\)", readme.read_text())
    for label in ("Demo", "Video", "Code"):
        targets = re.findall(rf"\[{label}\]\(([^)]+)\)", readme.read_text())
        assert len(targets) == 1
        assert targets[0].startswith("https://")


@cache
def options(script: Path, subcommand: str = "") -> str:
    if script.suffix == ".sh":
        # The usage line names the public modes. Running the installer would change live resources.
        return next((line for line in script.read_text().splitlines() if "Usage:" in line), "")
    command = [sys.executable, str(script)]
    if subcommand:
        command.append(subcommand)
    return subprocess.check_output(  # noqa: S603
        [*command, "--help"], cwd=ROOT, text=True, timeout=15
    )


def test_readme_commands_exist() -> None:
    docs = "\n".join((ROOT / doc).read_text() for doc in ("README.md", "docs/operating.md"))
    scripts = set(re.findall(r"\bscripts/([a-z_]+\.(?:py|sh))\b", docs))
    assert {"dev.py", "rehearse.py", "provision.sh", "seed.py", "check_seal.sh"} <= scripts
    for script in scripts:
        assert (ROOT / "scripts" / script).is_file()
    blocks = re.findall(r"^```sh\n(.*?)^```", docs, re.M | re.S)
    assert blocks
    checked = set()
    runner_flags = {"--locked", "--all-packages", "--no-sync"}
    known = set(runner_flags)
    for block in blocks:
        for line in block.splitlines():
            args = shlex.split(line, comments=True)
            if not args:
                continue
            if args[0] == "make":
                assert re.search(rf"^{re.escape(args[1])}:", (ROOT / "Makefile").read_text(), re.M)
                continue
            path = next((arg for arg in args if arg.startswith(("scripts/", "./scripts/"))), None)
            assert path, line
            assert (ROOT / path).is_file(), line
            script = ROOT / path
            checked.add(script.name)
            rest = args[args.index(path) + 1 :]
            if script.suffix == ".py":
                prefix = args[: args.index(path)]
                assert prefix[0].endswith("uv")
                assert prefix[1] == "run"
                assert prefix[-1] == "python"
                assert set(prefix[2:-1]) <= runner_flags
            else:
                assert script.stat().st_mode & 0o111
            subcommand = rest[0] if script.name == "evaluate.py" else ""
            assert subcommand in {"", "run", "table"}
            help_text = options(script, subcommand)
            flags = set(re.findall(r"--[\w-]+", help_text))
            known.update(flags)
            for i, option in enumerate(rest):
                if option.startswith("--"):
                    assert option in flags, line
                    if choices := re.search(rf"{option} \{{([^}}]+)\}}", help_text):
                        assert rest[i + 1] in choices[1].split(","), line
    assert scripts <= checked
    # Include options mentioned only in the prose, such as the evaluation repeat count.
    assert set(re.findall(r"--[a-z][\w-]*", docs)) <= known


def test_notices_match_the_lock_file() -> None:
    packages = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    by_name = {package["name"]: package for package in packages}
    pending = [p["name"] for p in packages if "registry" not in p["source"]]
    visited = set()
    expected = {}
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        package = by_name[name]
        pending.extend(dep["name"] for dep in package.get("dependencies", []))
        if "registry" in package["source"]:
            dist = distribution(name)
            assert dist.version == package["version"]
            metadata = dist.metadata
            licence = metadata.get("License-Expression") or metadata.get("License")
            if not licence:
                assert "License :: OSI Approved :: MIT License" in metadata.get_all("Classifier", [])
                licence = "MIT"
            expected[name] = (package["version"], licence)
    text = (ROOT / "THIRD_PARTY_NOTICES.md").read_text()
    rows = re.findall(r"^\| ([\w.-]+) \| (\d[\w.]+) \| ([^|]+) \|$", text, re.M)
    assert len(rows) == len(expected)
    assert {name: (version, licence) for name, version, licence in rows} == expected
    for extra in ("Ultra", "bubblewrap", "poppler-utils", "ChatGPT"):
        assert extra in text


def test_project_metadata() -> None:
    for folder in (ROOT, ROOT / "packages/contract", ROOT / "packages/ghost", ROOT / "packages/keeper"):
        project = tomllib.loads((folder / "pyproject.toml").read_text())["project"]
        assert project["license"] == "MIT"
        assert project["description"].strip()
        assert (folder / project["readme"]).is_file()
    assert "Copyright (c) 2026 Yet to Come contributors" in (ROOT / "LICENSE").read_text()
