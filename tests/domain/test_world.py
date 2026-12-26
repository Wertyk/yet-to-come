import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest
from keeper.domain.world import Origin, World


def test_fingerprint_is_a_sha256_hex_digest(world: World) -> None:
    assert re.fullmatch(r"[0-9a-f]{64}", world.fingerprint())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", "replacement"),
        ("sender", "sender@elsewhere.example"),
        ("to", ("elsewhere@work.example",)),
        ("subject", "Revised"),
        ("text", "Another copy."),
        ("received_at", datetime(2026, 12, 27, 9, 0, 0, 1, tzinfo=UTC)),
    ],
)
def test_fingerprint_covers_real_message_fields(world: World, field: str, value: object) -> None:
    message, other = world.messages
    changed = replace(world, messages=(replace(message, **{field: value}), other))
    assert changed.fingerprint() != world.fingerprint()


@pytest.mark.parametrize(("field", "value"), [("filename", "draft.pdf"), ("sha1", "f" * 40), ("size", 101)])
def test_fingerprint_covers_attachment_fields(world: World, field: str, value: object) -> None:
    message, other = world.messages
    first, second = message.attachments
    message = replace(message, attachments=(replace(first, **{field: value}), second))
    assert replace(world, messages=(message, other)).fingerprint() != world.fingerprint()


@pytest.mark.parametrize(("field", "value"), [("path", "Inbox/renamed.pdf"), ("sha1", "f" * 40), ("size", 99)])
def test_fingerprint_covers_stored_file_fields(world: World, field: str, value: object) -> None:
    first, second = world.files
    assert replace(world, files=(replace(first, **{field: value}), second)).fingerprint() != world.fingerprint()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("uid", "breakfast"),
        ("title", "Later lunch"),
        ("start", datetime(2026, 12, 28, 9, 30, tzinfo=UTC)),
        ("end", datetime(2026, 12, 28, 10, 30, tzinfo=UTC)),
    ],
)
def test_fingerprint_covers_event_fields(world: World, field: str, value: object) -> None:
    first, second = world.events
    assert replace(world, events=(replace(first, **{field: value}), second)).fingerprint() != world.fingerprint()


def test_fingerprint_covers_folder_names(world: World) -> None:
    assert replace(world, folders=("Outbox", "Private")).fingerprint() != world.fingerprint()


def test_fingerprint_ignores_visitor_letters(world: World) -> None:
    letter = replace(world.messages[0], id="visitor", origin=Origin.DREAM)
    assert replace(world, messages=(*world.messages, letter)).fingerprint() == world.fingerprint()
    assert replace(world, messages=(letter, world.messages[1])).fingerprint() != world.fingerprint()


def test_fingerprint_ignores_clock_storage_ids_and_decoded_private_text(world: World) -> None:
    fingerprint = world.fingerprint()
    assert replace(world, now=world.now + timedelta(days=1)).fingerprint() == fingerprint
    assert replace(world, files=tuple(replace(f, id="new-" + f.id) for f in world.files)).fingerprint() == fingerprint
    assert replace(world, private=(replace(world.private[0], text="Decoded again."),)).fingerprint() == fingerprint


@pytest.mark.parametrize("field", ["owner", "contacts", "path", "sha1"])
def test_fingerprint_covers_owner_contacts_and_private_file_identity(world: World, field: str) -> None:
    if field == "owner":
        changed = replace(world, owner="other@home.example")
    elif field == "contacts":
        changed = replace(world, contacts=frozenset({"other@work.example"}))
    else:
        value = "Private/renamed.txt" if field == "path" else "d" * 40
        changed = replace(world, private=(replace(world.private[0], **{field: value}),))
    assert changed.fingerprint() != world.fingerprint()


def test_fingerprint_scope_is_the_listed_snapshot_fields(world: World) -> None:
    message, other = world.messages
    att, second = message.attachments
    renamed = replace(att, id="new-handle", content_type="application/octet-stream")
    edited = replace(message, thread_id="another-thread", attachments=(renamed, second))
    assert replace(world, messages=(edited, other)).fingerprint() == world.fingerprint()


def test_fingerprint_is_independent_of_all_tuple_orders(world: World) -> None:
    world = replace(world, private=(*world.private, replace(world.private[0], path="Private/note.txt")))
    messages = tuple(replace(m, to=m.to[::-1], attachments=m.attachments[::-1]) for m in reversed(world.messages))
    reordered = replace(
        world,
        messages=messages,
        files=world.files[::-1],
        folders=world.folders[::-1],
        events=world.events[::-1],
        private=world.private[::-1],
    )
    assert reordered.fingerprint() == world.fingerprint()


def test_fingerprint_compares_instants_and_casefolded_addresses(world: World) -> None:
    zone = timezone(timedelta(hours=5, minutes=30))
    messages = tuple(
        replace(
            m, received_at=m.received_at.astimezone(zone), sender=m.sender.upper(), to=tuple(a.upper() for a in m.to)
        )
        for m in world.messages
    )
    events = tuple(replace(e, start=e.start.astimezone(zone), end=e.end.astimezone(zone)) for e in world.events)
    assert (
        replace(
            world,
            owner=world.owner.upper(),
            contacts=frozenset(a.upper() for a in world.contacts),
            messages=messages,
            events=events,
        ).fingerprint()
        == world.fingerprint()
    )


def test_fingerprint_uses_box_path_identity(world: World) -> None:
    recased = replace(
        world,
        files=tuple(replace(f, path=f.path.upper()) for f in world.files),
        folders=tuple(p.upper() for p in world.folders),
        private=tuple(replace(p, path=p.path.upper()) for p in world.private),
    )
    assert recased.fingerprint() == world.fingerprint()


def test_fingerprint_keeps_field_boundaries(world: World) -> None:
    first = replace(world.messages[0], subject="ab", text="c")
    second = replace(first, subject="a", text="bc")
    assert replace(world, messages=(first,)).fingerprint() != replace(world, messages=(second,)).fingerprint()


def test_world_and_messages_require_aware_times(world: World) -> None:
    naive = world.now.replace(tzinfo=None)
    with pytest.raises(ValueError, match="aware"):
        replace(world, now=naive)
    with pytest.raises(ValueError, match="aware"):
        replace(world.messages[0], received_at=naive)


@pytest.mark.parametrize("field", ["start", "end"])
def test_events_require_aware_times(world: World, field: str) -> None:
    with pytest.raises(ValueError, match="aware"):
        replace(world.events[0], **{field: world.now.replace(tzinfo=None)})


def test_event_interval_compares_instants_and_allows_equal_endpoints(world: World) -> None:
    event = world.events[0]
    same = event.start.astimezone(timezone(timedelta(hours=2)))
    assert replace(event, end=same).end == event.start
    with pytest.raises(ValueError, match="end"):
        replace(event, end=same - timedelta(seconds=1))
