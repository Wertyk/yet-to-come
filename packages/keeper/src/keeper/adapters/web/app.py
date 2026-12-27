import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import partial
from html import escape
from itertools import count
from pathlib import Path
from typing import cast

from fastapi import FastAPI, Request
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Lifespan, Message, Receive, Scope, Send
from ytc_contract.messages import Ghost

from keeper.adapters.web.events import Events
from keeper.adapters.web.invitation import Invitation
from keeper.adapters.web.readings import PageReadings
from keeper.adapters.web.recording import Playback
from keeper.adapters.web.views import GHOSTS, View, Views
from keeper.adapters.web.visitors import DayChanged, Visitors
from keeper.application.driver import Driver
from keeper.application.errors import Busy, DailyLimit, FutureClosed, WorldChanged, warn_attempt
from keeper.application.ports import ChoiceAllowance, Run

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


def exhausted(exc: DailyLimit, *, choices: bool = False) -> JSONResponse:
    n = exc.limit or (10 if choices else 40)
    if exc.personal:
        if choices:
            return error(429, f"You have chosen {n} {'future' if n == 1 else 'futures'} today.")
        return error(429, f"You have sent the ghosts out {n} {'time' if n == 1 else 'times'} today.")
    if choices:
        return error(
            429,
            f"Today's {n} {'choice is' if n == 1 else 'choices are'} made. "
            "The ghosts still dream, but nothing will be carried out before midnight UTC.",
        )
    return error(
        429, f"Today's {n} {'errand is' if n == 1 else 'errands are'} done. The ghosts start again at midnight UTC."
    )


def page_source(public_url: str, template: Path = STATIC / "index.html") -> str:
    html = template.read_text(encoding="utf-8")
    if not public_url:
        return html
    base = escape(public_url.rstrip("/"))
    tags = [f'<meta property="og:url" content="{base}/">']
    card = "summary"
    if (STATIC / "card.png").is_file():
        tags.append(f'<meta property="og:image" content="{base}/static/card.png">')
        card = "summary_large_image"
    tags.append(f'<meta name="twitter:card" content="{card}">')
    return html.replace("</head>", "\n".join(tags) + "\n</head>")


def closed_page(public_url: str, views: Views) -> str:
    html = page_source(public_url, STATIC.parent / "closed.html")
    links = []
    for key, label in (("film", "Watch the film"), ("code", "Read the code")):
        href = views.links.get(key, "")
        if href.lower().startswith(("https://", "http://")):
            links.append(f'<a href="{escape(href)}">{label}</a>')
    nav = '<nav aria-label="Project">' + "".join(links) + "</nav>" if links else ""
    return html.replace("<!--links-->", nav)


def _valid_text(value: object, limit: int) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= limit
        and not any(0xD800 <= ord(c) <= 0xDFFF for c in value)
    )


def error(status: int, sentence: str) -> JSONResponse:
    return JSONResponse({"detail": sentence}, status_code=status)


def busy(sentence: str = BUSY) -> JSONResponse:
    return JSONResponse({"detail": sentence}, status_code=409, headers={"Retry-After": "5"})


class ResponsePolicy:
    def __init__(self, app: ASGIApp, invitation: Invitation | None) -> None:
        self.app = app
        self.invitation = invitation

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False
        path = scope["path"]
        gate = self.invitation
        if gate and path in gate.open_paths:
            gate = None

        async def headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message["headers"].extend((k.encode(), v.encode()) for k, v in HEADERS.items())
                if self.invitation is not None:
                    message["headers"].append((b"x-robots-tag", b"noindex"))
                if gate or path.startswith("/api/"):
                    message["headers"].append((b"cache-control", b"no-store"))
                elif path.startswith(("/static/house/", "/static/sound/")) and message["status"] in (
                    200,
                    206,
                    304,
                ):
                    message["headers"].append((b"cache-control", b"public, max-age=3600"))
            await send(message)

        try:
            request = Request(scope, receive)
            if gate and (response := gate.check(request)) is not None:
                await response(scope, receive, headers)
                return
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


def _frame(number: int, kind: str, data: View) -> str:
    payload = json.dumps(data, separators=(",", ":"))
    return f"id: {number}\nevent: {kind}\ndata: {payload}\n\n"


async def frames(
    signal: asyncio.Event, read: Callable[[], Awaitable[View]], *, end_at_rest: bool = False
) -> AsyncIterator[str]:
    # The in-process recorder makes its own choice synchronously at the ready frame.
    # HTTP readers instead get a finite stream for each period of activity.
    previous: View | None = None
    sequence = count(1)

    clock = asyncio.get_running_loop()
    heartbeat = clock.time() + HEARTBEAT
    while True:
        signal.clear()
        current = await read()
        parts = []
        if previous is None:
            parts.append(_frame(next(sequence), "snapshot", current))
        else:
            for ghost, state in current["ghosts"].items():
                if state != previous["ghosts"][ghost]:
                    parts.append(_frame(next(sequence), "ghost", state))
            rest = {k: v for k, v in current.items() if k != "ghosts"}
            if any(previous.get(k) != v for k, v in rest.items()):
                parts.append(_frame(next(sequence), "run", rest))
        previous = current
        if end_at_rest and not current["running"]:
            yield "".join(parts)
            return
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


def create_app(
    events: Events,
    views: Views,
    lifespan: Lifespan[FastAPI] | None = None,
    *,
    public_url: str = "",
    invitation: str = "",
    visitors: Visitors | None = None,
    replay: Playback | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> FastAPI:
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    gate = None
    if invitation:
        gate = Invitation(invitation, STATIC, closed_page(public_url, views), secure=public_url.startswith("https://"))
    app.add_middleware(ResponsePolicy, invitation=gate)
    inbox = PageReadings[str, View](1, monotonic)
    chapters = PageReadings[tuple[str, int], dict[str, str]](8, monotonic)

    html = page_source(public_url)
    html = html.replace("<!--invited-->", "an invitation and " if gate else "")
    if replay:
        recording = html.replace("<body>", '<body class="replaying"><strong id="replay-label">REPLAY</strong>')
        recording = recording.replace("<!--recording-->", f'<p id="recorded">{escape(replay.label)}</p>')
        recording = recording.replace("<!--repeat-->", '<a class="action" href="/replay">Play it again</a>')
        recording = recording.replace('id="new-errand">Give another errand', 'id="new-errand">Give your own errand')
        html = html.replace("<!--watch-->", '<a href="/replay" id="watch">Watch a recording</a>')

        @app.api_route("/replay", methods=["GET", "HEAD"])
        async def watch() -> Response:
            return HTMLResponse(recording)

        @app.api_route("/api/replay", methods=["GET", "HEAD"])
        async def playback() -> Response:
            return Response(replay.content, media_type="application/json")

    async def reserve[T](request: Request, operation: Callable[[bytes | None], Awaitable[T]]) -> T:
        if visitors is None:
            return await operation(None)
        try:
            return await operation(visitors(request))
        except DayChanged:
            # Only the rolled-back reservation can raise this. No work has started.
            return await operation(visitors(request))

    def driver() -> Driver:
        return cast(Driver, app.state.driver)

    async def known(run_id: str) -> Run:
        run = await driver().runs.get_run(run_id)
        if run is None:
            raise HTTPException(404)
        return run

    async def choices() -> View:
        runs = driver().runs
        if isinstance(runs, ChoiceAllowance):
            return {"choices_left": await runs.choices_left(), "choices_per_day": runs.daily_choices}
        return {}

    async def view(run_id: str) -> View:
        data = views.run(await known(run_id), events.progress.get(run_id, {}), driver().start_run.load.now.tzinfo)
        if not data["running"]:
            data.update(await choices())
        return data

    @app.exception_handler(HTTPException)
    async def missing(request: Request, exc: HTTPException) -> Response:
        return error(
            exc.status_code, MISSING if exc.status_code == 404 else "Please use the page to send this request."
        )

    @app.get("/health")
    async def health() -> Response:
        return JSONResponse({"status": "ok"})

    @app.api_route("/static/index.html", methods=["GET", "HEAD"])
    @app.api_route("/", methods=["GET", "HEAD"])
    async def home() -> Response:
        return HTMLResponse(html)

    @app.api_route("/r/{run_id}", methods=["GET", "HEAD"])
    async def page(run_id: str) -> Response:
        run = await driver().runs.get_run(run_id)
        return HTMLResponse(html, status_code=404 if run is None else 200)

    async def read_inbox() -> View:
        return views.world(await driver().start_run.load.inbox(), driver().owner_name)

    @app.get("/api/world")
    async def world() -> Response:
        data = await inbox.get("world", read_inbox, wait_without_copy=10, fallback_after=2)
        return JSONResponse({**data, "starts_left": await driver().runs.starts_left(), **await choices()})

    @app.post("/api/runs")
    async def start(request: Request) -> Response:
        body = request.state.payload
        if not isinstance(body, dict) or set(body) - {"errand", "letter"} or not _valid_text(body.get("errand"), 300):
            return error(422, "Enter an errand of 1 to 300 characters and press Show me three futures.")
        if "letter" in body and not _valid_text(body["letter"], 1000):
            return error(422, "Write a letter of 1 to 1000 characters or leave it out and try again.")
        try:
            run_id = await reserve(request, partial(driver().start, body["errand"], body.get("letter")))
        except Busy:
            return busy()
        except DailyLimit as exc:
            return exhausted(exc)
        except Exception:
            # A failed load has already logged a diagnostic reference.
            return error(503, RETRY)
        return JSONResponse({"run_id": run_id, "starts_left": await driver().runs.starts_left()}, status_code=201)

    @app.get("/api/runs/{run_id}")
    async def state(run_id: str) -> Response:
        return JSONResponse(await view(run_id))

    @app.get("/api/runs/{run_id}/book")
    async def chapter(run_id: str) -> Response:
        run = await known(run_id)
        book = driver().book
        if not book or not (entry := book.chapter_for(run)) or entry.status != "written":
            return error(404, "This chapter is not available.")
        try:
            key = (run.id, entry.revision)
            return JSONResponse(await chapters.get(key, partial(book.read, run)))
        except Exception:
            return error(503, "Box could not open this chapter. Try again shortly.")

    @app.get("/api/runs/{run_id}/events")
    async def stream(run_id: str) -> Response:
        initial = await view(run_id)
        if not initial["running"]:
            return Response(
                _frame(1, "snapshot", initial), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
            )
        signal = events.subscribe(run_id)
        if signal is None:
            return error(429, "All live streams are in use. Check the run again shortly.")
        return Reader(
            frames(signal, partial(view, run_id), end_at_rest=True), partial(events.unsubscribe, run_id, signal)
        )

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
            commit = await reserve(request, partial(driver().choose, run_id, ghost, preflight_wait=2))
        except FutureClosed as refusal:
            return error(409, str(refusal) or "This future is unavailable, so choose a finished open window.")
        except WorldChanged as refusal:
            return error(409, str(refusal))
        except Busy:
            return busy("Another choice is being carried out. Yours is next.")
        except DailyLimit as exc:
            return exhausted(exc, choices=True)
        if commit.ghost != ghost:
            return error(409, "Another future was chosen, so look at the open window.")
        return JSONResponse({"run_id": run_id, "ghost": ghost}, status_code=202)

    @app.post("/api/runs/{run_id}/believe")
    async def believe(run_id: str, request: Request) -> Response:
        await known(run_id)
        if request.state.payload != {}:
            return error(422, "Use the letter already in this run and press Send a ghost who believes it.")
        try:
            await reserve(request, partial(driver().believe, run_id))
        except Busy:
            return busy()
        except DailyLimit as exc:
            return exhausted(exc)
        except FutureClosed:
            return error(409, "This run cannot send another ghost, so look at the existing windows.")
        return JSONResponse({"run_id": run_id, "starts_left": await driver().runs.starts_left()}, status_code=202)

    @app.post("/api/runs/{run_id}/look-again")
    async def look_again(run_id: str, request: Request) -> Response:
        run = await known(run_id)
        action = "Finish my choice" if run.commit and run.commit.needs_writes() else "Look again"
        if request.state.payload != {}:
            return error(422, f"Press {action} to continue.")
        if not run.commit or run.commit.phase != "unreadable":
            return error(409, "There is no unfinished comparison to retry, so check the chosen window.")
        try:
            await driver().look_again(run_id)
        except Busy:
            return error(409, f"Another choice is being carried out, so press {action} shortly.")
        return JSONResponse({"run_id": run_id}, status_code=202)

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
