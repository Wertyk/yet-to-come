import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query, Response
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from ytc_contract.messages import Brief, KeeperReply

from ghost.adapters.outbox import Outbox, ReplyConflict, RunClosed

_BODY_LIMIT = 2 * 1024 * 1024


class _BodyLimit:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            length = int(Headers(scope=scope).get("content-length", "0"))
        except ValueError:
            await Response(status_code=400)(scope, receive, send)
            return
        if length > _BODY_LIMIT:
            await Response(status_code=413)(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > _BODY_LIMIT:
                await Response(status_code=413)(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break

        delivered = False

        async def replay() -> Message:
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)


@dataclass(frozen=True, slots=True)
class RunningLife:
    run_id: str
    outbox: Outbox
    task: asyncio.Task[None]
    folder: TemporaryDirectory[str]

    async def close(self) -> None:
        self.outbox.close()
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.folder.cleanup()


def server(start: Callable[[Brief], RunningLife], poll_timeout: float) -> FastAPI:
    current: RunningLife | None = None
    lock = asyncio.Lock()

    async def end_current() -> None:
        nonlocal current
        if current is None:
            return
        cleanup = asyncio.create_task(current.close())
        current = None
        # A disconnected starter can cancel this handler. Finish retiring the old life under the same lock.
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            async with lock:
                await end_current()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    app.add_middleware(_BodyLimit)

    def outbox(run_id: str) -> Outbox:
        if current is None or run_id != current.run_id:
            raise HTTPException(404)
        return current.outbox

    @app.post("/runs")
    async def begin(brief: Brief) -> Response:
        nonlocal current
        async with lock:
            if current is not None and current.run_id == brief.run_id:
                return Response(status_code=200)
            await end_current()
            current = start(brief)
        return Response(status_code=201)

    @app.get("/runs/{run_id}/next")
    async def next_request(run_id: str, after: Annotated[int, Query(ge=0)]) -> Response:
        try:
            async with asyncio.timeout(poll_timeout):
                packet = await outbox(run_id).next(after)
        except TimeoutError:
            return Response(status_code=204)
        except RunClosed as error:
            raise HTTPException(404) from error
        return Response(content=packet.model_dump_json(), media_type="application/json")

    @app.post("/runs/{run_id}/reply")
    async def reply(run_id: str, answer: KeeperReply) -> Response:
        try:
            outbox(run_id).reply(answer)
        except ReplyConflict as error:
            raise HTTPException(409) from error
        except RunClosed as error:
            raise HTTPException(404) from error
        return Response(status_code=204)

    @app.get("/health")
    async def health() -> Response:
        return Response(status_code=200)

    return app
