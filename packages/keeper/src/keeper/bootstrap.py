import asyncio
import json
import logging
import os
import secrets
import subprocess
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiosqlite
import httpx
import uvicorn
from fastapi import FastAPI
from pydantic import TypeAdapter
from ytc_contract.messages import Ghost

from keeper.adapters import agentmail, box, ollama
from keeper.adapters.demo import Demo
from keeper.adapters.gateway import Gateway
from keeper.adapters.ghosts import GhostFleet
from keeper.adapters.ics import CalendarCodec
from keeper.adapters.inboxes import PrivateInboxes
from keeper.adapters.seed import Seed, save_private, story_times
from keeper.adapters.settings import (
    STATE,
    Settings,
    configuration,
    connected_settings,
    connector_url,
    connectors,
    ensure_invitation,
)
from keeper.adapters.sqlite import RunRepository
from keeper.adapters.web.app import create_app
from keeper.adapters.web.events import Events
from keeper.adapters.web.recording import load_recording
from keeper.adapters.web.views import Views
from keeper.adapters.web.visitors import Visitors
from keeper.application import ports
from keeper.application.answer_ghost import AnswerGhost
from keeper.application.commit_future import CommitFuture
from keeper.application.driver import Driver
from keeper.application.live_futures import LiveFutures
from keeper.application.load_world import LoadWorld
from keeper.application.start_run import StartRun
from keeper.application.verify_prophecy import VerifyProphecy
from keeper.application.write_book import WriteBook
from keeper.domain.choices import Choice
from keeper.domain.text import household_names

BOX_RENEWAL = 90


class Clock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class SilentSink:
    async def publish(self, run_id: str, event: ports.Event) -> None:
        pass


def service_stamp(pid: int, settings: Settings, story: bytes) -> bytes:
    # Include resolved environment overrides. Only the PID and digest go on disk.
    digest = sha256(settings.model_dump_json().encode() + b"\0" + story).hexdigest()
    return f"{pid} {digest}".encode()


@asynccontextmanager
async def keeper(
    settings: Settings,
    *,
    events: ports.EventSink | None = None,
    model: ports.LanguageModel | None = None,
    fleet: ports.GhostFleet | None = None,
    recover: bool = True,
    service: bool = False,
) -> AsyncGenerator[Driver]:
    async with AsyncExitStack() as stack:

        def gateway(url: str, *, renewal: float = 0) -> Gateway:
            service = Gateway(url, renewal=renewal)
            stack.push_async_callback(service.aclose)
            return service

        clock = Clock()
        repository = await stack.enter_async_context(
            RunRepository(
                settings.database,
                clock,
                settings.starts_per_day,
                settings.choices_per_day,
                settings.starts_per_visitor,
                settings.choices_per_visitor,
            )
        )
        await repository.bind_world(settings.world)
        mail: ports.MailboxReader
        post: ports.MailboxWriter
        files: ports.FileReader
        files_of: Callable[[str], ports.FileReader]
        writer_of: Callable[[str], ports.FileWriter]
        inboxes = _private_inboxes(settings)
        if settings.world == "demo":
            demo = Demo(settings.demo_root, settings.addresses)
            if settings.database != ":memory:":
                db = await stack.enter_async_context(aiosqlite.connect(settings.database, isolation_level=None))
                await demo.restore(db)
            mail, post, files = demo.mail, demo.post, demo.files
            files_of, writer_of = demo.files_of, demo.writer_of

            def demo_page(folder: str) -> ports.FileReader:
                return demo.files_of(f"{settings.book_folder}/{folder}")

            def store_page(folder: str) -> ports.FileWriter:
                return demo.writer_of(f"{settings.book_folder}/{folder}")

            zone = settings.zone or str(demo.now.tzinfo)
            archive = WriteBook(store_page, demo_page, settings.addresses, ZoneInfo(zone))
            now = (settings.now or demo.now).astimezone(ZoneInfo(zone))
            owner = settings.owner_name or demo.owner
            history = demo.choices
            model_url = settings.ollama_url or "http://127.0.0.1:11434"
        else:
            if settings.zone is None or settings.now is None or settings.owner_name is None:
                raise ValueError("Connected worlds need YTC_ZONE, YTC_NOW and YTC_OWNER_NAME.")
            zone = settings.zone
            now = settings.now.astimezone(ZoneInfo(zone))
            owner = settings.owner_name
            book = _address_book(settings)
            story = None
            if settings.story_file:
                data = settings.story_file.read_bytes()
                story = story_times(data)
                if service:
                    save_private(settings.story_file.with_suffix(".loaded"), service_stamp(os.getpid(), settings, data))
            email = gateway(connector_url(settings, "agentmail", settings.agentmail_connector))
            storage = gateway(connector_url(settings, "box", settings.box_connector), renewal=BOX_RENEWAL)
            mail = agentmail.MailboxReader(email, settings.owner_inbox, story, book)
            post = agentmail.MailboxWriter(email, settings.owner_inbox, book)
            files = box.FileReader(storage, settings.world_folder, exclude=settings.excluded_folder)

            # Share the Box credential wait. The driver owns the book's three attempts.
            library = storage.without_transient_retries()

            def read_chapter(folder: str) -> ports.FileReader:
                return box.FileReader(library, f"{settings.book_folder}/{folder}", limit=16 * 1024**2)

            def write_chapter(folder: str) -> ports.FileWriter:
                return box.FileWriter(library, f"{settings.book_folder}/{folder}")

            archive = WriteBook(
                write_chapter, read_chapter, settings.addresses, ZoneInfo(zone), name_inboxes=inboxes.substitute
            )

            def destination(run_id: str) -> str:
                if settings.runs_folder == "in_place":
                    return settings.world_folder
                return f"{settings.runs_folder}/{run_id}"

            def read_run(run_id: str) -> ports.FileReader:
                return box.FileReader(storage, destination(run_id), exclude=settings.excluded_folder)

            def write_run(run_id: str) -> ports.FileWriter:
                return box.FileWriter(storage, destination(run_id), exclude=settings.excluded_folder)

            files_of, writer_of = read_run, write_run
            history = (
                TypeAdapter(tuple[Choice, ...]).validate_json(
                    (settings.demo_root / "choices.json").read_bytes(), extra="forbid"
                )
                if settings.story_file
                else ()
            )
            model_url = settings.ollama_url or connector_url(settings, "ollama", settings.ollama_connector)

        async def stop(ghost: Ghost) -> None:
            if settings.stop == "sprite":
                names = {
                    "past": settings.past_sprite,
                    "present": settings.present_sprite,
                    "future": settings.future_sprite,
                }
                proc = await asyncio.create_subprocess_exec("sprite-env", "sprite", "stop", names[ghost], "--cold")
                try:
                    if await proc.wait():
                        raise RuntimeError(f"Could not cold-stop the {ghost} sprite.")
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()

        client = await stack.enter_async_context(httpx.AsyncClient(trust_env=False))
        fleet = fleet or GhostFleet(client, settings.urls, stop)
        calendar = CalendarCodec(zone)
        load = LoadWorld(mail, files, calendar, settings.owner_address, now)
        sink = events or SilentSink()
        allowed = frozenset(settings.addresses.values())
        start = StartRun(repository, load, lambda: secrets.token_hex(16))
        live = LiveFutures(
            fleet,
            model or ollama.LanguageModel(gateway(model_url), settings.model_name, {}),
            AnswerGhost(mail, files, calendar, private=inboxes.contains),
            repository,
            sink,
            allowed,
            asyncio.sleep,
            name_inboxes=inboxes.substitute,
        )
        verify = VerifyProphecy(mail, files_of, calendar, repository, repository, sink, clock, asyncio.sleep)
        commit = CommitFuture(
            repository,
            repository,
            load,
            mail,
            post,
            files_of,
            writer_of,
            calendar,
            verify,
            sink,
            clock,
            asyncio.sleep,
            allowed,
        )
        yield await stack.enter_async_context(
            Driver(
                start,
                live,
                commit,
                repository,
                repository,
                owner,
                history,
                learn=settings.learn_from_choices,
                recover=recover,
                book=archive,
            )
        )


def _address_book(settings: Settings) -> dict[str, str]:
    return {
        settings.owner_inbox: settings.owner_address,
        settings.family_inbox: settings.family_address,
        settings.work_inbox: settings.work_address,
    }


def _private_inboxes(settings: Settings) -> PrivateInboxes:
    if settings.world == "demo":
        return PrivateInboxes({})
    name = household_names(settings.addresses)
    return PrivateInboxes({real: name(alias) for real, alias in _address_book(settings).items()})


def public_views(settings: Settings, rehearsal: str = "") -> Views:
    return Views(
        settings.addresses,
        settings.code_url,
        settings.limits_url,
        rehearsal,
        film_url=settings.film_url,
        name_inboxes=_private_inboxes(settings).substitute,
    )


@asynccontextmanager
async def connected_seed(settings: Settings) -> AsyncGenerator[Seed]:
    if not settings.story_file or not settings.zone or settings.world != "connected":
        raise ValueError("Seeding requires a connected demo world.")
    async with AsyncExitStack() as stack:
        mail = Gateway(connector_url(settings, "agentmail", settings.agentmail_connector))
        stack.push_async_callback(mail.aclose)
        storage = Gateway(connector_url(settings, "box", settings.box_connector), renewal=BOX_RENEWAL)
        stack.push_async_callback(storage.aclose)
        book = _address_book(settings)

        def owner(story: Mapping[str, datetime]) -> ports.MailboxReader:
            return agentmail.MailboxReader(mail, settings.owner_inbox, story, book)

        yield Seed(
            Demo(settings.demo_root, settings.addresses),
            CalendarCodec(settings.zone),
            settings.owner_address,
            settings.story_file,
            owner,
            {
                alias: (
                    agentmail.MailboxReader(mail, real, address_book=book),
                    agentmail.MailboxWriter(mail, real, book),
                )
                for real, alias in book.items()
            },
            box.FileReader(storage, settings.world_folder, exclude=settings.excluded_folder),
            box.FileWriter(storage, settings.world_folder, exclude=settings.excluded_folder),
        )


async def configure() -> bool:
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    created = ensure_invitation(STATE / "invitation")
    catalog = json.loads(
        await asyncio.to_thread(
            subprocess.check_output, ["sprite-env", "connectors", "list"], timeout=20, stderr=subprocess.DEVNULL
        )
    )
    identifier = connectors(catalog)["agentmail_connector"]
    gateway = Gateway(f"http://sprite.internal/v1/gateway/agentmail/{quote(identifier, safe='')}")
    try:
        page = await gateway.read_json("list inboxes", "/v0/inboxes", json.loads, params={"limit": "4"})
        if page.get("next_page_token"):
            raise ValueError("Expected exactly three inboxes.")
        data = configuration(catalog, page["inboxes"], Path("demo"), STATE)
        return save_private(STATE / "settings.json", data) or created
    finally:
        await gateway.aclose()


def service_app(
    settings: Settings,
    *,
    fleet: ports.GhostFleet | None = None,
    model: ports.LanguageModel | None = None,
    replay_path: Path | None = None,
) -> FastAPI:
    events = Events()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        async with keeper(settings, events=events, fleet=fleet, model=model, service=True) as driver:
            app.state.driver = driver
            yield

    rehearsal = ""
    if settings.world == "demo":
        rehearsal = "Scripted local rehearsal." if fleet is not None else "Local rehearsal."
        rehearsal += " Letters and files live in the demo household."
    return create_app(
        events,
        public_views(settings, rehearsal),
        lifespan,
        public_url=settings.public_url,
        invitation="" if settings.open_to_all else settings.invitation,
        replay=load_recording(replay_path or settings.demo_root / "replay.json", settings),
        visitors=Visitors(settings.client_address_header, Clock()),
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    settings_path = STATE / "settings.json"
    settings = connected_settings(settings_path) if settings_path.is_file() else Settings()
    uvicorn.run(service_app(settings), host="0.0.0.0", port=8080, workers=1, server_header=False, access_log=False)  # noqa: S104
