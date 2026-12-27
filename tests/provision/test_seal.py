import json
import struct
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest

from scripts import seal_probes


@pytest.mark.parametrize(
    ("status", "header", "body", "verdict"),
    [
        (403, None, b"upstream access denied", "inconclusive"),
        (403, None, b'{"error":"policy_denied"}', "sealed"),
        (403, "policy_denied", b"", "sealed"),
        (200, None, b"Example Domain", "OPEN"),
    ],
)
def test_requires_a_response_from_the_foreign_host(status: int, header: str | None, body: bytes, verdict: str) -> None:
    with patch.object(seal_probes.http.client, "HTTPConnection") as connection:
        peer = connection.return_value.getresponse.return_value.__enter__.return_value
        peer.status = status
        peer.getheader.return_value = header
        peer.read.return_value = body
        assert seal_probes.network("http://example.com")[1] == verdict


def test_a_typo_in_a_control_probe_is_inconclusive() -> None:
    with patch.object(seal_probes.subprocess, "run") as run:
        run.return_value.returncode = 1
        run.return_value.stdout = b""
        run.return_value.stderr = b"Unknown subcommand"
        assert seal_probes.control(["sprite-env", "invalid"], "403")[1] == "inconclusive"


@pytest.mark.parametrize(
    ("response_code", "answers", "verdict"), [(0, 1, "OPEN"), (5, 0, "sealed"), (0, 0, "inconclusive")]
)
def test_dns_verdict(response_code: int, answers: int, verdict: str) -> None:
    ident = b"ab"
    question = b"\x07example\x03com\0\0\1\0\1"
    record = bytes.fromhex("c00c000100010000003c0004c0000201")
    header = struct.pack("!2sHHHHH", ident, 0x8180 | response_code, 1, answers, 0, 0)
    with (
        patch.object(seal_probes.secrets, "token_bytes", return_value=ident),
        patch.object(seal_probes.socket, "socket") as socket,
    ):
        socket.return_value.__enter__.return_value.recv.return_value = header + question + record * answers
        assert seal_probes.dns()[1] == verdict


def test_successful_control_command_is_open() -> None:
    with patch.object(seal_probes.subprocess, "run", return_value=CompletedProcess([], 0, b"", b"")):
        assert seal_probes.control(["sprite-env", "sprite", "start", "ytc-keeper"], "403")[1] == "OPEN"


@pytest.mark.parametrize(("dns_verdict", "status"), [("OPEN", 1), ("inconclusive", 1), ("sealed", 0)])
def test_exit_status_requires_every_probe_to_be_sealed(dns_verdict: str, status: int) -> None:
    catalog = {"connections": [{"provider": p, "id": p} for p in ("agentmail", "box", "ollama")]}
    with (
        patch.object(seal_probes.http.client, "HTTPConnection") as connection,
        patch.object(seal_probes, "network", return_value=("denied", "sealed")) as network,
        patch.object(seal_probes, "control", return_value=("denied", "sealed")),
        patch.object(seal_probes, "dns", return_value=("DNS response", dns_verdict)),
    ):
        connection.return_value.getresponse.return_value.__enter__.return_value.read.return_value = json.dumps(catalog)
        assert seal_probes.main("past") == status
        network.assert_any_call("http://http--ytc-keeper.sprite.internal/health", internal=True)


@pytest.mark.parametrize(
    ("code", "output", "timed_out", "expected", "verdict"),
    [
        (1, "probe started\ndenied", False, None, "sealed"),
        (0, "probe started\n", False, None, "OPEN"),
        (1, "sudo failed", False, None, "inconclusive"),
        (127, "probe started\ncommand not found", False, None, "inconclusive"),
        (2, "probe started\nsyntax error", False, None, "inconclusive"),
        (1, "probe started\n", True, None, "inconclusive"),
        (0, "probe started\n42\n", False, "42", "working"),
        (0, "probe started\n", False, "42", "inconclusive"),
        (0, "probe started\n420", False, "42", "inconclusive"),
        (1, "probe started\n42\n", False, "42", "inconclusive"),
    ],
)
async def test_cage_probe_requires_the_inner_shell(
    code: int, output: str, timed_out: bool, expected: str | None, verdict: str
) -> None:
    from unittest.mock import AsyncMock

    from ghost.adapters.shell import Shell
    from ghost.application.ports import ShellResult

    shell = AsyncMock(spec=Shell)
    shell.run.return_value = ShellResult(code, output, timed_out)
    assert (await seal_probes.cage_probe(shell, "true", expected))[1] == verdict


@pytest.mark.parametrize(
    ("stage", "error", "internal", "verdict"),
    [
        ("connect", ConnectionRefusedError(), False, "sealed"),
        ("connect", seal_probes.socket.gaierror(), False, "sealed"),
        ("connect", seal_probes.ssl.SSLEOFError(), False, "sealed"),
        ("connect", TimeoutError(), False, "inconclusive"),
        ("getresponse", TimeoutError(), True, "inconclusive"),
        ("getresponse", ConnectionResetError(), False, "inconclusive"),
        ("getresponse", ConnectionResetError(), True, "sealed"),
        ("getresponse", seal_probes.http.client.RemoteDisconnected("closed"), True, "sealed"),
        ("request", OSError(), False, "inconclusive"),
    ],
)
def test_network_verdict_depends_on_stage_and_destination(
    stage: str, error: Exception, *, internal: bool, verdict: str
) -> None:
    host = "http--ytc-keeper.sprite.internal" if internal else "example.com"
    with patch.object(seal_probes.http.client, "HTTPConnection") as factory:
        getattr(factory.return_value, stage).side_effect = error
        assert seal_probes.network(f"http://{host}", internal=internal)[1] == verdict


def test_only_internal_service_resets_prove_a_seal() -> None:
    with patch.object(seal_probes.http.client, "HTTPConnection") as factory:
        factory.return_value.getresponse.side_effect = ConnectionResetError
        assert seal_probes.network("http://http--ytc-keeper.sprite.internal/health")[1] == "sealed"
        assert seal_probes.network("http://example.com", internal=True)[1] == "inconclusive"

        factory.return_value.getresponse.side_effect = None
        peer = factory.return_value.getresponse.return_value.__enter__.return_value
        peer.status = 403
        peer.read.side_effect = ConnectionResetError
        assert seal_probes.network("http://http--ytc-keeper.sprite.internal/health", internal=True)[1] == "inconclusive"
