import asyncio
from collections import Counter
from dataclasses import replace
from functools import partial
from pathlib import Path

import httpx
import pytest
from keeper import bootstrap
from keeper.adapters import demo
from keeper.adapters.box import FileReader, FileWriter
from keeper.adapters.gateway import Gateway
from keeper.adapters.settings import Settings
from keeper.application import ports
from keeper.application.errors import ComparisonUnavailable, DeliveryRejected, DeliveryUnknown
from keeper.application.ports import Chapter

from tests.adapters.box_service import BoxService
from tests.adapters.support import Connect, body, response, route
from tests.application.fakes import NOW, Desk, ManualClock, digest
from tests.timing import HANG_TIMEOUT


async def test_box_renews_a_listing_upload_and_download_without_duplicating_the_file(
    connect: Connect, clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    drive = BoxService()
    attempts: Counter[str] = Counter()

    def intermittent(request: httpx.Request) -> httpx.Response:
        if request.url.host == "gateway.example":
            path = route(request)
            attempts[path] += 1
            if attempts[path] <= 3:
                return httpx.Response(401, json={"message": "Do not record this"})
        return drive(request)

    gateway = connect(intermittent, renewal=90)
    file = await FileWriter(gateway, "").put("Plan", b"Soup")
    reader = FileReader(gateway, "")
    assert await reader.files() == (file,)
    assert await reader.read("Plan") == b"Soup"
    assert drive.requests.count(("POST", "/upload/files/content")) == 1
    assert clock.sleeps == [2, 4, 8] * 3
    assert caplog.text.count("HTTP status=401") == 3
    assert "Do not record this" not in caplog.text


@pytest.mark.parametrize("backend", ["box", "demo", "memory"])
async def test_conditional_uploads_require_the_expected_contents(connect: Connect, backend: str) -> None:
    reader: ports.FileReader
    writer: ports.FileWriter
    if backend == "box":
        gateway = connect(BoxService())
        reader, writer = FileReader(gateway, ""), FileWriter(gateway, "")
    elif backend == "demo":
        reader = demo.FileReader()
        writer = demo.FileWriter(reader)
    else:
        desk = Desk()
        reader, writer = desk.files_of("run"), desk.writer_of("run")

    original = await writer.put_if_unchanged("Note", b"first", None)
    updated = await writer.put_if_unchanged("note", b"second", original.sha1)
    assert await writer.put_if_unchanged("NOTE", b"second", original.sha1) == updated
    for previous in (None, original.sha1):
        with pytest.raises(DeliveryUnknown, match="The file changed before the upload"):
            await writer.put_if_unchanged("note", b"late", previous)
    assert await reader.read("Note") == b"second"


async def test_second_upload_becomes_a_new_version(connect: Connect) -> None:
    service = BoxService()
    gateway = connect(service)
    reader = FileReader(gateway, "Yet to Come/Runs/r")
    writer = FileWriter(gateway, "Yet to Come/Runs/r")
    assert await reader.folders() == ()
    assert await reader.files() == ()
    assert all(method == "GET" for method, _ in service.requests)
    await writer.create_folder("Menu")
    first = await writer.put("Menu/Soup", b"first")
    service.requests.clear()
    second = await writer.put("MENU/soup", b"second")
    assert first.id == second.id
    assert (first.etag, second.etag) == ("0", "1")
    assert [r for r in service.requests if r[0] == "POST"] == [("POST", f"/upload/files/{first.id}/content")]
    assert await reader.read("menu/soup") == b"second"
    assert await reader.folders() == ("Menu",)
    (listed,) = await reader.files()
    assert listed == second
    assert listed.etag == second.etag
    assert (listed.path, listed.sha1, listed.size) == ("Menu/Soup", digest(b"second"), 6)


async def test_recorded_conflict_shapes_and_parent_ids(connect: Connect) -> None:
    calls = []

    def conflict(request: httpx.Request) -> httpx.Response:
        path = route(request)
        if request.method == "GET":
            return BoxService()(request)
        calls.append(path)
        if path == "/2.0/folders":
            return response("box/folder_conflict")
        if path == "/upload/files/content":
            return response("box/file_conflict")
        assert path == "/upload/files/2681294727606/content"
        assert request.headers.get("If-Match") == "0"
        # Neither uploaded body was recorded. Replace only its size and checksum for this version.
        receipt = body("box/file_new_version")
        receipt["entries"][0].update(size=1, sha1=digest(b"x"))
        return httpx.Response(201, json=receipt)

    writer = FileWriter(connect(conflict), "platform-probe")
    file = await writer.put("calendar.ics", b"x")
    assert file.id == "2681294727606"
    assert calls == ["/2.0/folders", "/upload/files/content", "/upload/files/2681294727606/content"]


async def test_an_outdated_version_is_unclear_and_never_blindly_retried(connect: Connect) -> None:
    drive = BoxService()
    identifier = drive.add("0", "file", "notes", b"old")
    attempts = []

    def race(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            attempts.append(request.headers.get("If-Match"))
            drive.version(identifier, b"elsewhere")
        return drive(request)

    with pytest.raises(DeliveryUnknown, match="412"):
        await FileWriter(connect(race), "").put("notes", b"new")
    assert attempts == ["0"]
    assert drive.contents[identifier] == b"elsewhere"


async def test_a_version_never_leaves_without_an_etag(connect: Connect) -> None:
    drive = BoxService()
    identifier = drive.add("0", "file", "notes", b"old")

    def missing(request: httpx.Request) -> httpx.Response:
        response = drive(request)
        if request.method == "GET":
            data = response.json()
            data["entries"][0].pop("etag", None)
            return httpx.Response(200, json=data)
        return response

    with pytest.raises((ComparisonUnavailable, DeliveryUnknown)):
        await FileWriter(connect(missing), "").put("notes", b"new")
    assert drive.contents[identifier] == b"old"
    assert all(method == "GET" for method, _ in drive.requests)


async def test_a_matching_creation_conflict_is_the_receipt_even_without_size(connect: Connect) -> None:
    drive = BoxService()
    identifier = drive.add("0", "file", "Notes", b"ours")
    drive.version(identifier, b"ours")

    def stale(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return BoxService()(request)
        return drive(request)

    result = await FileWriter(connect(stale), "").put("notes", b"ours")
    assert drive.requests == [("POST", "/upload/files/content")]
    assert (result.id, result.etag, result.path, result.size) == (identifier, "1", "Notes", 4)


async def test_a_file_and_folder_cannot_take_each_others_names(connect: Connect) -> None:
    service = BoxService()
    writer = FileWriter(connect(service), "")
    await writer.put("name", b"x")
    with pytest.raises(DeliveryRejected, match="409"):
        await writer.create_folder("NAME")
    await writer.create_folder("directory")
    with pytest.raises(DeliveryRejected, match="409"):
        await writer.put("directory", b"x")


@pytest.mark.parametrize("wrong", ["size", "sha1"])
async def test_a_mismatched_receipt_is_unknown(connect: Connect, wrong: str) -> None:
    def mismatch(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return BoxService()(request)
        receipt = body("box/file_upload")
        receipt["entries"][0].update(size=1, sha1=digest(b"x"))
        receipt["entries"][0][wrong] = 2 if wrong == "size" else digest(b"y")
        return httpx.Response(201, json=receipt)

    with pytest.raises(DeliveryUnknown):
        await FileWriter(connect(mismatch), "").put("calendar.ics", b"x")


@pytest.mark.parametrize("operation", ["read", "put"])
async def test_missing_cached_file_id_refreshes_the_listing_once(connect: Connect, operation: str) -> None:
    service = BoxService()
    gateway = connect(service)
    root = service.add("0", "folder", "World")
    writer = FileWriter(gateway, "World")
    await writer.put("note", b"old")
    first = await writer.put("note", b"earlier version")
    assert first.etag == "1"
    reader = FileReader(gateway, "World")
    assert await reader.files() == (first,)
    del service.nodes[first.id]
    new_id = service.add(root, "file", "NOTE", b"changed")
    service.requests.clear()
    if operation == "read":
        assert await reader.read("note") == b"changed"
    else:
        replaced = await writer.put("Note", b"new")
        assert (replaced.id, replaced.etag) == (new_id, "1")
    assert service.requests.count(("GET", f"/2.0/folders/{root}/items")) == 1


async def test_each_listing_is_fresh_and_checked_downloads_have_a_limit(connect: Connect) -> None:
    service = BoxService()
    reader = FileReader(connect(service), "")
    assert await reader.files() == ()
    fid = service.add("0", "file", "note", b"x")
    assert [f.path for f in await reader.files()] == ["note"]
    service.contents[fid] = b"y"
    with pytest.raises(ComparisonUnavailable, match=r"SHA-1|sha1"):
        await reader.read("note")
    service.contents[fid] = bytes(256 * 1024 + 1)
    with pytest.raises(ComparisonUnavailable, match="256"):
        await reader.read("note")
    assert not await reader.folders()
    service.add("0", "folder", "new")
    assert await reader.folders() == ("new",)


async def test_box_pages_and_parallel_folder_limit(connect: Connect) -> None:
    service = BoxService()
    service.page_size = 2
    for i in range(10):
        folder = service.add("0", "folder", str(i))
        service.add(folder, "file", "note", b"ok")
    service.add("0", "web_link", "ignore")
    active = peak = 0

    async def delayed(request: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0)
        active -= 1
        return service(request)

    reader = FileReader(connect(delayed), "")
    files, folders = await asyncio.gather(reader.files(), reader.folders())
    assert len(files) == len(folders) == 10
    assert peak == 5


async def test_box_listing_permits_are_free_while_waiting_for_renewal(
    connect: Connect, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    drive = BoxService()
    waiting, release = asyncio.Event(), asyncio.Event()
    tick = clock.sleep
    available = False

    async def pause(seconds: float) -> None:
        waiting.set()
        await release.wait()
        await tick(seconds)

    def intermittent(request: httpx.Request) -> httpx.Response:
        return drive(request) if available else httpx.Response(401)

    monkeypatch.setattr(clock, "sleep", pause)
    reader = FileReader(connect(intermittent, renewal=90), "")
    async with asyncio.timeout(HANG_TIMEOUT):
        requests = [asyncio.create_task(reader.files(), eager_start=True) for _ in range(5)]
        await waiting.wait()
        available = True
        try:
            assert await reader.folders() == ()
        finally:
            release.set()
        await asyncio.gather(*requests)
    assert clock.sleeps == [2]


async def test_box_stops_at_two_thousand_entries(connect: Connect) -> None:
    service = BoxService()
    for i in range(2000):
        service.add("0", "file", str(i))
    reader = FileReader(connect(service), "")
    assert len(await reader.files()) == 2000
    service.add("0", "folder", "too many")
    with pytest.raises(ComparisonUnavailable, match="2000"):
        await reader.files()


async def test_folder_listing_cannot_substitute_a_new_hash_for_the_world_file_listing(connect: Connect) -> None:
    service = BoxService()
    fid = service.add("0", "file", "Private.txt", b"before")
    reader = FileReader(connect(service), "")
    (listed,) = await reader.files()
    service.nodes[fid].update(sha1=digest(b"after"), size=5)
    service.contents[fid] = b"after"
    await reader.folders()
    assert listed.sha1 == digest(b"before")
    with pytest.raises(ComparisonUnavailable, match="SHA-1"):
        await reader.read(listed.path)


async def test_repeated_folder_creation_confirms_the_leaf(connect: Connect) -> None:
    service = BoxService()
    writer = FileWriter(connect(service), "World")
    await writer.create_folder("Menu")
    leaf = next(i for i, v in service.nodes.items() if v["name"] == "Menu")
    del service.nodes[leaf]
    await writer.create_folder("Menu")
    assert any(v["name"] == "Menu" for v in service.nodes.values())


async def test_recorded_box_listing(connect: Connect) -> None:
    reader = FileReader(connect(lambda request: response("box/folder_items")), "")
    (file,) = await reader.files()
    recorded = body("box/folder_items")["entries"][0]
    assert (file.id, file.path, file.sha1, file.size) == (recorded["id"], "calendar.ics", recorded["sha1"], 25)


async def test_root_removed_during_listing_is_empty_after_one_refresh(connect: Connect) -> None:
    service = BoxService()
    root = service.add("0", "folder", "World")

    def list_items(request: httpx.Request) -> httpx.Response:
        if route(request) == f"/2.0/folders/{root}/items":
            del service.nodes[root]
            return httpx.Response(404, json={"message": "Folder not found"})
        return service(request)

    assert await FileReader(connect(list_items), "World").files() == ()
    assert service.requests.count(("GET", "/2.0/folders/0/items")) == 2


async def test_wrong_folder_receipt_stops_before_uploading(connect: Connect) -> None:
    calls = []

    def create(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return BoxService()(request)
        calls.append(route(request))
        return response("box/folder_create")  # Its name is platform-probe, not the requested root.

    with pytest.raises(DeliveryUnknown):
        await FileWriter(connect(create), "World").put("file", b"x")
    assert calls == ["/2.0/folders"]


async def test_version_receipt_must_be_for_the_replaced_file(connect: Connect) -> None:
    service = BoxService()

    def upload(request: httpx.Request) -> httpx.Response:
        result = service(request)
        if route(request).startswith("/upload/files/") and route(request) != "/upload/files/content":
            data = result.json()
            data["entries"][0]["id"] = "different"
            return httpx.Response(201, json=data)
        return result

    writer = FileWriter(connect(upload), "")
    await writer.put("note", b"one")
    with pytest.raises(DeliveryUnknown):
        await writer.put("note", b"two")


async def test_box_entry_budget_applies_below_the_configured_root(connect: Connect) -> None:
    service = BoxService()
    root = service.add("0", "folder", "World")
    for i in range(2000):
        service.add("0", "file", f"outside{i}")
    for i in range(2000):
        service.add(root, "file", str(i))
    assert len(await FileReader(connect(service), "World").files()) == 2000


async def test_writer_resolves_moved_files_and_parents_again(connect: Connect) -> None:
    service = BoxService()
    writer = FileWriter(connect(service), "World")
    original = await writer.put("Menu/note", b"one")
    moved = service.add("0", "folder", "Outside")
    service.nodes[original.id]["parent"] = moved
    current = await writer.put("Menu/note", b"two")
    assert current.id != original.id
    assert service.contents[original.id] == b"one"
    old_menu = service.nodes[current.id]["parent"]
    service.nodes[old_menu]["parent"] = moved
    await writer.create_folder("Menu/Sub")
    assert service.child(old_menu, "Sub") is None


async def test_upload_receipt_checks_the_parent(connect: Connect) -> None:
    service = BoxService()

    def exchange(request: httpx.Request) -> httpx.Response:
        response = service(request)
        if request.method == "POST":
            data = response.json()
            data["entries"][0]["parent"] = {"id": "elsewhere"}
            return httpx.Response(201, json=data)
        return response

    with pytest.raises(DeliveryUnknown):
        await FileWriter(connect(exchange), "").put("note", b"x")


def connected(tmp_path: Path, *, runs: str = "Runs", book: str = "Book of Futures", world: str = "World") -> Settings:
    story = tmp_path / "story.json"
    story.write_text("{}")
    return Settings(
        world="connected",
        open_to_all=True,
        world_folder=world,
        runs_folder=runs,
        book_folder=book,
        database=":memory:",
        owner_name="Noa",
        now=NOW,
        zone="UTC",
        story_file=story,
        agentmail_connector="mail",
        box_connector="box",
        ollama_connector="model",
        owner_inbox="owner@test.example",
        family_inbox="family@test.example",
        work_inbox="work@test.example",
    )


@pytest.mark.parametrize(
    ("world", "book"),
    [
        ("World", "rUNs/Book"),
        ("Book/House/World", "bOOK"),
        ("World", "world/Book"),
    ],
)
def test_connected_settings_refuse_overlapping_book_trees(tmp_path: Path, world: str, book: str) -> None:
    with pytest.raises(ValueError, match="book"):
        connected(tmp_path, world=world, book=book)


async def test_only_the_top_level_book_is_excluded_in_place(connect: Connect, tmp_path: Path) -> None:
    drive = BoxService()
    root = drive.add("0", "folder", "World")
    for parent in (root, drive.add(root, "folder", "Archive")):
        folder = drive.add(parent, "folder", "Book of Futures")
        drive.add(folder, "file", "past.md", b"History")
    settings = connected(tmp_path, runs="in_place", book="world/BOOK OF FUTURES")
    reader = FileReader(connect(drive), "World", exclude=settings.excluded_folder)
    assert await reader.folders() == ("Archive", "Archive/Book of Futures")
    (page,) = await reader.files()
    assert page.path == "Archive/Book of Futures/past.md"
    assert await reader.read(page.path) == b"History"
    assert connected(tmp_path).excluded_folder is None


async def test_driver_attempts_do_not_multiply_with_box_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.application.test_driver import driver

    calls = []

    def offline(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(503)

    monkeypatch.setattr(bootstrap, "Gateway", partial(Gateway, transport=httpx.MockTransport(offline)))
    desk = Desk()
    run = await desk.dream()
    await desk.commit(run.id, "past")
    async with bootstrap.keeper(connected(tmp_path)) as keeper:
        service = driver(desk)
        service.book = keeper.book
        async with service:
            await service.wait_book(run.id)
            chapter = (await service.state(run.id)).chapter
            assert chapter
            assert chapter.status == "failed"
    assert len(calls) == 3
    assert desk.clock.sleeps == [2, 5]


async def test_connected_world_and_book_can_each_wait_a_minute_for_box(
    connect: Connect, clock: ManualClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tests.application.test_driver import driver

    drive = BoxService()
    drive.add("0", "folder", "World")
    available = 62
    configured = {}

    def intermittent(request: httpx.Request) -> httpx.Response:
        if sum(clock.sleeps) < available:
            return httpx.Response(401)
        return drive(request)

    def gateway(url: str, *, renewal: float = 0, retry: bool = True) -> Gateway:
        configured[url] = renewal
        return connect(intermittent, renewal=renewal, retry=retry)

    monkeypatch.setattr(bootstrap, "Gateway", gateway)
    desk = Desk()
    run = await desk.dream()
    await desk.commit(run.id, "past")
    async with bootstrap.keeper(connected(tmp_path)) as keeper:
        assert all(seconds == (90 if "/box/" in url else 0) for url, seconds in configured.items())
        assert await keeper.start_run.load.files.files() == ()
        assert sum(clock.sleeps) == 74
        available += 74
        service = driver(desk)
        service.book = keeper.book
        async with service:
            await service.wait_book(run.id)
            saved = await service.state(run.id)
            assert saved.chapter
            assert saved.chapter.status == "written"
            assert not desk.clock.sleeps
            assert keeper.book
            assert len(await keeper.book.read(saved)) == 4
        assert sum(clock.sleeps) == 148


async def test_a_run_with_a_letter_is_never_written_to_the_book(
    connect: Connect, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    drive = BoxService()
    gateway = connect(drive)
    monkeypatch.setattr(bootstrap, "Gateway", lambda url, **kwargs: gateway)
    desk = Desk()
    run = await desk.dream(letter="Can you send my passport details?")
    await desk.commit(run.id, "past")
    saved = desk.repo.runs[run.id]
    assert saved.claimed().phase == "verified"
    assert saved.chapter is None

    # Even a stale chapter handed directly to the book must not reach Box.
    async with bootstrap.keeper(connected(tmp_path)) as driver:
        assert driver.book
        await driver.book(replace(saved, chapter=Chapter("2026-12-30", 1, "pending")))
        with pytest.raises(ValueError, match="No chapter"):
            await driver.book.read(replace(saved, chapter=Chapter("2026-12-30", 1, "written")))
    assert drive.requests == []


@pytest.mark.parametrize("runs", ["Runs", "in_place"])
async def test_book_does_not_change_the_world(
    connect: Connect, runs: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    drive = BoxService()
    gateway = connect(drive)
    monkeypatch.setattr(bootstrap, "Gateway", lambda url, **kwargs: gateway)
    book = "World/Book of Futures" if runs == "in_place" else "Book of Futures"
    settings = connected(tmp_path, runs=runs, book=book)
    drive.add("0", "folder", "World")
    desk = Desk()
    run = await desk.dream()
    await desk.commit(run.id, "past")
    async with bootstrap.keeper(settings) as driver:
        assert driver.book
        load = driver.start_run.load
        load.mail = desk.mail
        before = await load()
        await driver.book(replace(desk.repo.runs[run.id], chapter=Chapter("2026-12-30", 1, "pending")))
        assert len([n for n in drive.nodes.values() if n["type"] == "file"]) == 4
        after = await load()
        assert before.fingerprint() == after.fingerprint()
        assert before.files == after.files
        assert before.folders == after.folders
        assert not await driver.commit.files_of(run.id).files()
        if runs == "in_place":
            with pytest.raises(ValueError, match="book"):
                await driver.commit.writer_of(run.id).put("book OF futures/a", b"no")
