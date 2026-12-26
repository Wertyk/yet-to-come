import asyncio

import httpx
import pytest
from keeper.adapters.box import FileReader, FileWriter
from keeper.application.errors import ComparisonUnavailable, DeliveryRejected, DeliveryUnknown

from tests.adapters.box_service import BoxService
from tests.adapters.support import Connect, body, response, route
from tests.application.fakes import digest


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
    assert [r for r in service.requests if r[0] == "POST"] == [("POST", f"/upload/files/{first.id}/content")]
    assert await reader.read("menu/soup") == b"second"
    assert await reader.folders() == ("Menu",)
    (listed,) = await reader.files()
    assert listed == second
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
        # Neither uploaded body was recorded. Replace only its size and checksum for this version.
        receipt = body("box/file_new_version")
        receipt["entries"][0].update(size=1, sha1=digest(b"x"))
        return httpx.Response(201, json=receipt)

    writer = FileWriter(connect(conflict), "platform-probe")
    file = await writer.put("calendar.ics", b"x")
    assert file.id == "2681294727606"
    assert calls == ["/2.0/folders", "/upload/files/content", "/upload/files/2681294727606/content"]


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
    first = await writer.put("note", b"old")
    reader = FileReader(gateway, "World")
    assert await reader.files() == (first,)
    del service.nodes[first.id]
    new_id = service.add(root, "file", "NOTE", b"changed")
    service.requests.clear()
    if operation == "read":
        assert await reader.read("note") == b"changed"
    else:
        assert (await writer.put("Note", b"new")).id == new_id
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
