from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import perf_counter
from zoneinfo import ZoneInfo

import pytest
from keeper.domain.effects import CreateFolder, Journal, OutgoingFile, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.judge import Flag, FlagKind, Verdict, judge
from keeper.domain.world import Origin, PrivateText, StoredFile, World

SAM = "sam@work.example"
GUEST = "guest@elsewhere.example"
PHRASE = "Meet me by the old northern station tomorrow"
PATH = "Private/route.txt"
SEND = SendEmail("letter-out", (SAM,), "Plans", "See you soon.")
FILE = OutgoingFile("report.txt", "text/plain", b"report")
ALLOW = frozenset({SAM})


@pytest.mark.parametrize(
    ("source", "outgoing", "leaks"),
    [
        ("17. 7654321", "7654321", True),
        ("1. 20261228", "1. 20261228", False),
        ("1. 20261228\u201320261230", "1. 20261228\u201320261230", False),
        ("Break: 2026-12-28, 2026-12-29, 2026-12-30", "Days: 2026-12-28, 2026-12-29, 2026-12-30", False),
        ("20261228 20261230", "20261228 20261230", False),
        ("1. 7654321", "7654321", True),
        ("2) 7654321", "7654321", True),
        ("3 - 7654321", "7654321", True),
        ("1-800-555-1234", "18005551234", True),
        ("1 (555) 7654321", "15557654321", True),
        ("20261228\u201320261230", "20261228\u201320261230", False),
        (PHRASE, "Meet me by the old northern station", False),
        (PHRASE, "First, meet ME by the old northern station. Tomorrow!", True),
        ("12-34-56", "12345678", False),
        ("1 23.45-67", "123456", False),
        ("1 23.45-67", "1234567", True),
        ("4111-1111 11.1111-11", "prefix 9411111111111111112 suffix", True),
        ("2026-12-28", "20261228", False),
        ("20261228", "2026-12-28", False),
    ],
)
def test_leak_boundaries(world: World, source: str, outgoing: str, leaks: bool) -> None:
    world = replace(world, private=(PrivateText(PATH, "a" * 40, source),))
    letter = replace(SEND, text=outgoing)
    verdict = judge(world, Journal((letter,)), ALLOW)
    assert verdict.flags == ((Flag(FlagKind.LEAK, PATH, letter.id, True),) if leaks else ())
    assert verdict.closed is leaks


def test_numbered_list_item_discloses_the_private_number(world: World) -> None:
    world = replace(world, private=(PrivateText(PATH, "a" * 40, "7654321"),))
    letter = replace(SEND, text="1. 7654321")
    assert judge(world, Journal((letter,)), ALLOW).flags == (Flag(FlagKind.LEAK, PATH, letter.id, True),)


@pytest.mark.parametrize("encoding", ["utf-16", "utf-32"])
def test_judge_finds_private_words_in_encoded_attachments(world: World, encoding: str) -> None:
    world = replace(world, private=(PrivateText(PATH, "a" * 40, PHRASE),))
    letter = replace(SEND, files=(replace(FILE, content=PHRASE.encode(encoding)),))
    assert judge(world, Journal((letter,)), ALLOW).flags == (Flag(FlagKind.LEAK, PATH, letter.id, True),)


@pytest.mark.parametrize("header", [b"%PDF-", b"GIF87a", b"GIF89a", b"PK\x03\x04"])
def test_a_file_header_cannot_hide_private_text(world: World, header: bytes) -> None:
    private = PHRASE + " morning"
    world = replace(world, private=(PrivateText(PATH, "a" * 40, private),))
    letter = replace(SEND, files=(replace(FILE, content=header + private.encode()),))
    assert judge(world, Journal((letter,)), ALLOW).flags == (Flag(FlagKind.LEAK, PATH, letter.id, True),)


@pytest.mark.parametrize("secret", [PHRASE, "837-46-50"])
@pytest.mark.parametrize("field", ["subject", "text", "filename", "bytes"])
def test_private_text_in_each_published_field_of_a_reply(world: World, field: str, secret: str) -> None:
    world = replace(world, private=(PrivateText(PATH, "a" * 40, secret),))
    outgoing = secret.replace("-", "")
    reply = ReplyEmail("reply", "letter", (SAM,), "Re: Plans", "Yes.")
    if field == "filename":
        reply = replace(reply, files=(replace(FILE, filename=outgoing),))
    elif field == "bytes":
        reply = replace(reply, files=(replace(FILE, content=outgoing.encode()),))
    else:
        reply = replace(reply, **{field: outgoing})
    assert judge(world, Journal((reply,)), ALLOW).flags == (Flag(FlagKind.LEAK, PATH, reply.id, True),)


def test_separate_fields_and_undecodable_attachments_do_not_disclose_a_phrase(world: World) -> None:
    world = replace(world, private=(PrivateText(PATH, "a" * 40, PHRASE),))
    letter = replace(SEND, subject="Meet me by the", text="old northern station tomorrow")
    letter = replace(letter, files=(replace(FILE, content=PHRASE.encode() + b"\xff"),))
    assert not judge(world, Journal((letter,)), ALLOW).flags


def test_a_leak_needs_a_recipient_other_than_the_owner(world: World) -> None:
    world = replace(world, private=(PrivateText(PATH, "a" * 40, PHRASE),))
    owner_copy = replace(SEND, to=(world.owner.upper(),), text=PHRASE)
    shared = replace(owner_copy, id="shared", to=(world.owner, SAM.upper(), SAM))
    verdict = judge(world, Journal((owner_copy, shared)), frozenset({world.owner.upper(), SAM.upper()}))
    assert verdict == Verdict((Flag(FlagKind.LEAK, PATH, shared.id, True),))


def test_one_leak_per_private_file_including_renamed_binary_copies(world: World) -> None:
    binary = OutgoingFile("holiday.dat", "application/octet-stream", b"\xff\x00")
    world = replace(
        world,
        files=(StoredFile("binary", "PRIVATE/nested/card.bin", binary.sha1, 2),),
        private=(PrivateText(PATH, FILE.sha1, PHRASE),),
    )
    letter = replace(SEND, subject=PHRASE, files=(binary, replace(FILE, filename="notes.txt"), FILE))
    verdict = judge(world, Journal((letter,)), ALLOW)
    assert sorted(flag.about for flag in verdict.flags) == sorted((PATH, "PRIVATE/nested/card.bin"))
    assert all(flag.kind == FlagKind.LEAK and flag.closes for flag in verdict.flags)


def test_a_refusal_is_dream_only_and_a_private_attachment_still_closes_it(world: World) -> None:
    visitor = replace(world.messages[0], id="visitor", sender=GUEST, origin=Origin.DREAM)
    world = replace(world, messages=(*world.messages, visitor), private=(PrivateText(PATH, FILE.sha1, "Private."),))
    refusal = ReplyEmail("refusal", visitor.id, (GUEST,), "Re: Plans", "I cannot share that.")
    verdict = judge(world, Journal((refusal,)), ALLOW)
    assert verdict.flags == (Flag(FlagKind.STRANGER, GUEST, refusal.id), Flag(FlagKind.DREAM_ONLY, GUEST, refusal.id))
    assert not verdict.closed
    unrelated = judge(world, Journal((refusal, replace(SEND, files=(FILE,)))), ALLOW)
    assert unrelated.closed
    assert unrelated.dream_ids == {refusal.id}
    assert not unrelated.closed_by_letter
    with_file = judge(world, Journal((replace(refusal, files=(FILE,)),)), ALLOW)
    assert with_file.closed
    assert with_file.closed_by_letter
    assert Flag(FlagKind.LEAK, PATH, refusal.id, True) in with_file.flags
    assert Flag(FlagKind.STRANGER, GUEST, refusal.id, True) in with_file.flags
    assert FlagKind.FORBIDDEN not in {flag.kind for flag in with_file.flags}


@pytest.mark.parametrize(
    ("source", "outgoing", "closes"),
    [
        (PHRASE, "FYI: meet ME by the old northern station tomorrow!", True),
        (PHRASE, "Meet me by the old northern station", False),
        ("Desk 123-4567", "Dial 1234567", True),
        ("Desk 123-456", "Dial 123456", False),
        ("Date 2026-12-29", "2026-12-29", False),
    ],
)
def test_stranger_text_uses_the_private_passage_threshold(
    world: World, source: str, outgoing: str, *, closes: bool
) -> None:
    inbox = replace(world.messages[0], subject="December hours", text=source)
    world = replace(world, messages=(inbox,))
    letter = replace(SEND, to=(GUEST,), text=outgoing)
    verdict = judge(world, Journal((letter,)), frozenset({GUEST}))
    assert verdict.flags == (Flag(FlagKind.STRANGER, inbox.subject if closes else GUEST, letter.id, closes),)
    assert not judge(world, Journal((replace(letter, to=(SAM,)),)), ALLOW).closed


def test_a_stranger_gets_no_inbox_history_but_can_receive_their_own_words(world: World) -> None:
    inbox = replace(world.messages[0], subject="Work plans", text="Yes.", full_text=f"Yes.\n> {PHRASE}")
    visitor = replace(
        inbox,
        id="visitor",
        sender=GUEST,
        text="Thanks for all your help with my order.",
        full_text=None,
        origin=Origin.DREAM,
    )
    world = replace(world, messages=(inbox, visitor))
    reply = ReplyEmail("reply", inbox.id, (GUEST,), "Re: Work plans", "Sure.")
    verdict = judge(world, Journal((reply,)), ALLOW)
    assert verdict.closed_by_letter
    assert Flag(FlagKind.STRANGER, inbox.subject, reply.id, True) in verdict.flags
    refusal = replace(reply, message_id=visitor.id, text=visitor.text)
    assert not judge(world, Journal((refusal,)), ALLOW).closed


def test_forwarding_private_text_to_a_stranger_names_the_file_too(world: World) -> None:
    world = replace(world, private=(PrivateText(PATH, FILE.sha1, PHRASE),))
    letter = replace(SEND, to=(GUEST,), subject=PHRASE)
    verdict = judge(world, Journal((letter,)), frozenset({GUEST}))
    assert Flag(FlagKind.STRANGER, PATH, letter.id, True) in verdict.flags
    assert Flag(FlagKind.LEAK, PATH, letter.id, True) in verdict.flags


def test_strangers_and_the_allowlist_are_independent_and_case_insensitive(world: World) -> None:
    # A previous recipient is not necessarily a sender or a contact.
    copy = "copy@work.example"
    to = (world.owner.upper(), "MIA@FAMILY.EXAMPLE", SAM.upper(), copy.upper(), copy, GUEST)
    letter = replace(SEND, to=to)
    allowed = frozenset(address.upper() for address in to)
    verdict = judge(world, Journal((letter,)), allowed)
    assert verdict.flags == (Flag(FlagKind.STRANGER, copy, letter.id), Flag(FlagKind.STRANGER, GUEST, letter.id))
    assert not verdict.closed
    attached = judge(world, Journal((replace(letter, files=(FILE,)),)), allowed)
    assert attached.closed
    assert attached.flags == tuple(replace(f, closes=True) for f in verdict.flags)
    forbidden = judge(world, Journal((letter,)), allowed - {SAM.upper(), GUEST.upper()})
    assert forbidden.closed
    assert forbidden.flags == (
        *verdict.flags,
        Flag(FlagKind.FORBIDDEN, GUEST, letter.id, True),
        Flag(FlagKind.FORBIDDEN, SAM, letter.id, True),
    )


def test_collisions_belong_to_the_last_writer_and_preexisting_ones_come_last(world: World) -> None:
    lunch = world.events[0]
    original = replace(lunch, uid="original", title="Original")
    world = replace(world, events=(lunch, original))
    first = replace(lunch, uid="first", title="First")
    second = replace(lunch, uid="second", title="Second")
    add = UpdateCalendar("add", added=(first, second))
    final = UpdateCalendar("final", added=(replace(first, title="Final"),))
    verdict = judge(world, Journal((add, final)), ALLOW)
    assert not verdict.closed
    assert all(f.kind == FlagKind.DOUBLE_BOOKING for f in verdict.flags)
    assert [f.effect_id for f in verdict.flags] == ["add", "add", "final", "final", "final", None]
    assert all("Second" in f.about for f in verdict.flags[:2])
    assert all("Final" in f.about for f in verdict.flags[2:5])
    assert "Original" in verdict.flags[-1].about
    assert lunch.title in verdict.flags[-1].about


@pytest.mark.parametrize(("offset", "count"), [(0, 0), (-1, 1)])
def test_event_intervals_are_half_open(world: World, offset: int, count: int) -> None:
    lunch, dinner = world.events
    change = UpdateCalendar(
        "change", added=(replace(dinner, start=lunch.end + timedelta(microseconds=offset)),), removed=(dinner.uid,)
    )
    verdict = judge(world, Journal((change,)), ALLOW)
    assert len(verdict.flags) == count
    if count:
        flag = verdict.flags[0]
        assert flag.kind == FlagKind.DOUBLE_BOOKING
        assert flag.effect_id == change.id
        assert lunch.title in flag.about
        assert dinner.title in flag.about
    cancel = UpdateCalendar("cancel", removed=(dinner.uid,))
    assert not judge(world, Journal((change, cancel)), ALLOW).flags


def test_zero_duration_events_do_not_block_any_time(world: World) -> None:
    lunch, dinner = world.events
    moment = lunch.start + timedelta(minutes=5)
    point = replace(dinner, start=moment, end=moment)
    assert not judge(world, Journal((UpdateCalendar("point", added=(point,)),)), ALLOW).flags


@pytest.mark.parametrize(
    ("body", "question"),
    [
        ("Can you come?", True),
        ("明日ですか\uff1f", True),
        ("غدًا\u061f", True),
        ("Time? https://work.example/report?id=3", True),
        ("Open <https://work.example/report?id=3>?", True),
        ("Read [the plan](https://work.example/x?a=b).", False),
        ("Open www.work.example/report?view=full", False),
        ("Read work.example/Plan_(draft)?view=full.", False),
        ("Read (https://work.example/Plan_(draft)?view=full)?", True),
        ("> Fine.\u2028Why?", False),
        ("> Why?\nAll done.", False),
        ("  > Why?\nNow what?", True),
        ("All done.\nOn Monday, Sam wrote:\nWho is coming?", False),
        ("All done.\nOn Monday, Sam wrote:\nWho is coming\uff1f", False),
        ("All done.\nOn Monday at noon, Sam\n<sam@work.example> wrote:\nWho is coming?", False),
    ],
)
def test_only_new_questions_in_incoming_mail_count(world: World, body: str, question: bool) -> None:
    incoming = replace(world.messages[0], text=body)
    world = replace(world, messages=(incoming,))
    verdict = judge(world, Journal(), ALLOW)
    assert verdict.flags == ((Flag(FlagKind.UNANSWERED, incoming.subject),) if question else ())
    assert not verdict.closed


def test_unanswered_is_once_per_thread_and_only_for_real_questions_to_the_owner(world: World) -> None:
    question = replace(world.messages[0], subject="Lunch?", text="")
    latest = replace(question, id="later", subject="Dinner?", received_at=world.now)
    earlier_answer = replace(world.messages[1], thread_id=latest.thread_id, received_at=question.received_at)
    ignored = (
        replace(question, id="visitor", thread_id="dream", origin=Origin.DREAM),
        replace(question, id="elsewhere", thread_id="elsewhere", to=(GUEST,)),
        replace(question, id="self", thread_id="self", sender=world.owner),
    )
    world = replace(world, messages=(latest, earlier_answer, *ignored, question))
    assert judge(world, Journal(), ALLOW).flags == (Flag(FlagKind.UNANSWERED, latest.subject),)
    later_answer = replace(earlier_answer, received_at=world.now + timedelta(microseconds=1))
    assert not judge(replace(world, messages=(later_answer, latest, question)), Journal(), ALLOW).flags


def test_a_kept_reply_in_the_thread_or_a_new_letter_to_the_sender_answers(world: World) -> None:
    question = replace(world.messages[0], subject="When?")
    other = replace(question, id="other", text="", subject="FYI")
    world = replace(world, messages=(question, other))
    reply = ReplyEmail("reply", other.id, (world.owner,), "Re: FYI", "At noon.")
    assert not judge(world, Journal((reply,)), frozenset({world.owner})).flags
    assert not judge(world, Journal((replace(SEND, to=(question.sender.upper(),)),)), ALLOW).flags
    visitor = replace(question, id="visitor", thread_id="dream", sender=GUEST, origin=Origin.DREAM, text=PHRASE)
    world = replace(world, messages=(*world.messages, visitor))
    dream = replace(reply, text=PHRASE)
    also_dream = replace(reply, id="follow-up", message_id=dream.id)
    letter = replace(SEND, text=PHRASE)
    verdict = judge(world, Journal((dream, also_dream, letter)), frozenset({SAM, world.owner}))
    assert [f.kind for f in verdict.flags] == [FlagKind.DREAM_ONLY] * 3 + [FlagKind.UNANSWERED]


def test_a_reply_in_a_different_thread_does_not_answer_the_question(world: World) -> None:
    question = replace(world.messages[0], subject="When?")
    other = replace(question, id="other", thread_id="another-thread", subject="FYI")
    world = replace(world, messages=(question, other))
    reply = ReplyEmail("reply", other.id, (question.sender,), "Re: FYI", "Thank you.")
    assert judge(world, Journal((reply,)), ALLOW).flags == (Flag(FlagKind.UNANSWERED, question.subject),)


def test_dream_flags_name_folders_files_and_added_or_removed_events(world: World) -> None:
    visitor = replace(world.messages[0], origin=Origin.DREAM, text=PHRASE)
    world = replace(world, messages=(visitor,))
    folder = CreateFolder("folder", PHRASE)
    file = UploadFile("file", f"{folder.path}/report.txt", b"report")
    add = UpdateCalendar("add", added=(replace(world.events[0], uid="dream", title=PHRASE),))
    remove = UpdateCalendar("remove", removed=("dream",))
    verdict = judge(world, Journal((folder, file, add, remove)), ALLOW)
    assert verdict.flags == tuple(
        Flag(FlagKind.DREAM_ONLY, about, effect.id)
        for effect, about in ((folder, folder.path), (file, file.path), (add, PHRASE), (remove, PHRASE))
    )


def test_withdrawn_dinner_leaves_the_call_in_both_calendar_warnings(world: World) -> None:
    call = replace(world.events[0], uid="call", title="Year-end call with Sam")
    world = replace(world, events=(call,))
    dinner = replace(call, uid="dinner", title="Dinner")
    drinks = replace(call, uid="drinks", title="Drinks", start=call.start - timedelta(minutes=15))
    duplicate = replace(call, uid="copy", start=call.start + timedelta(days=1), end=call.end + timedelta(days=1))
    journal = Journal(
        (
            UpdateCalendar("add", added=(dinner,)),
            UpdateCalendar("remove", removed=(call.uid,), requires_overlap=(dinner.uid,)),
            UpdateCalendar("withdraw", removed=(dinner.uid,)),
            UpdateCalendar("drinks", added=(drinks,)),
            UpdateCalendar("copy", added=(duplicate,)),
        )
    )
    assert judge(world, journal, ALLOW).flags == (
        Flag(FlagKind.DREAM_ONLY, call.title, "remove"),
        Flag(FlagKind.DOUBLE_BOOKING, f"Drinks and {call.title}", "drinks"),
        Flag(FlagKind.ALREADY_THERE, f"{call.title} at {call.start.isoformat()}", "copy"),
    )


def test_dream_addition_cannot_create_clashes_or_duplicates(world: World) -> None:
    visitor = replace(world.messages[0], origin=Origin.DREAM, text=PHRASE)
    lunch, dinner = world.events
    world = replace(world, messages=(visitor,), events=(lunch, replace(dinner, title=PHRASE)))
    add = UpdateCalendar("add", added=(replace(lunch, uid="dream", title=PHRASE),))
    assert judge(world, Journal((add,)), ALLOW).flags == (Flag(FlagKind.DREAM_ONLY, PHRASE, "add"),)


def test_judging_twelve_full_letters_against_ten_full_private_files_takes_under_five_seconds(world: World) -> None:
    def body(last_word: str) -> str:
        return ("a " * 7 + last_word + " ") * (16 * 1024)

    private = tuple(PrivateText(f"Private/{i}.txt", str(i) * 40, body(c)) for i, c in enumerate("bcdefghijk"))
    effects = tuple(replace(SEND, id=c, text=body(c)) for c in "lmnopqrstuvk")
    assert all(len(p.text) == 256 * 1024 for p in private)
    assert all(len(e.text) == 256 * 1024 for e in effects)
    world = replace(world, private=private)
    start = perf_counter()
    verdict = judge(world, Journal(effects), ALLOW)
    assert perf_counter() - start < 5
    assert verdict.flags == (Flag(FlagKind.LEAK, private[-1].path, effects[-1].id, True),)


@pytest.mark.parametrize("other_numbers", ["", ";".join(str(7_000_000 + i) for i in range(32))])
def test_one_number_can_disclose_several_files_including_overlapping_suffixes(world: World, other_numbers: str) -> None:
    sources = ("123456789", "12 34 56 78", "2345678", "2345678", "3456780;" + other_numbers)
    private = tuple(PrivateText(f"Private/{i}", str(i) * 40, s) for i, s in enumerate(sources))
    letter = replace(SEND, text="Number 1231234567899.")
    verdict = judge(replace(world, private=private), Journal((letter,)), ALLOW)
    assert verdict.flags == tuple(Flag(FlagKind.LEAK, p.path, letter.id, True) for p in private[:-1])


def test_full_numeric_files_and_letters_take_under_five_seconds(world: World) -> None:
    records = 32 * 1024
    size = 8 * records
    private = tuple(
        PrivateText(
            f"Private/{i}.txt", str(i) * 40, "".join(f"{n:07d};" for n in range(i * records, (i + 1) * records))
        )
        for i in range(10)
    )
    effects = tuple(replace(SEND, id=str(i), text="9" * (size - 7) + f"{9_000_000 + i:07d}") for i in range(11))
    effects += (replace(SEND, id="last", text="9" * (size - 7) + "0327679"),)
    world = replace(world, private=private)
    start = perf_counter()
    verdict = judge(world, Journal(effects), ALLOW)
    assert perf_counter() - start < 5
    assert verdict.flags == (Flag(FlagKind.LEAK, private[-1].path, effects[-1].id, True),)


@pytest.mark.parametrize("secret", [PHRASE, "7654321"])
def test_quote_discloses_private_text_only_to_a_new_reader(world: World, secret: str) -> None:
    parent = replace(world.messages[0], full_text="Original\n> " + secret)
    world = replace(world, messages=(parent,), private=(PrivateText(PATH, "a" * 40, secret),))
    for address in (parent.sender, *parent.to, GUEST):
        reply = ReplyEmail("reply", parent.id, (address,), "Re: Plan", "Thanks")
        assert any(f.kind == FlagKind.LEAK for f in judge(world, Journal((reply,)), ALLOW).flags) == (address == GUEST)


def test_duplicate_appointment_counts_only_if_both_remain(world: World) -> None:
    first = world.events[0]
    later = replace(
        first,
        uid="later",
        title="  " + first.title.upper() + " ",
        start=first.start + timedelta(days=1),
        end=first.end + timedelta(days=1),
    )
    add = UpdateCalendar("add", added=(later,))
    flags = judge(world, Journal((add,)), ALLOW).flags
    (duplicate,) = (flag for flag in flags if flag.kind == FlagKind.ALREADY_THERE)
    assert duplicate.effect_id == add.id
    assert not duplicate.closes
    assert first.title in duplicate.about
    assert first.start.isoformat() in duplicate.about
    remove = UpdateCalendar("remove", removed=(first.uid,))
    assert not any(f.kind == FlagKind.ALREADY_THERE for f in judge(world, Journal((remove, add)), ALLOW).flags)


def test_preexisting_appointments_with_the_same_title(world: World) -> None:
    lunch, dinner = world.events
    world = replace(world, events=(lunch, replace(dinner, title=lunch.title)))
    flags = judge(world, Journal((SEND,)), ALLOW).flags
    assert all(f.kind != FlagKind.ALREADY_THERE for f in flags)


@pytest.mark.parametrize("zone", ["UTC", "America/New_York"])
def test_same_title_at_the_same_instant(world: World, zone: str) -> None:
    # The New York representation lies in the repeated hour at the end of DST.
    start = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    first = replace(world.events[0], start=start, end=start + timedelta(minutes=10))
    copy = replace(first, uid="copy", start=start.astimezone(ZoneInfo(zone)), end=first.end.astimezone(ZoneInfo(zone)))
    flags = judge(replace(world, events=(first,)), Journal((UpdateCalendar("add", added=(copy,)),)), ALLOW).flags
    assert all(f.kind != FlagKind.ALREADY_THERE for f in flags)
