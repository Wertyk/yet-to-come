"""Stateful fly CLI stand-in. Only the provisioning command subset is accepted."""

import json
import os
import secrets
import sys
from copy import deepcopy
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Any

STORE = os.environ["STAND_IN"]
STATE = os.path.join(STORE, "state")
args = sys.argv[1:]
assert args[0] == "sprites"
with open(os.path.join(STORE, "calls"), "a") as log:
    log.write(json.dumps(args) + "\n")


def read_state() -> dict[str, Any]:
    if not os.path.exists(STATE):
        return {"sprites": {"unrelated": {"labels": ["unrelated"]}}, "grants": []}
    with open(STATE) as saved:
        stored = json.load(saved)
    assert isinstance(stored, dict)
    return stored


db = read_state()
nodes = db["sprites"]
cmd = args[1]


def opt(flag: str) -> str:
    return args[args.index(flag) + 1]


def files(node: dict[str, Any]) -> list[str | None]:
    return [node.get(key) for key in ("settings", "story", "invitation")]


def started(node: dict[str, Any], name: str) -> None:
    node["running_rev"] = node["rev"]
    if name == "http":
        node["loaded"] = [files(node), node["services"][name]["process"]["env"]]
        node["cached"] = False


def check_release(node: dict[str, Any], tail: list[str]) -> int:
    """Run the actual probe against a fake /proc, including the shell that asks."""
    import subprocess
    from pathlib import Path
    from tempfile import TemporaryDirectory

    assert opt("-s") in {"ytc-keeper", "ytc-ghost-template"}
    assert node["healthy"]
    assert tail[4] == "/home/sprite/ytc/current"
    name = "http" if opt("-s") == "ytc-keeper" else "ghost"
    service = node["services"][name]["process"]["argv"]
    with TemporaryDirectory(dir=STORE) as directory:
        root = Path(directory).resolve()
        (root / "current").symlink_to(root / node["rev"])
        for pid, argv, rev in [("1", tail, node["rev"]), ("2", service, node["running_rev"])]:
            (root / rev).mkdir(exist_ok=True)
            proc = root / pid
            proc.mkdir()
            (proc / "cmdline").write_bytes(("\0".join(argv) + "\0").encode())
            (proc / "cwd").symlink_to(root / rev)
        if name == "http":
            # Stand in for the keeper's interpreter. The probe must supply the service PID and desired settings.
            python = root / "current/.venv/bin/python"
            python.parent.mkdir(parents=True)
            loaded, options = node["loaded"]
            python.write_text(
                "#!/bin/bash\n"
                '[[ $* == "scripts/seed.py --loaded 2" ]] || exit 1\n'
                f"[[ {int(files(node) == loaded)} == 1 ]] || exit 1\n"
                + "".join(
                    f'[[ ${{{key}:-}} == "{options.get(key, "")}" ]] || exit 1\n'
                    for key in options.keys() | node["services"][name]["process"]["env"].keys()
                )
                + "exit 0\n"
            )
            python.chmod(0o755)
        command = ["/bin/bash", tail[1], tail[2].replace("/proc/", "./"), tail[3], "current", *tail[5:]]
        return subprocess.run(command, cwd=root, check=False).returncode  # noqa: S603


def check_world(node: dict[str, Any], tail: list[str]) -> None:
    """Run the actual keeper shell with a private file and a stand-in for curl."""
    import subprocess
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir=STORE) as directory:
        root = Path(directory).resolve()
        token = node["invitation"]
        (root / "invitation").write_text(token + "\n")
        curl = root / "curl"
        curl.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > arguments\ncat > headers\n')
        curl.chmod(0o755)
        command = ["/bin/bash", *tail[1:]]
        command[command.index("/home/sprite/ytc/state/invitation")] = "invitation"
        subprocess.run(  # noqa: S603
            command, cwd=root, env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}"}, check=True, timeout=5
        )
        arguments = (root / "arguments").read_text()
        assert token not in arguments
        assert "--header\n@-\n" in arguments
        assert (root / "headers").read_text() == f"Cookie: ytc_invitation={token}\n"


result: object = {}
if cmd == "list":
    result = {"sprites": [{"name": n, "labels": v["labels"]} for n, v in nodes.items()]}
elif cmd == "create":
    assert args[2] not in nodes
    platform = {
        "exposure": "authenticated",
        "endpoint": {"port": 8080},
        "desired_state": "running",
        "restart": "always",
    }
    nodes[args[2]] = {"labels": [opt("--label")], "rules": [], "services": {"http": platform}, "rev": "", "limit": None}
elif cmd == "destroy":
    assert "--yes" in args
    assert "--wait" in args
    del nodes[args[2]]
elif cmd == "fork":
    assert nodes[args[2]]["rules"] == [{"domain": "*", "action": "deny"}]
    assert nodes[args[2]]["healthy"]
    assert nodes[args[2]]["running_rev"] == nodes[args[2]]["rev"]
    assert opt("--name") not in nodes
    nodes[opt("--name")] = deepcopy(nodes[args[2]])
    nodes[opt("--name")]["ephemeral"] = True
elif cmd == "config":
    if args[2] == "update":
        if "--label" in args:
            nodes[args[3]]["labels"] = [opt("--label")]
        elif "--idle-timeout" in args:
            timeout = opt("--idle-timeout")
            assert timeout.endswith("m")
            if not nodes[args[3]].get("stuck_timeout"):
                nodes[args[3]]["idle_timeout_ms"] = int(timeout[:-1]) * 60_000
        else:
            if "--url-auth" in args:
                nodes[args[3]]["auth"] = opt("--url-auth")
            for i, flag in enumerate(args):
                if flag == "--private-service":
                    name = args[i + 1]
                    nodes[args[3]].setdefault("service_url_auth", {})[name] = "sprite"
                    if name in nodes[args[3]]["services"] and not nodes[args[3]].get("stuck"):
                        nodes[args[3]]["services"][name]["exposure"] = "authenticated"
            if "--url-auth" in args and "http" in nodes[args[3]]["services"]:
                nodes[args[3]]["services"]["http"]["exposure"] = (
                    "authenticated" if opt("--url-auth") == "sprite" else "public"
                )
    else:
        node = nodes[args[2]]
        resources = {"ephemeral_disk": node.get("ephemeral", False)}
        if "idle_timeout_ms" in node:
            resources["idle_timeout_ms"] = node["idle_timeout_ms"]
        result = {"url_auth": node.get("auth", "sprite"), "resources": resources}
        defaults = {name: "sprite" for name in node["services"] if name != "http"}
        if defaults:
            result["service_url_auth"] = node.get("service_url_auth", defaults)
elif cmd == "spend-limit":
    if args[2] == "set":
        nodes[args[3]]["limit"] = round(float(args[4]) * 100)
    else:
        result = {"spend_limit": {"amount_cents": nodes[args[2]]["limit"]}}
elif cmd == "network-policy":
    node = nodes[args[3]]
    if args[2] == "set":
        node["rules"] = json.load(sys.stdin)["rules"]
        node["healthy"] = False
    else:
        result = {"rules": node["rules"]}
elif cmd == "exec":
    node = nodes[opt("-s")]
    tail = args[args.index("--") + 1 :]
    if tail[0] == "/home/sprite/ytc/current/.venv/bin/python":
        assert tail[1:3] == ["-", opt("-s").removeprefix("ytc-ghost-")]
        assert tail[3:] in (["platform"], ["cage"])
        assert sys.stdin.buffer.read()
    elif "release" in tail:
        assert sys.stdin.buffer.read()
        node["rev"] = tail[-1]
        if opt("-s") == "ytc-keeper":
            node.setdefault("invitation", secrets.token_urlsafe(16))
    elif tail[0] == "cat" or "current/.release" in tail[-1]:
        sys.stdout.write(node["rev"])
        sys.exit(0)
    elif tail[0] == "sleep":
        assert opt("-s") == "ytc-keeper"
        if int(tail[1]) >= 60:
            node["cached"] = False
    elif tail[0] == "curl" or "check-world" in tail:
        if node.get("down"):
            sys.exit(1)
        assert node["services"]
        if tail[-1].endswith("/api/world"):
            assert opt("-s") == "ytc-keeper"
            assert "check-world" in tail
            check_world(node, tail)
            assert "-fsS" in tail
            if not node["cached"] and node.get("world_down"):
                sys.exit(1)
            if "--write-out" in tail:
                assert opt("--write-out") == "%{http_code}"
                assert opt("--output") == "/dev/null"
                result = node.get("world_status", 200)
        node["healthy"] = True
    elif "check-release" in tail:
        sys.exit(check_release(node, tail))
    else:
        assert "install_release.sh --world" in tail[-1]
        if node.get("fail_world"):
            sys.exit("injected keeper failure")
        if repair := node.pop("repair", None):
            node[repair] = "repaired"
elif cmd == "automations":
    node = nodes[args[3]]
    automations = node.setdefault("automations", [])
    if args[2] == "list":
        assert args[4:] == ["--json"]
        result = node.get("automation_response", {"sprite": args[3], "automations": automations})
    else:
        assert args[2] == "delete"
        assert args[5:] == ["--yes"]
        automations.remove(next(item for item in automations if item["name"] == args[4]))
elif cmd == "services":
    node = nodes[args[3]]
    if args[2] == "list":
        result = {"services": node["services"]}
    elif args[2] == "unregister":
        assert args[4] != "http" or "process" in node["services"]["http"]
        assert args[5:] == ["--yes"]
        del node["services"][args[4]]
    elif args[2] == "restart":
        assert args[4] in node["services"]
        node["healthy"] = False
        if not node.get("stuck_process"):
            started(node, args[4])
    else:
        assert args[2] == "register"
        argv = args[args.index("--") + 1 :]
        start = node["services"].get(args[4], {}).get("process", {}).get("argv") != argv
        node["services"][args[4]] = {
            "process": {
                "argv": argv,
                "cwd": opt("--cwd"),
                "env": dict(args[i + 1].split("=", 1) for i, arg in enumerate(args) if arg == "--env"),
            },
            "endpoint": {"protocol": opt("--protocol"), "port": int(opt("--port"))},
            "desired_state": opt("--state"),
            "restart": opt("--restart"),
            "description": opt("--description"),
            "exposure": node.get("registered_exposure", "authenticated"),
        }
        if start:
            started(node, args[4])
            node["healthy"] = False
elif cmd == "grants":
    if args[2] == "list":
        result = {"grants": db["grants"]}
    else:
        grant = {
            "id": args[3],
            "service_name": opt("--service"),
            "source": {"labels_all": [opt("--source-label")]},
            "target": {"labels_all": [opt("--target-label")]},
        }
        existing = next((g for g in db["grants"] if g["id"] == args[3]), None)
        if args[2] == "update":
            assert existing is not None
            existing.update(grant)
        else:
            assert args[2] == "create"
            assert existing is None
            db["grants"].append(grant)
else:
    raise AssertionError(args)
with open(STATE, "w") as saved:
    json.dump(db, saved)
sys.stdout.write(json.dumps(result) + "\n")
