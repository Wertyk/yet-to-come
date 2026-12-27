import json
import os
import shlex
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
KEEPER = "ytc-keeper"
TEMPLATE = "ytc-ghost-template"
GHOSTS = [f"ytc-ghost-{name}" for name in ("past", "present", "future")]
DENY = [{"domain": "*", "action": "deny"}]
type Calls = list[list[str]]


class Provision:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.state = directory / "state"
        self.stderr = ""
        fly = directory / "fly"
        stub = shlex.quote(str(Path(__file__).with_name("fly_stub.py")))
        fly.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -S {stub} "$@"\n')
        fly.chmod(0o755)
        git = directory / "git"
        git.write_text(
            "#!/bin/sh\ncase $1 in archive) echo archive;;\n"
            "hash-object) cat >/dev/null && echo GHOST_TREE_HASH;; *) echo HEAD_REVISION;; esac\n"
        )
        git.chmod(0o755)

    def read(self) -> dict[str, Any]:
        return json.loads(self.state.read_bytes())

    def write(self, state: dict[str, Any]) -> None:
        self.state.write_text(json.dumps(state))

    def __call__(self, *args: str, confirmation: str = "", error: str | None = None) -> Calls:
        log = self.directory / "calls"
        log.write_text("")
        result = subprocess.run(  # noqa: S603
            ["/bin/bash", "scripts/provision.sh", *args],
            cwd=ROOT,
            env={**os.environ, "PATH": f"{self.directory}:{os.environ['PATH']}", "STAND_IN": str(self.directory)},
            capture_output=True,
            input=confirmation,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == (0 if error is None else 1), result.stderr + result.stdout
        self.stderr = result.stderr
        if error is not None:
            assert error in result.stderr
        assert "@" not in result.stdout + result.stderr
        return [json.loads(line) for line in log.read_text().splitlines()]


@pytest.fixture(scope="module")
def first_run(tmp_path_factory: pytest.TempPathFactory) -> tuple[Calls, bytes]:
    provision = Provision(tmp_path_factory.mktemp("first"))
    return provision(), provision.state.read_bytes()


@pytest.fixture
def provision(tmp_path: Path, first_run: tuple[Calls, bytes]) -> Provision:
    command = Provision(tmp_path)
    command.state.write_bytes(first_run[1])
    return command


def changes(calls: Calls) -> Calls:
    return [
        cmd
        for cmd in calls
        if cmd[1] in {"destroy", "create", "fork"}
        or cmd[2:3] in (["set"], ["create"], ["update"], ["register"], ["restart"], ["delete"], ["unregister"])
        or "--stdin" in cmd
    ]


def test_empty_repeat_repair_and_rebuild(first_run: tuple[Calls, bytes], provision: Provision) -> None:
    first, _ = first_run
    trace = "\n".join(shlex.join(["fly", *call]) for call in first) + "\n"
    assert trace == Path(__file__).with_name("first-run.txt").read_text()
    assert [cmd[2] for cmd in first if cmd[1] == "create"] == [KEEPER, TEMPLATE]
    assert [cmd[cmd.index("--name") + 1] for cmd in first if cmd[1] == "fork"] == GHOSTS
    seal = next(i for i, cmd in enumerate(first) if cmd[1:3] == ["network-policy", "set"])
    assert all(i > seal and "--ephemeral-disk" in cmd for i, cmd in enumerate(first) if cmd[1] == "fork")
    second = provision()
    assert not changes(second)
    assert all("unrelated" not in repr(cmd) for cmd in first + second)
    rebuild = provision("--rebuild-ghosts")
    assert [cmd[2] for cmd in rebuild if cmd[1] == "destroy"] == [*GHOSTS, TEMPLATE]


def test_public_repairs_ghost_access_before_confirmation(provision: Provision) -> None:
    state = provision.read()
    state["sprites"][TEMPLATE]["auth"] = "public"
    state["sprites"][GHOSTS[1]]["service_url_auth"] = {"ghost": "public"}
    provision.write(state)

    declined = provision("--public", confirmation="no\n", error="requires the word public")
    assert changes(declined) == [
        ["sprites", "config", "update", node, "--url-auth", "sprite", "--private-service", "ghost"]
        for node in (TEMPLATE, GHOSTS[1])
    ]
    assert provision("--public", confirmation="public\n") == [
        ["sprites", "list", "--prefix", "ytc-", "--json"],
        *[["sprites", "config", node, "--json"] for node in (TEMPLATE, *GHOSTS)],
        ["sprites", "config", "update", KEEPER, "--url-auth", "public"],
    ]
    for node in (TEMPLATE, GHOSTS[1]):
        ghost = provision.read()["sprites"][node]
        assert ghost["auth"] == ghost["service_url_auth"]["ghost"] == "sprite"


@pytest.mark.parametrize("auth", ["public", "sprite"])
def test_keep_public_preserves_keeper_access_during_update(provision: Provision, auth: str) -> None:
    state = provision.read()
    state["sprites"][KEEPER].update(auth=auth, rev="older")
    state["sprites"][GHOSTS[0]].update(auth="public", service_url_auth={"ghost": "public"})
    provision.write(state)

    calls = provision("--keep-public")
    assert not any(cmd[1:4] == ["config", "update", KEEPER] for cmd in calls)
    nodes = provision.read()["sprites"]
    assert nodes[KEEPER]["rev"] == "HEAD_REVISION"
    assert nodes[KEEPER]["auth"] == auth
    assert f"{KEEPER} url_auth={auth}" in provision.stderr
    assert nodes[GHOSTS[0]]["auth"] == nodes[GHOSTS[0]]["service_url_auth"]["ghost"] == "sprite"


def test_ordinary_run_closes_a_public_keeper(provision: Provision) -> None:
    provision("--public", confirmation="public\n")
    assert changes(provision()) == [["sprites", "config", "update", KEEPER, "--url-auth", "sprite"]]
    assert provision.read()["sprites"][KEEPER]["auth"] == "sprite"
    assert f"{KEEPER} url_auth=sprite" in provision.stderr


def test_restores_private_ghost_urls(provision: Provision) -> None:
    state = provision.read()
    state["sprites"][GHOSTS[0]]["auth"] = "public"
    state["sprites"][GHOSTS[1]]["service_url_auth"] = {"ghost": "public"}
    state["sprites"][GHOSTS[1]]["rules"] = []
    provision.write(state)

    calls = provision()
    seal, *repairs = changes(calls)
    assert seal == ["sprites", "network-policy", "set", GHOSTS[1], "--yes", "--file", "-"]
    assert all("unrelated" not in repr(cmd) for cmd in calls)
    assert repairs == [
        ["sprites", "config", "update", node, "--url-auth", "sprite", "--private-service", "ghost"]
        for node in GHOSTS[:2]
    ]
    nodes = provision.read()["sprites"]
    assert nodes[GHOSTS[1]]["rules"] == DENY
    for node in GHOSTS[:2]:
        assert nodes[node]["auth"] == nodes[node]["service_url_auth"]["ghost"] == "sprite"


def test_seals_existing_fork_before_other_repairs_even_if_keeper_fails(provision: Provision) -> None:
    state = provision.read()
    state["sprites"][GHOSTS[0]]["labels"] = ["stale"]
    state["sprites"][GHOSTS[0]]["auth"] = "public"
    state["sprites"][GHOSTS[1]]["rules"] = []
    state["sprites"][KEEPER]["fail_world"] = True
    provision.write(state)

    calls = provision(error="injected keeper failure")
    assert changes(calls)[0] == ["sprites", "network-policy", "set", GHOSTS[1], "--yes", "--file", "-"]
    assert provision.read()["sprites"][GHOSTS[1]]["rules"] == DENY
    assert provision.read()["sprites"][GHOSTS[0]]["auth"] == "sprite"
    assert all(cmd[1] != "destroy" and "unrelated" not in repr(cmd) for cmd in calls)


@pytest.mark.parametrize("side", ["source", "target"])
def test_updates_only_the_mislabelled_grant(provision: Provision, side: str) -> None:
    state = provision.read()
    name = "ytc-keeper-to-ghost"
    state["grants"].append({**state["grants"][0], "id": "unrelated", side: {"labels_all": ["other"]}})
    expected = deepcopy(state)
    next(g for g in state["grants"] if g["id"] == name)[side] = {"labels_all": ["wrong"]}
    provision.write(state)

    assert changes(provision()) == [
        [
            "sprites",
            "grants",
            "update",
            name,
            "--service",
            "ghost",
            "--source-label",
            "ytc-keeper",
            "--target-label",
            "ytc-ghost",
        ]
    ]
    assert provision.read() == expected


def test_old_checkpoint_stops_before_registering_ghost_service(provision: Provision) -> None:
    state = provision.read()
    node = GHOSTS[0]
    state["sprites"][node].update(rev="older", services={})
    provision.write(state)

    calls = provision(error="--rebuild-ghosts")
    assert not any(cmd[1:4] == ["services", "register", node] for cmd in calls)
    assert provision.read()["sprites"][node]["services"] == {}


def test_shellcheck_when_available() -> None:
    from shutil import which

    if not (checker := which("shellcheck")):
        pytest.skip("shellcheck is not installed")
    subprocess.run([checker, *map(str, (ROOT / "scripts").glob("*.sh"))], check=True)  # noqa: S603


def test_repairs_persistent_ghost_state(provision: Provision) -> None:
    state = provision.read()
    for node in [TEMPLATE, *GHOSTS]:
        sprite = state["sprites"][node]
        sprite.update(automations=[{"name": "first"}, {"name": "second"}])
        sprite["services"].update(http={}, extra={})
    expected_service = deepcopy(state["sprites"][GHOSTS[1]]["services"]["ghost"])
    state["sprites"][GHOSTS[1]]["services"]["ghost"]["process"]["argv"] = ["false"]
    provision.write(state)

    calls = provision()
    repaired = provision.read()["sprites"]
    for node in [TEMPLATE, *GHOSTS]:
        for name in ("first", "second"):
            assert ["sprites", "automations", "delete", node, name, "--yes"] in calls
        assert ["sprites", "services", "unregister", node, "extra", "--yes"] in calls
        assert repaired[node]["automations"] == []
        assert repaired[node]["services"] == {"http": {}, "ghost": expected_service}


@pytest.mark.parametrize("listing", [[], {"automations": []}, {"sprite": GHOSTS[0], "automations": [{}]}])
def test_invalid_automation_listing_stops_repair(provision: Provision, listing: object) -> None:
    state = provision.read()
    state["sprites"][GHOSTS[0]]["automation_response"] = listing
    provision.write(state)
    calls = provision(error="Invalid automations")
    assert not any(cmd[1:3] == ["automations", "delete"] for cmd in calls)


def test_seal_report_detects_persistent_state_without_changing_it(provision: Provision) -> None:
    def report() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", "scripts/check_seal.sh"],
            cwd=ROOT,
            env={
                **os.environ,
                "PATH": f"{provision.directory}:{os.environ['PATH']}",
                "STAND_IN": str(provision.directory),
            },
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    clean = report()
    assert clean.returncode == 0, clean.stderr
    state = provision.read()
    state["sprites"][GHOSTS[0]]["automations"] = [{"name": "leftover"}]
    state["sprites"][GHOSTS[1]]["services"]["other"] = {}
    state["sprites"][GHOSTS[2]]["automation_response"] = {"sprite": GHOSTS[0], "automations": []}
    provision.write(state)

    dirty = report()
    assert dirty.returncode != 0
    assert "inside the cage" in dirty.stdout
    assert f"{GHOSTS[0]} has unexpected automations: leftover" in dirty.stderr
    assert f"{GHOSTS[1]} has unexpected services: other" in dirty.stderr
    assert f"Could not verify {GHOSTS[2]} automations" in dirty.stderr
    assert provision.read() == state
