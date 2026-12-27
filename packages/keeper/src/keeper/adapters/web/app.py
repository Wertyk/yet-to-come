import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import partial
from itertools import count
from pathlib import Path
from typing import cast

from fastapi import FastAPI, Request
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Lifespan, Message, Receive, Scope, Send
from ytc_contract.messages import Ghost

from keeper.adapters.web.events import Events
from keeper.adapters.web.views import GHOSTS, View, Views
from keeper.application.driver import Driver
from keeper.application.errors import Busy, DailyLimit, FutureClosed, WorldChanged, warn_attempt
from keeper.application.ports import Run

STATIC = Path(__file__).with_name("static")
HEARTBEAT = 15
HEADERS = {
    "content-security-policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
}
MISSING = "This run could not be found, so open the home page to start another."
BUSY = "Someone else's ghosts are out. Yours are next."
RETRY = "The keeper could not finish this request, so please try again."
RUN_LIMIT = "Today's errands are used up, so press Show me three futures after midnight UTC."


def _valid_text(value: object, limit: int) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= limit
        and not any(0xD800 <= ord(c) <= 0xDFFF for c in value)
    )


def error(status: int, sentence: str) -> JSONResponse:
    return JSONResponse({"detail": sentence}, status_code=status)


def busy() -> JSONResponse:
    return JSONResponse({"detail": BUSY}, status_code=409, headers={"Retry-After": "5"})


class ResponsePolicy:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message["headers"].extend((k.encode(), v.encode()) for k, v in HEADERS.items())
                if scope["path"].startswith("/api/"):
                    message["headers"].append((b"cache-control", b"no-store"))
            await send(message)

        try:
            request = Request(scope, receive)
            is_json = request.headers.get("content-type", "").partition(";")[0].strip().lower() == "application/json"
            if scope["method"] == "POST" or is_json:
                if not is_json:
                    await error(415, "This request needs JSON, so send it as application/json.")(
                        scope, receive, headers
                    )
                    return
                body = bytearray()
                async for chunk in request.stream():
                    if len(body) + len(chunk) > 8192:
                        await error(413, "Please shorten the request to 8 KB and send it again.")(
                            scope, receive, headers
                        )
                        return
                    body.extend(chunk)
                if scope["method"] == "POST":
                    try:
                        request.state.payload = json.loads(body)
                    except ValueError, RecursionError:
                        await error(422, "Please correct the JSON and send it again.")(scope, receive, headers)
                        return
            await self.app(scope, receive, headers)
        except ClientDisconnect:
            return
        except Exception as exc:
            if started:
                raise
            warn_attempt("unavailable", "serve request", exc)
            await error(503, RETRY)(scope, receive, headers)


async def frames(signal: asyncio.Event, read: Callable[[], Awaitable[View]]) -> AsyncIterator[str]:
    previous: View | None = None
    sequence = count(1)

    def frame(kind: str, data: View) -> str:
        # Numbers last only for this connection. A gap asks for a fresh snapshot.
        payload = json.dumps(data, separators=(",", ":"))
        return f"id: {next(sequence)}\nevent: {kind}\ndata: {payload}\n\n"

    clock = asyncio.get_running_loop()
    heartbeat = clock.time() + HEARTBEAT
    while True:
        signal.clear()
        current = await read()
        parts = []
        if previous is None:
            parts.append(frame("snapshot", current))
        else:
            for ghost, state in current["ghosts"].items():
                if state != previous["ghosts"][ghost]:
                    parts.append(frame("ghost", state))
            rest = {k: v for k, v in current.items() if k != "ghosts"}
            if any(previous[k] != v for k, v in rest.items()):
                parts.append(frame("run", rest))
        previous = current
        if clock.time() >= heartbeat:
            parts.append(": still here\n\n")
            heartbeat = clock.time() + HEARTBEAT
        if parts:
            yield "".join(parts)
        try:
            async with asyncio.timeout_at(heartbeat):
                await signal.wait()
        except TimeoutError:
            pass


class Reader(StreamingResponse):
    def __init__(self, stream: AsyncIterator[str], release: Callable[[], None]) -> None:
        super().__init__(stream, media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})
        self.release = release

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.release()


def create_app(events: Events, views: Views, lifespan: Lifespan[FastAPI] | None = None) -> FastAPI:
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    app.add_middleware(ResponsePolicy)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    def driver() -> Driver:
        return cast(Driver, app.state.driver)

    async def known(run_id: str) -> Run:
        run = await driver().runs.get_run(run_id)
        if run is None:
            raise HTTPException(404)
        return run

    async def view(run_id: str) -> View:
        return views.run(await known(run_id), events.progress.get(run_id, {}), driver().start_run.load.now.tzinfo)

    @app.exception_handler(HTTPException)
    async def missing(request: Request, exc: HTTPException) -> Response:
        return error(
            exc.status_code, MISSING if exc.status_code == 404 else "Please use the page to send this request."
        )

    @app.get("/health")
    async def health() -> Response:
        return JSONResponse({"status": "ok"})

    @app.get("/")
    async def home() -> Response:
        return FileResponse(STATIC / "index.html")

    @app.get("/r/{run_id}")
    async def page(run_id: str) -> Response:
        run = await driver().runs.get_run(run_id)
        return FileResponse(STATIC / "index.html", status_code=404 if run is None else 200)

    @app.get("/api/world")
    async def world() -> Response:
        return JSONResponse(views.world(await driver().start_run.load.inbox(), driver().owner_name))

    @app.post("/api/runs")
    async def start(request: Request) -> Response:
        body = request.state.payload
        if not isinstance(body, dict) or set(body) - {"errand", "letter"} or not _valid_text(body.get("errand"), 300):
            return error(422, "Enter an errand of 1 to 300 characters and press Show me three futures.")
        if "letter" in body and not _valid_text(body["letter"], 1000):
            return error(422, "Write a letter of 1 to 1000 characters or leave it out and try again.")
        try:
            run_id = await driver().start(body["errand"], body.get("letter"))
        except Busy:
            return busy()
        except DailyLimit:
            return error(429, RUN_LIMIT)
        except Exception:
            # Loading a world logs the attempt with the reserved run id.
            return error(503, RETRY)
        return JSONResponse({"run_id": run_id}, status_code=201)

    @app.get("/api/runs/{run_id}")
    async def state(run_id: str) -> Response:
        return JSONResponse(await view(run_id))

    @app.get("/api/runs/{run_id}/events")
    async def stream(run_id: str) -> Response:
        await known(run_id)
        signal = events.subscribe(run_id)
        if signal is None:
            return error(429, "Twenty windows are watching this run, so close one and reload.")
        return Reader(frames(signal, partial(view, run_id)), partial(events.unsubscribe, run_id, signal))

    @app.post("/api/runs/{run_id}/choose")
    async def choose(run_id: str, request: Request) -> Response:
        await known(run_id)
        body = request.state.payload
        if body == {"ghost": "believer"}:
            return error(409, "This ghost only rehearses, so choose one of the three original windows.")
        if not isinstance(body, dict) or set(body) != {"ghost"} or body["ghost"] not in GHOSTS:
            return error(422, "Select a ghost and press Let this one happen.")
        ghost = cast(Ghost, body["ghost"])
        try:
            commit = await driver().choose(run_id, ghost)
        except FutureClosed:
            return error(409, "This future is unavailable, so choose a finished open window.")
        except WorldChanged as refusal:
            return error(409, str(refusal))
        except Busy:
            return error(409, "Another choice is being carried out, so try this window again shortly.")
        except DailyLimit:
            return error(429, "Today's choices are used up, so choose again after midnight UTC.")
        if commit.ghost != ghost:
            return error(409, "Another future was chosen, so look at the open window.")
        return JSONResponse({"run_id": run_id, "ghost": ghost}, status_code=202)

    @app.post("/api/runs/{run_id}/believe")
    async def believe(run_id: str, request: Request) -> Response:
        await known(run_id)
        if request.state.payload != {}:
            return error(422, "Use the letter already in this run and press Send a ghost who believes it.")
        try:
            await driver().believe(run_id)
        except Busy:
            return busy()
        except DailyLimit:
            return error(429, RUN_LIMIT)
        except FutureClosed:
            return error(409, "This run cannot send another ghost, so look at the existing windows.")
        return JSONResponse({"run_id": run_id}, status_code=202)

    @app.post("/api/runs/{run_id}/look-again")
    async def look_again(run_id: str, request: Request) -> Response:
        run = await known(run_id)
        if request.state.payload != {}:
            return error(422, "Press Look again to check the original choice.")
        if not run.commit or run.commit.phase != "unreadable":
            return error(409, "There is no unfinished comparison to retry, so check the chosen window.")
        try:
            await driver().look_again(run_id)
        except Busy:
            return error(409, "Another choice is being carried out, so press Look again shortly.")
        return JSONResponse({"run_id": run_id}, status_code=202)

    return app
