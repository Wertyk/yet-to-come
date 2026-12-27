import fcntl
import json
import os
import shlex
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any, cast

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
        if self.state.exists():
            keeper = self.read()["sprites"].get(KEEPER, {})
            if invitation := keeper.get("invitation"):
                assert invitation not in result.stdout + result.stderr + log.read_text()
                assert invitation not in repr(keeper["services"])
        return [json.loads(line) for line in log.read_text().splitlines()]


@pytest.fixture(scope="module")
def first_run(tmp_path_factory: pytest.TempPathFactory) -> tuple[Calls, bytes]:
    base = tmp_path_factory.getbasetemp()
    # Workers replay the same immutable first installation from this test session.
    shared = (base.parent if "PYTEST_XDIST_WORKER" in os.environ else base) / "first-install"
    shared.mkdir(exist_ok=True)
    with (shared / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        trace = shared / "trace"
        if not trace.exists():
            trace.write_text(json.dumps(Provision(shared)()))
        calls = cast(Calls, json.loads(trace.read_bytes()))
        return calls, (shared / "state").read_bytes()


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


def test_first_install_and_repeat_are_idempotent(first_run: tuple[Calls, bytes], provision: Provision) -> None:
    first, _ = first_run
    trace = "\n".join(shlex.join(["fly", *call]) for call in first) + "\n"
    assert trace == Path(__file__).with_name("first-run.txt").read_text()
    assert [cmd[2] for cmd in first if cmd[1] == "create"] == [KEEPER, TEMPLATE]
    assert [cmd[cmd.index("--name") + 1] for cmd in first if cmd[1] == "fork"] == GHOSTS
    seal = next(i for i, cmd in enumerate(first) if cmd[1:3] == ["network-policy", "set"])
    assert all(i > seal and "--ephemeral-disk" in cmd for i, cmd in enumerate(first) if cmd[1] == "fork")
    assert not any(cmd[1:3] == ["services", "restart"] for cmd in first)
    second = provision()
    assert not changes(second)
    assert all("unrelated" not in repr(cmd) for cmd in first + second)


def test_sets_idle_timeouts_on_keeper_and_forks(provision: Provision) -> None:
    nodes = provision.read()["sprites"]
    assert nodes[KEEPER]["idle_timeout_ms"] == 300_000
    assert all(nodes[node]["idle_timeout_ms"] == 240_000 for node in GHOSTS)
    assert "idle_timeout_ms" not in nodes[TEMPLATE]


@pytest.mark.parametrize(("node", "minutes"), [(KEEPER, 5), (GHOSTS[1], 4)])
def test_repairs_only_the_incorrect_idle_timeout(provision: Provision, node: str, minutes: int) -> None:
    state = provision.read()
    state["sprites"][node]["idle_timeout_ms"] = 30_000
    provision.write(state)

    assert changes(provision()) == [["sprites", "config", "update", node, "--idle-timeout", f"{minutes}m"]]
    assert f"Set {node} idle timeout to {minutes}m" in provision.stderr
    assert provision.read()["sprites"][node]["idle_timeout_ms"] == minutes * 60_000


def test_idle_timeout_update_must_persist(provision: Provision) -> None:
    state = provision.read()
    state["sprites"][GHOSTS[0]].update(idle_timeout_ms=30_000, stuck_timeout=True)
    provision.write(state)

    provision(error=f"Failed to set {GHOSTS[0]} idle timeout to 4m.")


def test_changed_release_restarts_keeper_once(provision: Provision) -> None:
    state = provision.read()
    keeper = state["sprites"][KEEPER]
    keeper.update(rev="older", running_rev="older")
    keeper["services"]["http"]["description"] = "older"
    provision.write(state)

    calls = provision()
    assert [cmd[3:] for cmd in calls if cmd[1:3] == ["services", "restart"]] == [[KEEPER, "http"]]
    assert provision.read()["sprites"][KEEPER]["running_rev"] == "HEAD_REVISION"
    assert not changes(provision())


@pytest.mark.parametrize("file", ["settings", "story", "invitation"])
@pytest.mark.parametrize("when", ["before", "during"])
def test_same_release_keeper_reloads_changed_files(provision: Provision, file: str, when: str) -> None:
    state = provision.read()
    node = state["sprites"][KEEPER]
    if when == "during":
        node["repair"] = file
    else:
        node[file] = "repaired"
    provision.write(state)
    calls = provision()
    (restart,) = changes(calls)
    assert restart == ["sprites", "services", "restart", KEEPER, "http"]
    assert any(cmd[-1].endswith("/api/world") for cmd in calls[calls.index(restart) + 1 :])
    assert not changes(provision())


def test_stale_story_after_restart_stops_provisioning(provision: Provision) -> None:
    state = provision.read()
    state["sprites"][KEEPER].update(story="repaired", stuck_process=True)
    provision.write(state)
    calls = provision(error="after restart")
    assert changes(calls) == [["sprites", "services", "restart", KEEPER, "http"]]


def test_provision_requires_a_fresh_household_even_when_health_and_cache_are_good(provision: Provision) -> None:
    state = provision.read()
    state["sprites"][KEEPER].update(world_down=True, cached=True)
    provision.write(state)
    calls = provision(error="/api/world")
    assert any(cmd[-1].endswith("/api/world") for cmd in calls)
    assert not changes(calls)


def test_redirect_does_not_prove_a_household_read(provision: Provision) -> None:
    state = provision.read()
    state["sprites"][KEEPER]["world_status"] = 302
    provision.write(state)
    assert not changes(provision(error="/api/world"))


@pytest.mark.parametrize(("node", "name"), [(KEEPER, "http"), (TEMPLATE, "ghost")])
def test_restarts_stale_process_with_current_description(provision: Provision, node: str, name: str) -> None:
    state = provision.read()
    state["sprites"][node]["running_rev"] = "older"
    provision.write(state)

    assert changes(provision()) == [["sprites", "services", "restart", node, name]]
    assert f"Restart {node} service {name} (it still runs the previous release)" in provision.stderr
    sprite = provision.read()["sprites"][node]
    assert sprite["running_rev"] == sprite["rev"]


def test_stale_process_after_restart_stops_provisioning(provision: Provision) -> None:
    state = provision.read()
    state["sprites"][KEEPER].update(running_rev="older", stuck_process=True)
    provision.write(state)

    calls = provision(error=f"{KEEPER} service http still does not run the current release after restart.")
    assert changes(calls) == [["sprites", "services", "restart", KEEPER, "http"]]
    assert sum(cmd[-1].endswith("/health") for cmd in calls) == 2


def test_rebuild_destroys_only_the_named_forks_and_template(provision: Provision) -> None:
    rebuild = provision("--rebuild-ghosts")
    assert [cmd[2] for cmd in rebuild if cmd[1] == "destroy"] == [*GHOSTS, TEMPLATE]


def test_public_repairs_ghost_access_before_confirmation(provision: Provision) -> None:
    state = provision.read()
    state["sprites"][TEMPLATE]["auth"] = "public"
    state["sprites"][GHOSTS[1]]["service_url_auth"] = {"ghost": "public"}
    provision.write(state)

    declined = provision("--public", confirmation="no\n", error="requires the word public")
    assert changes(declined) == [
        ["sprites", "config", "update", TEMPLATE, "--url-auth", "sprite"],
        ["sprites", "config", "update", GHOSTS[1], "--url-auth", "sprite", "--private-service", "ghost"],
    ]
    assert changes(provision("--public", confirmation="public\n")) == [
        ["sprites", "config", "update", KEEPER, "--url-auth", "public"],
    ]
    for node in (TEMPLATE, GHOSTS[1]):
        ghost = provision.read()["sprites"][node]
        assert ghost["auth"] == ghost.get("service_url_auth", {}).get("ghost", "sprite") == "sprite"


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
        ["sprites", "config", "update", GHOSTS[0], "--url-auth", "sprite"],
        ["sprites", "config", "update", GHOSTS[1], "--url-auth", "sprite", "--private-service", "ghost"],
    ]
    nodes = provision.read()["sprites"]
    assert nodes[GHOSTS[1]]["rules"] == DENY
    for node in GHOSTS[:2]:
        assert nodes[node]["auth"] == nodes[node].get("service_url_auth", {}).get("ghost", "sprite") == "sprite"


@pytest.mark.parametrize("overrides", [None, [], "sprite"])
def test_rejects_non_object_service_url_auth(provision: Provision, overrides: object) -> None:
    state = provision.read()
    state["sprites"][GHOSTS[0]]["service_url_auth"] = overrides
    provision.write(state)

    calls = provision(error="Invalid service access inventory")
    assert not changes(calls)


def test_seals_existing_fork_before_other_repairs_even_if_keeper_fails(provision: Provision) -> None:
    state = provision.read()
    state["sprites"][GHOSTS[0]]["labels"] = ["ytc-ghost", "stale"]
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
        sprite["services"].update(extra={"exposure": "authenticated"})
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
        assert repaired[node]["services"] == {
            "http": state["sprites"][node]["services"]["http"],
            "ghost": expected_service,
        }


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
    assert all(f"{node} access is private." in clean.stdout for node in GHOSTS)
    state["sprites"][KEEPER]["services"]["http"]["desired_state"] = "stopped"
    provision.write(state)
    stopped = report()
    assert stopped.returncode == 1
    assert "running http service" in stopped.stderr
    assert not stopped.stdout
    state["sprites"][KEEPER]["services"]["http"]["desired_state"] = "running"
    state["sprites"][KEEPER]["down"] = True
    provision.write(state)
    assert report().returncode == 1
    del state["sprites"][KEEPER]["down"]
    state["sprites"][GHOSTS[0]]["automations"] = [{"name": "leftover"}]
    state["sprites"][GHOSTS[1]]["services"]["other"] = {"exposure": "public"}
    state["sprites"][GHOSTS[2]]["automation_response"] = {"sprite": GHOSTS[0], "automations": []}
    provision.write(state)

    dirty = report()
    assert dirty.returncode != 0
    assert f"{GHOSTS[1]} access is public or could not be verified." in dirty.stderr
    assert "inside the cage" in dirty.stdout
    assert f"{GHOSTS[0]} has unexpected automations: leftover" in dirty.stderr
    assert f"{GHOSTS[1]} has unexpected services: other" in dirty.stderr
    assert f"Could not verify {GHOSTS[2]} automations" in dirty.stderr
    assert provision.read() == state


@pytest.mark.parametrize("mode", [(), ("--rebuild-ghosts",), ("--public",), ("--keep-public",)])
@pytest.mark.parametrize("node", [KEEPER, GHOSTS[-1]])
def test_foreign_names_stop_before_any_change(provision: Provision, mode: tuple[str, ...], node: str) -> None:
    state = provision.read()
    state["sprites"][node]["labels"] = ["foreign"]
    provision.write(state)
    assert not changes(provision(*mode, confirmation="public\n", error=node))
    assert provision.read() == state


def test_public_repairs_all_exposures_and_removes_foreign_http_before_prompt(provision: Provision) -> None:
    state = provision.read()
    node = GHOSTS[-1]
    ghost = state["sprites"][node]
    ghost["service_url_auth"] = {"unused": "public"}
    ghost["services"]["ghost"]["exposure"] = "public"
    ghost["services"]["http"] = {"process": {"argv": ["status"]}, "exposure": "authenticated"}
    ghost["automations"] = [{"name": "old"}]
    provision.write(state)
    provision("--public", confirmation="no\n", error="requires the word public")
    ghost = provision.read()["sprites"][node]
    assert ghost["services"]["ghost"]["exposure"] == "authenticated"
    assert ghost["service_url_auth"]["unused"] == "sprite"
    assert "process" not in ghost["services"].get("http", {})
    assert not ghost["automations"]


def test_persistent_public_exposure_blocks_publication(provision: Provision) -> None:
    state = provision.read()
    ghost = state["sprites"][TEMPLATE]
    ghost["stuck"] = True
    ghost["services"]["ghost"]["exposure"] = "public"
    provision.write(state)
    calls = provision("--public", confirmation="public\n", error=f"{TEMPLATE} still has public")
    assert ["sprites", "config", "update", KEEPER, "--url-auth", "public"] not in calls


def test_newly_registered_service_is_checked_before_use(provision: Provision) -> None:
    state = provision.read()
    ghost = state["sprites"][TEMPLATE]
    ghost["auth"] = "public"
    ghost["registered_exposure"] = "public"
    ghost["services"].pop("ghost")
    provision.write(state)
    calls = provision()
    assert ["sprites", "config", "update", TEMPLATE, "--url-auth", "sprite"] in calls
    assert provision.read()["sprites"][TEMPLATE]["services"]["ghost"]["exposure"] == "authenticated"


def test_public_options_reach_only_the_keeper_service(provision: Provision, monkeypatch: pytest.MonkeyPatch) -> None:
    options = {
        "YTC_PUBLIC_URL": "https://house.example/",
        "YTC_FILM_URL": "https://film.example/",
        "YTC_CODE_URL": "https://code.example/",
        "YTC_LIMITS_URL": "https://code.example/#limits",
        "YTC_OPEN_TO_ALL": "true",
        "YTC_CLIENT_ADDRESS_HEADER": "Example-Visitor",
        "YTC_STARTS_PER_DAY": "39",
        "YTC_CHOICES_PER_DAY": "9",
        "YTC_STARTS_PER_VISITOR": "7",
        "YTC_CHOICES_PER_VISITOR": "3",
    }
    for key, value in options.items():
        monkeypatch.setenv(key, value)
    calls = provision()
    assert all(f"{key}={value}" in provision.stderr for key, value in options.items())
    assert provision.read()["sprites"][KEEPER]["services"]["http"]["process"]["env"] == options
    assert ["sprites", "services", "restart", KEEPER, "http"] in calls
    assert all("YTC_" not in repr(call) for call in calls if KEEPER not in call)
    assert not changes(provision())
