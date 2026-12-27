"""Stateful fly CLI stand-in. Only the provisioning command subset is accepted."""

import json
import os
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
    assert opt("--name") not in nodes
    nodes[opt("--name")] = deepcopy(nodes[args[2]])
    nodes[opt("--name")]["ephemeral"] = True
elif cmd == "config":
    if args[2] == "update":
        if "--label" in args:
            nodes[args[3]]["labels"] = [opt("--label")]
        else:
            if "--url-auth" in args:
                nodes[args[3]]["auth"] = opt("--url-auth")
            service_access = nodes[args[3]].setdefault("service_url_auth", {})
            for i, flag in enumerate(args):
                if flag == "--private-service":
                    name = args[i + 1]
                    service_access[name] = "sprite"
                    if name in nodes[args[3]]["services"] and not nodes[args[3]].get("stuck"):
                        nodes[args[3]]["services"][name]["exposure"] = "authenticated"
            if "--url-auth" in args and "http" in nodes[args[3]]["services"]:
                nodes[args[3]]["services"]["http"]["exposure"] = (
                    "authenticated" if opt("--url-auth") == "sprite" else "public"
                )
    else:
        result = {
            "url_auth": nodes[args[2]].get("auth", "sprite"),
            "service_url_auth": nodes[args[2]].get("service_url_auth", {}),
            "resources": {"ephemeral_disk": nodes[args[2]].get("ephemeral", False)},
        }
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
    elif tail[0] == "cat" or "current/.release" in tail[-1]:
        sys.stdout.write(node["rev"])
        sys.exit(0)
    elif tail[0] == "curl":
        if node.get("down"):
            sys.exit(1)
        assert node["services"]
        node["healthy"] = True
    else:
        assert "install_release.sh --world" in tail[-1]
        if node.get("fail_world"):
            sys.exit("injected keeper failure")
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
    else:
        assert args[2] == "register"
        node["services"][args[4]] = {
            "process": {
                "argv": args[args.index("--") + 1 :],
                "cwd": opt("--cwd"),
                "env": dict([opt("--env").split("=")]) if "--env" in args else {},
            },
            "endpoint": {"protocol": opt("--protocol"), "port": int(opt("--port"))},
            "desired_state": opt("--state"),
            "restart": opt("--restart"),
            "description": opt("--description"),
            "exposure": node.get("registered_exposure", "authenticated"),
        }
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
