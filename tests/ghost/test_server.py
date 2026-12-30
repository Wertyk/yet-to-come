import asyncio
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
from ghost import bootstrap
from ghost.adapters import server
from ghost.bootstrap import create_app
from uvicorn import Config
from uvicorn.protocols.http.h11_impl import H11Protocol
from uvicorn.server import ServerState

from tests.ghost.support import BRIEF, answer, call, wait_for_exit, wait_for_file
from tests.timing import HANG_TIMEOUT


@pytest.fixture
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    # The test wrapper always runs this fixed command, regardless of the model's arguments.
    monkeypatch.delenv("GHOST_SEALED", raising=False)
    monkeypatch.setenv(
        "GHOST_SHELL_WRAPPER", json.dumps(["/bin/sh", "-c", "sleep 60 & echo $! > pid.tmp; mv pid.tmp child; wait"])
    )
    app = create_app(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ghost") as http,
    ):
        yield http


async def begin(client: httpx.AsyncClient) -> None:
    assert (await client.post("/runs", json=BRIEF.model_dump(mode="json"))).status_code == 201


NEXT = "/runs/life1/next"
REPLY = "/runs/life1/reply"


def life_folder(root: Path) -> Path:
    (path,) = root.iterdir()
    return path


async def test_same_question_gives_the_same_request(client: httpx.AsyncClient) -> None:
    await begin(client)
    first, same = await asyncio.gather(client.get(NEXT, params={"after": 0}), client.get(NEXT, params={"after": 0}))
    assert first.status_code == 200
    assert first.content == same.content
    assert first.json()["seq"] == 1
    assert first.json()["kind"] == "model"
    with patch.object(server, "asyncio", wraps=asyncio) as timers:
        timers.timeout.return_value = asyncio.timeout(0)
        assert (await client.get(NEXT, params={"after": 1})).status_code == 204


async def test_repeated_reply_runs_nothing_twice(client: httpx.AsyncClient) -> None:
    await begin(client)
    await client.get(NEXT, params={"after": 0})
    body = answer(call("create_folder", path="Menu"), call("finish", summary="Made the folder.")).model_dump()
    replies = await asyncio.gather(*(client.post(REPLY, json=body) for _ in range(2)))
    assert [r.status_code for r in replies] == [204, 204]
    request = await client.get(NEXT, params={"after": 1})
    assert request.json() == {"kind": "tool", "seq": 2, "name": "create_folder", "arguments": {"path": "Menu"}}
    result = {"kind": "tool", "seq": 2, "ok": True, "text": "Made it."}
    assert (await client.post(REPLY, json=result)).status_code == 204
    again = await client.get(NEXT, params={"after": 2})
    assert again.json()["kind"] == "model"
    finish = answer(call("finish", summary="Made the folder.")).model_dump()
    assert (await client.post(REPLY, json={**finish, "seq": 3})).status_code == 204
    finished = await client.get(NEXT, params={"after": 3})
    assert finished.json() == {"kind": "finished", "seq": 4, "summary": "Made the folder."}
    assert (await client.post(REPLY, json=result)).status_code == 204
    assert (await client.get(NEXT, params={"after": 3})).content == finished.content
    assert (await client.post(REPLY, json={**result, "seq": 4})).status_code == 409


async def test_same_run_twice_changes_nothing(client: httpx.AsyncClient, tmp_path: Path) -> None:
    await begin(client)
    path = life_folder(tmp_path)
    (path / "kept").touch()
    first = await client.get(NEXT, params={"after": 0})
    assert (
        await client.post("/runs", json={**BRIEF.model_dump(mode="json"), "persona": "Changed."})
    ).status_code == 200
    assert (path / "kept").is_file()
    assert (await client.get(NEXT, params={"after": 0})).content == first.content


async def test_new_run_ends_the_old_life(client: httpx.AsyncClient, tmp_path: Path) -> None:
    await begin(client)
    old = life_folder(tmp_path)
    await client.get(NEXT, params={"after": 0})
    assert (await client.post(REPLY, json=answer(call("run", command="inspect")).model_dump())).status_code == 204
    async with asyncio.timeout(HANG_TIMEOUT):
        await wait_for_file(old / "child")
        pid = int((old / "child").read_text())
        waiting = asyncio.create_task(client.get(NEXT, params={"after": 1}), eager_start=True)
        new = {**BRIEF.model_dump(mode="json"), "run_id": "life2"}
        assert (await client.post("/runs", json=new)).status_code == 201
        assert (await waiting).status_code == 404
        assert not old.exists()
        await wait_for_exit(pid)
    assert (await client.get(NEXT, params={"after": 0})).status_code == 404
    assert (await client.post(REPLY, json=answer().model_dump())).status_code == 404
    assert (await client.get("/runs/life2/next", params={"after": 0})).json()["seq"] == 1


async def test_status_codes_and_failed_terminal(client: httpx.AsyncClient) -> None:
    await begin(client)
    await client.get(NEXT, params={"after": 0})
    assert (await client.post(REPLY, json={"kind": "tool", "seq": 1, "ok": True, "text": ""})).status_code == 409
    assert (await client.post(REPLY, json={**answer().model_dump(), "seq": 2})).status_code == 409
    assert (await client.post(REPLY, json={"kind": "other", "seq": 1})).status_code == 422
    for seq in (1, 2):
        await client.get(NEXT, params={"after": seq - 1})
        assert (await client.post(REPLY, json={**answer().model_dump(), "seq": seq})).status_code == 204
    failed = await client.get(NEXT, params={"after": 2})
    assert failed.json()["kind"] == "failed"
    assert failed.content == (await client.get(NEXT, params={"after": 2})).content
    assert (await client.get("/health")).status_code == 200
    assert BRIEF.run_id not in (await client.get("/health")).text
    for url in ("/docs", "/openapi.json", "/redoc"):
        assert (await client.get(url)).status_code == 404


async def test_body_limit_precedes_json_parsing_even_without_content_length(client: httpx.AsyncClient) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield b"?" * (2 * 1024 * 1024)
        yield b"!"
        pytest.fail("The server kept reading after the limit.")

    headers = {"Content-Type": "application/json"}
    assert (await client.post("/runs", headers=headers, content=chunks())).status_code == 413
    assert (
        await client.post("/runs", headers={**headers, "Content-Length": "2097153"}, content=b"?")
    ).status_code == 413
    assert (await client.post("/runs", headers=headers, content=b"?" * 2097152)).status_code == 422


async def test_sealed_bootstrap_never_logs_a_life_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GHOST_SEALED", "1")
    monkeypatch.delenv("GHOST_SHELL_WRAPPER", raising=False)
    monkeypatch.setenv("GHOST_HOME", str(tmp_path))
    with patch.object(bootstrap.jail, "check"), patch.object(bootstrap.uvicorn, "run") as serve:
        bootstrap.main()
    # Keep the test runner's handlers and let Uvicorn apply the bootstrap access policy to a real HTTP request.
    logger = logging.getLogger("uvicorn.access")
    handler = Mock(level=logging.NOTSET)
    monkeypatch.setattr(logger, "handlers", [handler])
    monkeypatch.setattr(logger, "propagate", False)
    monkeypatch.setattr(logger, "level", logging.INFO)
    config = Config(*serve.call_args.args, **serve.call_args.kwargs, log_config=None)
    state = ServerState()
    protocol = H11Protocol(config, state, {}, _loop=asyncio.get_running_loop())
    transport = Mock()
    transport.get_extra_info.return_value = None
    transport.is_closing.return_value = False
    protocol.connection_made(transport)
    key = "a1b2c3d4" * 4
    protocol.data_received(f"GET /runs/{key}/next?after=0 HTTP/1.1\r\nHost: local\r\n\r\n".encode())
    await asyncio.gather(*state.tasks)
    protocol.connection_lost(None)
    assert b"404" in transport.write.call_args_list[0].args[0]
    handler.handle.assert_not_called()
    assert not protocol.access_log


def test_unsealed_host_is_loopback(monkeypatch: pytest.MonkeyPatch) -> None:

    monkeypatch.delenv("GHOST_SEALED", raising=False)
    monkeypatch.setenv("GHOST_HOST", "0.0.0.0")  # noqa: S104
    monkeypatch.setenv("GHOST_SHELL_WRAPPER", '["wrapper"]')
    with patch.object(bootstrap.uvicorn, "run") as serve:
        bootstrap.main()
    assert serve.call_args.kwargs["host"] == "127.0.0.1"
