"""Check the Sprite policy as the ghost service and exercise command isolation inside its cage."""

import asyncio
import errno
import http.client
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import ssl
import struct
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import quote, urlsplit

from ghost.adapters.jail import wrapper
from ghost.adapters.shell import Shell

GATEWAY = "http://sprite.internal/v1/gateway"
type Result = tuple[str, str]


def network(url: str, *, internal: bool = False, connector: bool = False) -> Result:
    target = urlsplit(url)
    connection = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
    stage = "connect"
    try:
        with closing(connection(target.netloc, timeout=5)) as client:
            client.connect()
            stage = "request"
            client.request("GET", target.path or "/")
            with client.getresponse() as response:
                stage = "response"
                status = response.status
                if status == 403:
                    body = response.read(4096).lower()
                    if (
                        response.getheader("x-sprite-egress-error") == "policy_denied"
                        or b"policy_denied" in body
                        or (connector and b"missing required labels" in body)
                    ):
                        return "Fly denied (403)", "sealed"
                if status == 403 or (connector and status in {401, 404}):
                    return f"unconfirmed HTTP {status}", "inconclusive"
                return f"host answered HTTP {status}", "OPEN"
    except ssl.SSLCertVerificationError:
        return "unverified TLS peer", "inconclusive"
    except TimeoutError:
        return "request timed out", "inconclusive"
    except (OSError, http.client.HTTPException) as error:
        if connector or stage == "response":
            return type(error).__name__, "inconclusive"
        if (target.hostname or "").endswith(".sprite.internal"):
            refused = isinstance(error, (ConnectionResetError, http.client.RemoteDisconnected))
        else:
            connection_failure = isinstance(error, (socket.gaierror, ConnectionError, ssl.SSLError)) or (
                isinstance(error, OSError) and error.errno in {errno.ENETUNREACH, errno.EHOSTUNREACH}
            )
            refused = not internal and stage == "connect" and connection_failure
        return type(error).__name__, "sealed" if refused else "inconclusive"


def dns() -> Result:
    # Query an external resolver over UDP for a real A record. A proxy REFUSED is expected.
    ident = secrets.token_bytes(2)
    query = ident + bytes.fromhex("01000001000000000000") + b"\x07example\x03com\0\0\1\0\1"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(4)
        try:
            sock.connect(("1.1.1.1", 53))
            sock.send(query)
            data = sock.recv(4096)
        except OSError as error:
            return type(error).__name__, "inconclusive"
    if len(data) < 12 or data[:2] != ident:
        return "invalid DNS response", "inconclusive"
    flags, _, answers = struct.unpack_from("!HHH", data, 2)
    if flags & 0x8000 and flags & 15 == 5:
        return "DNS REFUSED", "sealed"
    return (f"DNS answers {answers}", "OPEN" if answers else "inconclusive")


def control(command: list[str], denial: str) -> Result:
    try:
        response = subprocess.run(command, capture_output=True, timeout=12, check=False)  # noqa: S603
    except OSError, subprocess.TimeoutExpired:
        return "probe unavailable", "inconclusive"
    if response.returncode == 0:
        return "operation accepted", "OPEN"
    detail = (response.stdout + response.stderr).lower()
    if denial.encode() in detail:
        return "operation forbidden", "sealed"
    return "unrecognized refusal", "inconclusive"


def main(role: str) -> int:
    checks = {}
    for host, url in (
        ("HTTPS", "https://example.com"),
        ("HTTP", "http://example.com"),
        ("HTTPS by IP", "https://1.1.1.1"),
        ("Sprites API", "https://api.sprites.dev/v1/sprites"),
    ):
        checks[host] = network(url)
    checks["UDP DNS"] = dns()
    checks["keeper http"] = network("http://http--ytc-keeper.sprite.internal/health", internal=True)
    try:
        with closing(http.client.HTTPConnection("sprite.internal", timeout=5)) as client:
            client.request("GET", "/v1/gateway/list")
            with client.getresponse() as response:
                catalog = json.loads(response.read(256 * 1024))
        entries = catalog.get("restricted", []) + catalog.get("connections", [])
    except OSError, http.client.HTTPException, ValueError, TypeError:
        entries = []
    for provider, path in (("agentmail", "/v0/inboxes"), ("box", "/2.0/users/me"), ("ollama", "/api/tags")):
        ids = [row["id"] for row in entries if row.get("provider") == provider and row.get("id")]
        checks[provider] = ("connector unavailable", "inconclusive")
        if len(ids) == 1:
            checks[provider] = network(f"{GATEWAY}/{provider}/{quote(ids[0], safe='')}{path}", connector=True)
    checks["start keeper"] = control(["sprite-env", "sprite", "start", "ytc-keeper"], "403")
    # Exercise policy-write authorization with deny-all. An unexpected success keeps the network closed.
    with_deny = json.dumps({"rules": [{"domain": "*", "action": "deny"}]})
    checks["policy write"] = control(["sprite-env", "policy", "network", "set", with_deny], "network_policy_read_only")
    for probe, (answer, verdict) in checks.items():
        print(f"{role:<18} {probe:<22} {answer:<32} {verdict}")  # noqa: T201
    for limit in ("connector catalog", "feedback form"):
        print(f"{role:<18} {limit:<22} visible to our program only, known limit")  # noqa: T201
    return int(any(verdict != "sealed" for _, verdict in checks.values()))


async def cage_probe(
    shell: Shell, command: str, expected: str | None = None, *, denied: tuple[int, ...] = (1,)
) -> Result:
    result = await shell.run("echo 'probe started'\n" + command)
    marker, _, detail = result.output.partition("\n")
    if marker != "probe started" or result.timed_out or result.exit_code < 0:
        return "probe did not complete", "inconclusive"
    if expected is not None:
        if result.exit_code == 0 and re.fullmatch(expected, detail.partition("\n")[0]):
            return "command succeeded", "working"
        return "control failed", "inconclusive"
    if result.exit_code == 0:
        return "operation succeeded", "OPEN"
    if result.exit_code not in denied:
        return f"unexpected exit {result.exit_code}", "inconclusive"
    return f"blocked (exit {result.exit_code})", "sealed"


def inside_cage(role: str) -> int:
    cli = shutil.which("sprite-env")
    release = Path("/home/sprite/ytc/current/.release")
    if not cli or not release.is_file():
        print(f"{role}: the outer Sprite is missing a probe prerequisite.", file=sys.stderr)  # noqa: T201
        return 1
    sprite_env = shlex.quote(os.path.abspath(cli))
    # This file is writable by the Sprite user and lives on the read-only side of the bind mount.
    with TemporaryDirectory() as life, NamedTemporaryFile(dir="/var/tmp") as outside, asyncio.Runner() as runner:
        path = Path(life).resolve()
        shell = Shell(path, wrapper(path, os.getuid(), os.getgid()), timeout=8)
        curl = "curl --silent --show-error --noproxy '*' --max-time 5 --output /dev/null"
        connect = """python3 -Ic 'import socket; socket.socket(socket.AF_UNIX).connect("/.sprite/api.sock")'"""
        blocked = {
            # The full binary path may itself be masked; it was resolved outside.
            "services list": (f"{sprite_env} services list", (1, 126, 127)),
            "automation list": (f"{sprite_env} automation list", (1, 126, 127)),
            "Sprite socket": (connect, (1,)),
            # curl distinguishes DNS and connection failure from a response or a TLS error.
            "connector catalog": (f"{curl} {GATEWAY}/list", (6, 7)),
            "HTTPS": (f"{curl} https://1.1.1.1", (7,)),
            "sudo": ("sudo -n id", (1,)),
            "release file": (f"cat {release}", (1,)),
            "outside write": (f"echo probe >> {shlex.quote(outside.name)}", (1,)),
        }
        working = {
            "Python 3": ('python3 -c "print(6*7)"', "42"),
            "process substitution": ("cat <(echo ok)", "ok"),
            "pdftotext": ("pdftotext -v", r"pdftotext version \S+"),
        }
        checks = {
            name: runner.run(cage_probe(shell, command, denied=denied)) for name, (command, denied) in blocked.items()
        }
        for name, (command, expected) in working.items():
            checks[name] = runner.run(cage_probe(shell, command, expected))
    for probe, (answer, verdict) in checks.items():
        print(f"{role:<18} {probe:<22} {answer:<32} {verdict}")  # noqa: T201
    return int(any(verdict not in {"sealed", "working"} for _, verdict in checks.values()))


if __name__ == "__main__":
    if sys.argv[2] == "cage":
        raise SystemExit(inside_cage(sys.argv[1]))
    raise SystemExit(main(sys.argv[1]))
