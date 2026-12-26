from copy import deepcopy
from dataclasses import replace

import pytest
from keeper.domain.effects import (
    CreateFolder,
    Journal,
    OutgoingFile,
    ReplyEmail,
    SendEmail,
    UpdateCalendar,
    UploadFile,
    reply_subject,
)
from keeper.domain.overlay import overlay
from keeper.domain.world import Origin, StoredFile, World


def test_journal_add_is_ordered_and_rejects_reused_ids() -> None:
    first = CreateFolder("step", "Invoices")
    second = UploadFile("next", "Invoices/march.pdf", b"pdf")
    empty = Journal()
    journal = empty.add(first)
    assert empty.effects == ()
    assert journal.add(second).effects == (first, second)
    with pytest.raises(ValueError, match="step"):
        journal.add(replace(second, id="step"))
    assert journal.effects == (first,)


def test_journal_constructor_rejects_duplicate_ids() -> None:
    first = CreateFolder("step", "Trips")
    other = CreateFolder("other", "Invoices")
    with pytest.raises(ValueError, match="step"):
        Journal((first, other, UploadFile("step", "Trips/plans.txt", b"noon")))


def test_outgoing_file_hash_depends_only_on_its_bytes() -> None:
    file = OutgoingFile("report.txt", "text/plain", b"abc")
    assert file.sha1 == "a9993e364706816aba3e25717850c26c9cd0d89d"
    assert replace(file, filename="copy.bin", content_type="application/octet-stream").sha1 == file.sha1
    assert replace(file, content=b"abcd").sha1 != file.sha1


def test_sent_message_has_the_envelope_and_each_attachment(world: World) -> None:
    file = OutgoingFile("copy.txt", "text/plain", "café".encode())
    email = SendEmail("send", ("mia@family.example",), "March", "See both copies.", (file, file))
    result = overlay(world, Journal().add(email))
    assert result.messages[:-1] == world.messages
    message = result.messages[-1]
    assert (message.id, message.thread_id, message.sender, message.received_at) == (
        "send",
        "send",
        world.owner,
        world.now,
    )
    assert (message.to, message.subject, message.text, message.origin) == (
        email.to,
        email.subject,
        email.text,
        Origin.REAL,
    )
    assert len({a.id for a in message.attachments}) == 2
    assert tuple((a.filename, a.content_type, a.sha1, a.size) for a in message.attachments) == (
        (file.filename, file.content_type, file.sha1, 5),
        (file.filename, file.content_type, file.sha1, 5),
    )


def test_replies_can_follow_existing_messages_and_earlier_effects(world: World) -> None:
    to = ("sam@work.example",)
    file = OutgoingFile("reply.txt", "text/plain", b"abc")
    first = ReplyEmail("first", "letter", to, f"Re: {world.messages[0].subject}", "A reply.", (file,))
    second = replace(first, id="second", message_id="first")
    send = SendEmail("new", to, "Tomorrow", "Meet at lunch.")
    third = replace(first, id="third", message_id="new", subject="Re: Tomorrow")
    result = overlay(world, Journal((first, second, send, third)))
    replies = result.messages[len(world.messages) :]
    assert tuple(m.thread_id for m in replies) == ("conversation", "conversation", "new", "new")
    reply = replies[0]
    assert (reply.id, reply.sender, reply.received_at, reply.origin) == ("first", world.owner, world.now, Origin.REAL)
    assert (reply.to, reply.subject, reply.text) == (first.to, first.subject, first.text)
    assert (reply.attachments[0].sha1, reply.attachments[0].size) == (file.sha1, 3)


@pytest.mark.parametrize(
    ("parent", "expected"),
    [("Dinner?", "Re: Dinner?"), ("", "Re: "), ("Re: Dinner?", "Re: Dinner?"), ("rE:Dinner?", "rE:Dinner?")],
)
def test_reply_subject_preserves_an_existing_prefix(parent: str, expected: str) -> None:
    assert reply_subject(parent) == expected


def test_overlay_rejects_a_reply_with_a_different_subject(world: World) -> None:
    parent = world.messages[0]
    reply = ReplyEmail("reply", parent.id, (parent.sender,), "Re: Different plans", "Yes.")
    with pytest.raises(ValueError, match="subject"):
        overlay(world, Journal((reply,)))
    sent = SendEmail("earlier", (parent.sender,), "rE:Dinner?", "Tonight.")
    with pytest.raises(ValueError, match="subject"):
        overlay(world, Journal((sent, replace(reply, message_id=sent.id, subject="Re: Dinner?"))))
    result = overlay(world, Journal((sent, replace(reply, message_id=sent.id, subject=sent.subject))))
    assert result.messages[-1].subject == sent.subject


def test_upload_replaces_a_path_preserving_the_first_storage_id(world: World) -> None:
    existing = UploadFile("overwrite", world.files[0].path, b"abc")
    new = UploadFile("upload", "Invoices/march.pdf", b"")
    result = overlay(world, Journal((existing, new)))
    assert result.files == (
        StoredFile(world.files[0].id, existing.path, "a9993e364706816aba3e25717850c26c9cd0d89d", 3),
        world.files[1],
        StoredFile(new.id, new.path, "da39a3ee5e6b4b0d3255bfef95601890afd80709", 0),
    )
    updated = overlay(world, Journal((new, replace(new, id="upload-again", content=b"abc"))))
    assert updated.files == (*world.files, StoredFile(new.id, new.path, "a9993e364706816aba3e25717850c26c9cd0d89d", 3))


def test_folder_creation_is_idempotent_for_existing_and_new_paths(world: World) -> None:
    effects = (CreateFolder("one", "Inbox"), CreateFolder("two", "Invoices"), CreateFolder("three", "Invoices"))
    assert overlay(world, Journal(effects)).folders == (*world.folders, "Invoices")


def test_calendar_removes_before_adding_and_replaces_by_uid(world: World) -> None:
    lunch, dinner = world.events
    moved = replace(lunch, title="Outdoor lunch")
    new = replace(dinner, uid="concert", title="Concert")
    added_again = replace(dinner, title="Later dinner")
    change = UpdateCalendar("change", added=(moved, new, added_again), removed=(dinner.uid,))
    events = overlay(world, Journal((change,))).events
    assert len(events) == 3
    assert set(events) == {moved, new, added_again}
    remove = UpdateCalendar("cancel", removed=(new.uid, dinner.uid))
    assert overlay(world, Journal((change, remove))).events == (moved,)


def test_reply_and_removal_require_the_target_to_already_exist(world: World) -> None:
    reply = ReplyEmail("reply", "missing", (world.owner,), "Hello", "Hi.")
    with pytest.raises(ValueError, match="missing"):
        overlay(world, Journal((reply, SendEmail("missing", (world.owner,), "Hello", "Hi."))))
    event = replace(world.events[0], uid="missing")
    with pytest.raises(ValueError, match="missing"):
        overlay(world, Journal((UpdateCalendar("edit", added=(event,), removed=("missing",)),)))


def test_two_journals_are_isolated_and_the_original_world_survives_overlay(world: World) -> None:
    original = deepcopy(world)
    folder = CreateFolder("folder", "Invoices")
    send = SendEmail("send", (world.owner,), "Invoice", "Here it is.")
    reply = ReplyEmail("reply", send.id, (world.owner,), "Re: Invoice", "Thank you.")
    upload = UploadFile("upload", "Invoices/march.pdf", b"pdf")
    cancel = UpdateCalendar("cancel", removed=(world.events[0].uid,))
    first = overlay(world, Journal((folder, upload, send, reply, cancel)))
    other = CreateFolder("folder", "Receipts")
    second = overlay(world, Journal().add(other))
    assert first.folders == (*world.folders, folder.path)
    assert second == replace(original, folders=(*original.folders, other.path))
    assert overlay(world, Journal()) == original
    assert world == original


@pytest.mark.parametrize(
    "path", ["/Invoices/march.pdf", r"Invoices\march.pdf", "../Private/diary.txt", "C:/Invoices/report"]
)
def test_effects_and_world_values_require_relative_slash_paths(world: World, path: str) -> None:
    with pytest.raises(ValueError, match="path"):
        UploadFile("file", path, b"")
    with pytest.raises(ValueError, match="path"):
        CreateFolder("folder", path)
    with pytest.raises(ValueError, match="path"):
        replace(world.files[0], path=path)
    with pytest.raises(ValueError, match="path"):
        replace(world.private[0], path=path)
    with pytest.raises(ValueError, match="path"):
        replace(world, folders=(path,))


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".",
        "..",
        " lead",
        "trail\u00a0",
        "in\x00side",
        "in\x7fside",
        "in\x85side",
        "in\u200bside",
        "\U0001f600",
        r"a\b",
    ],
)
def test_box_rejects_invalid_parts_in_paths_and_outgoing_filenames(name: str) -> None:
    with pytest.raises(ValueError, match="path"):
        CreateFolder("folder", f"Trips/{name}/plans")
    with pytest.raises(ValueError, match="path"):
        UploadFile("file", f"Trips/{name}", b"")
    with pytest.raises(ValueError, match=r"path|name"):
        OutgoingFile(name, "text/plain", b"")


def test_outgoing_filename_is_a_single_printable_bmp_name() -> None:
    name = "Über den See 计划.txt"
    assert UploadFile("file", f"Trips/{name}", b"").path.endswith(name)
    assert OutgoingFile(name, "text/plain", b"").filename == name
    with pytest.raises(ValueError, match="name"):
        OutgoingFile(f"Trips/{name}", "text/plain", b"")


def test_overlay_uses_box_path_identity_for_an_overwrite(world: World) -> None:
    first = world.files[0]
    journal = Journal((CreateFolder("folder", "INBOX"), UploadFile("new", first.path.upper(), b"abc")))
    result = overlay(world, journal)
    assert result.folders == world.folders
    assert result.files == (replace(first, sha1="a9993e364706816aba3e25717850c26c9cd0d89d", size=3), world.files[1])


@pytest.mark.parametrize(
    "effect",
    [
        UploadFile("new", "iNBoX", b"contents"),
        CreateFolder("new", "INBOX/REPORT.PDF"),
        UploadFile("new", "Inbox/Report.pdf/sub/file.txt", b"contents"),
        CreateFolder("new", "Inbox/Report.pdf/sub/folder"),
    ],
)
def test_overlay_rejects_file_folder_collisions(world: World, effect: CreateFolder | UploadFile) -> None:
    with pytest.raises(ValueError, match=r"file|folder"):
        overlay(world, Journal((effect,)))


def test_overlay_checks_the_namespace_after_each_effect(world: World) -> None:
    folder = CreateFolder("folder", "Trips")
    file = UploadFile("file", "trips/Gifts.txt", b"gifts")
    with pytest.raises(ValueError, match="folder"):
        overlay(world, Journal((folder, UploadFile("overwrite", "TRIPS", b"file"))))
    with pytest.raises(ValueError, match="below file"):
        overlay(world, Journal((file, CreateFolder("nested", "TRIPS/gifts.TXT/More"))))
    with pytest.raises(ValueError, match="folder"):
        overlay(world, Journal((file, UploadFile("parent", "Trips", b"file"))))
    sibling = CreateFolder("sibling", "trips/Gifts.txt-old")
    assert overlay(world, Journal((file, sibling))).folders == (*world.folders, sibling.path)


def test_domain_addresses_are_bare(world: World) -> None:
    display = "Sam <sam@work.example>"
    with pytest.raises(ValueError, match="address"):
        SendEmail("send", (display,), "Hello", "Hi.")
    with pytest.raises(ValueError, match="address"):
        ReplyEmail("reply", "letter", (display,), "Hello", "Hi.")
    with pytest.raises(ValueError, match="address"):
        replace(world.messages[0], sender=display)
    with pytest.raises(ValueError, match="address"):
        replace(world.messages[0], to=(display,))
    with pytest.raises(ValueError, match="address"):
        replace(world, owner=display)
    with pytest.raises(ValueError, match="address"):
        replace(world, contacts=frozenset({display}))


@pytest.mark.parametrize("address", ["Family mia@family.example", "mia@family.example,sam@work.example", "a@b@c"])
def test_each_recipient_is_a_single_mailbox(address: str) -> None:
    with pytest.raises(ValueError, match="address"):
        SendEmail("send", (address,), "Hello", "Hi.")
