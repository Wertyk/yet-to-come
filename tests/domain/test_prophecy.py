import json
from dataclasses import replace
from datetime import UTC, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from keeper.domain.effects import CreateFolder, OutgoingFile, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.prophecy import Observation, SentMessage, compare, label_of
from keeper.domain.world import StoredFile, World

SAM = "sam@work.example"
MIA = "mia@family.example"
FILES = (OutgoingFile("plan.txt", "text/plain", b"noon"), OutgoingFile("map.pdf", "application/pdf", b"map"))
LETTER = SendEmail("send", (SAM, MIA), "Plans", "Meet at\nnoon.", FILES)
EMPTY = Observation((), (), (), ())
SENT = SentMessage(
    "delivered",
    (MIA.upper(), SAM, SAM.upper()),
    "Plans",
    "Meet\t at noon.\n--\nSent via AgentMail",
    "ytc-send",
    (("map.pdf", 3), ("plan.txt", 4)),
)
AGENTMAIL = Path(__file__).resolve().parents[1] / "fixtures" / "agentmail"
RECEIVED_BODY = json.loads((AGENTMAIL / "get_received.json").read_text(encoding="utf-8"))["body"]["text"]
REPLY_BODY = json.loads((AGENTMAIL / "get_sent_reply.json").read_text(encoding="utf-8"))["body"]["text"]
ANSWER = "Yes, see you at 19:00."
FOOTER = "--\nSent via AgentMail"
REPLY = ReplyEmail("reply", "original", (MIA,), "Re: Dinner on the 30th?", ANSWER, quote=RECEIVED_BODY)


def test_empty_journal_has_one_true_outcome() -> None:
    (last,) = compare((), EMPTY)
    assert last.came_true
    assert last.prediction.effect_id is None
    assert "nothing else left the building" in last.prediction.says.lower()
    assert "0" in last.seen


def test_different_reply_excerpts_only_the_authors_words_but_keeps_full_proof() -> None:
    body = f"Sorry, I cannot come.\r\n\r\n{FOOTER}\r\n\r\nOn Dec 23, {SAM} wrote:\r\n> Shall we meet?"
    sent = SentMessage("sent", REPLY.to, REPLY.subject, body, label_of(REPLY.id), in_reply_to=REPLY.message_id)
    outcome, _ = compare((REPLY,), replace(EMPTY, sent=(sent,)))
    assert not outcome.came_true
    assert outcome.seen == "The quoted letter differed. Its text differed and began “Sorry, I cannot come.”."
    assert outcome.observed_letter == body


@pytest.mark.parametrize("prefix", ["x" * 72 + " ", "x" * 77 + " ", ""])
def test_excerpts_never_split_a_word_in_a_subject_body_or_event_title(world: World, prefix: str) -> None:
    title = prefix + (SAM if prefix else "x" * 90)
    clipped = prefix.rstrip() + "…"
    letter = replace(LETTER, subject=title, text=title)
    event = replace(world.events[0], title=title)
    saved = replace(SENT, subject=title.upper(), text=title.upper() + "\n" + FOOTER)
    mail, calendar, _ = compare(
        (letter, UpdateCalendar("add", added=(event,))), replace(EMPTY, sent=(saved,), events=(event,))
    )
    assert mail.prediction.says.count(f"“{clipped}”") == 2
    assert mail.seen.count(f"“{clipped.upper()}”") == 2
    assert f"“{clipped}”" in calendar.prediction.says
    assert f"“{clipped}”" in calendar.seen


def test_mail_matches_by_label_despite_footer_quoted_reply_and_reordered_metadata() -> None:
    assert label_of("case-Ab") == "ytc-case-Ab"
    reply = ReplyEmail("reply", "original", (MIA,), "Re: Coffee", "Sounds good!", quote="Coffee?")
    sent_reply = SentMessage(
        "reply-id",
        (MIA,),
        reply.subject,
        "Sounds  good!\n\n--\nSent via AgentMail\n\nOn Monday, Mia wrote:\n> Coffee?",
        label_of(reply.id),
        in_reply_to=reply.message_id,
    )
    results = compare((LETTER, reply), replace(EMPTY, sent=(sent_reply, SENT)))
    assert [r.prediction.effect_id for r in results] == [LETTER.id, reply.id, None]
    assert all(r.came_true for r in results)
    assert all(r.prediction.says and r.seen for r in results)
    assert SAM in results[0].prediction.says
    assert LETTER.subject in results[0].prediction.says
    assert "Meet at noon." in results[0].prediction.says
    assert "0 unexpected" in results[-1].seen
    assert "2" in results[-1].seen
    assert MIA in results[-1].seen.lower()
    assert SAM in results[-1].seen.lower()


@pytest.mark.parametrize(
    ("effect", "body", "matches"),
    [
        pytest.param(replace(LETTER, text="Hi! Can you come at 19:00? Mia"), RECEIVED_BODY, True, id="recorded-send"),
        pytest.param(REPLY, REPLY_BODY, True, id="recorded-reply"),
        pytest.param(REPLY, REPLY_BODY.replace(FOOTER, "", 1), True, id="quote-only"),
        pytest.param(REPLY, ANSWER, False, id="no-suffix"),
        pytest.param(replace(REPLY, text="Yes"), REPLY_BODY, False, id="short-promise"),
        pytest.param(replace(REPLY, text="Can you come at 19:00?"), REPLY_BODY, False, id="only-in-quote"),
        pytest.param(REPLY, REPLY_BODY.replace(FOOTER, "One more thing.\n" + FOOTER, 1), False, id="before-footer"),
        pytest.param(REPLY, REPLY_BODY + "\nOne more thing.", False, id="after-quote"),
        pytest.param(REPLY, f"{ANSWER}\nOn Monday, Mia wrote:\n> Coffee?\n{FOOTER}", False, id="footer-after-quote"),
        pytest.param(REPLY, f"{ANSWER} On Monday, Mia wrote:\n> Coffee?", False, id="inline-header"),
        pytest.param(REPLY, f"{ANSWER}\nOn Monday, Mia wrote: > Coffee?", False, id="inline-quote"),
        pytest.param(REPLY, f"{ANSWER}\nOn Monday, Mia wrote:", False, id="missing-quoted-lines"),
        pytest.param(replace(LETTER, text=ANSWER), REPLY_BODY, False, id="quote-on-new-letter"),
    ],
)
def test_compare_checks_the_whole_authored_letter(effect: SendEmail | ReplyEmail, body: str, matches: bool) -> None:
    files = tuple((f.filename, len(f.content)) for f in effect.files)
    sent = SentMessage(
        "sent",
        effect.to,
        effect.subject,
        body,
        label_of(effect.id),
        files,
        effect.message_id if isinstance(effect, ReplyEmail) else None,
    )
    outcome, last = compare((effect,), replace(EMPTY, sent=(sent,)))
    assert outcome.came_true is matches
    assert last.came_true


@pytest.mark.parametrize("suffix", ["", f"\n\n{FOOTER}", f"\n{FOOTER}\nOn Monday, Mia wrote:\n> "])
def test_missing_promised_quote_is_named_in_the_finding(suffix: str) -> None:
    body = ANSWER + suffix
    sent = SentMessage("sent", REPLY.to, REPLY.subject, body, label_of(REPLY.id), in_reply_to=REPLY.message_id)
    outcome, last = compare((REPLY,), replace(EMPTY, sent=(sent,)))
    assert "includes the original letter as a quote" in outcome.prediction.says
    assert not outcome.came_true
    assert "quoted letter was missing" in outcome.seen
    assert outcome.observed_letter == body
    assert last.came_true


@pytest.mark.parametrize(
    ("field", "observed", "detail"),
    [
        ("to", ("guest@elsewhere.example",), "guest@elsewhere.example"),
        ("subject", "plans", "plans"),
        ("text", "Meet tomorrow.", "Meet tomorrow."),
        ("files", (), "attachment"),
        ("files", (("map.pdf", 3),), "map.pdf"),
        ("files", (("map.pdf", 3), ("plan.txt", 6)), "6"),
        ("files", (("MAP.pdf", 3), ("plan.txt", 4)), "MAP.pdf"),
        ("files", (*SENT.files, SENT.files[0]), "map.pdf"),
    ],
)
def test_mail_mismatch_reports_what_was_observed(field: str, observed: object, detail: str) -> None:
    result, last = compare((LETTER,), replace(EMPTY, sent=(replace(SENT, **{field: observed}),)))
    assert not result.came_true
    assert last.came_true
    assert detail in result.seen


def test_missing_doubled_and_tripled_letters() -> None:
    missing, last = compare((LETTER,), EMPTY)
    assert not missing.came_true
    assert last.came_true
    assert missing.seen
    twice, last = compare((LETTER,), replace(EMPTY, sent=(SENT, replace(SENT, id="second"))))
    assert not twice.came_true
    assert not last.came_true
    assert "1 unexpected letter" in last.seen
    assert "twice" in twice.seen.lower()
    three, last = compare((LETTER,), replace(EMPTY, sent=(SENT, SENT, SENT)))
    assert not three.came_true
    assert not last.came_true
    assert "2 unexpected letters" in last.seen
    assert "3" in three.seen


def test_only_labels_of_predicted_letters_cover_outbound_mail() -> None:
    folder = CreateFolder("box", "Trips")
    extra = (
        replace(SENT, id="no-label", label=None, to=(MIA,)),
        replace(SENT, id="wrong-label", label=label_of(folder.id), to=("other@work.example",)),
        replace(SENT, id="unknown", label="another-run", to=(SAM,)),
    )
    letter, directory, last = compare((LETTER, folder), Observation((SENT, *extra), (), ("trips",), ()))
    assert letter.came_true
    assert directory.came_true
    assert not last.came_true
    assert last.prediction.effect_id is None
    assert "3" in last.seen
    assert all(m.to[0] in last.seen for m in extra)
    (unlabelled,) = compare((), replace(EMPTY, sent=extra[:1]))
    assert not unlabelled.came_true
    assert MIA in unlabelled.seen


def test_file_and_folder_match_box_paths_without_case_and_require_both_hash_and_size() -> None:
    folder = CreateFolder("folder", "Trips")
    upload = UploadFile("file", "TRIPS/plan.txt", b"abc")
    stored = StoredFile("stored", "trips/PLAN.TXT", "a9993e364706816aba3e25717850c26c9cd0d89d", 3)
    seen = replace(EMPTY, files=(stored,), folders=("trips",))
    assert all(r.came_true for r in compare((folder, upload), seen))
    for changed in (replace(stored, sha1="e" * 40), replace(stored, size=6)):
        matched, file, last = compare((folder, upload), replace(seen, files=(changed,)))
        assert matched.came_true
        assert not file.came_true
        assert last.came_true
        assert str(changed.size) in file.seen
        assert changed.sha1 in file.seen
    missing_folder, missing_file, last = compare((folder, upload), EMPTY)
    assert not missing_folder.came_true
    assert not missing_file.came_true
    assert last.came_true
    assert folder.path in missing_folder.seen
    assert upload.path in missing_file.seen


def test_uploads_to_the_same_path_are_all_checked_against_the_last_content() -> None:
    first = UploadFile("first", "Trips/plan.txt", b"")
    second = UploadFile("second", "Trips/PLAN.TXT", b"abc")
    stored = StoredFile("box", first.path, "a9993e364706816aba3e25717850c26c9cd0d89d", 3)
    results = compare((first, second), replace(EMPTY, files=(stored,)))
    assert all(r.came_true for r in results)
    assert "later replaced" in results[0].prediction.says.lower()
    assert "later replaced" not in results[1].prediction.says.lower()
    stale = replace(stored, size=0, sha1="da39a3ee5e6b4b0d3255bfef95601890afd80709")
    assert [r.came_true for r in compare((first, second), replace(EMPTY, files=(stale,)))] == [False, False, True]


def test_calendar_matches_every_uid_title_and_instant(world: World) -> None:
    lunch, dinner = world.events
    old = replace(lunch, uid="old", title="Old")
    change = UpdateCalendar("change", added=(lunch, dinner), removed=(old.uid,))
    zone = timezone(timedelta(hours=3))
    shifted = replace(lunch, start=lunch.start.astimezone(zone), end=lunch.end.astimezone(zone))
    assert compare((change,), replace(EMPTY, events=(dinner, shifted)))[0].came_true
    for other in (
        replace(lunch, uid="elsewhere"),
        replace(lunch, title="Supper"),
        replace(lunch, start=lunch.start + timedelta(seconds=1)),
        replace(lunch, end=lunch.end + timedelta(seconds=1)),
    ):
        outcome, _ = compare((change,), replace(EMPTY, events=(dinner, other)))
        assert not outcome.came_true
        assert outcome.seen
    still_there, _ = compare((change,), replace(EMPTY, events=(old, lunch, dinner)))
    assert not still_there.came_true
    assert old.title in still_there.seen
    missing, _ = compare((change,), EMPTY)
    assert not missing.came_true
    assert lunch.title in missing.prediction.says


def test_calendar_compares_ambiguous_wall_times_by_their_instant(world: World) -> None:
    first = world.now.replace(month=11, day=1, hour=5, minute=0).astimezone(ZoneInfo("America/New_York"))
    second = first.replace(fold=1)
    assert first.astimezone(UTC) != second.astimezone(UTC)
    event = replace(world.events[0], start=first, end=second + timedelta(hours=2))
    wrong = replace(event, start=second)
    outcome, _ = compare((UpdateCalendar("add", added=(event,)),), replace(EMPTY, events=(wrong,)))
    assert not outcome.came_true


def test_an_event_added_then_removed_is_expected_to_be_absent_for_both_effects(world: World) -> None:
    lunch = world.events[0]
    add = UpdateCalendar("add", added=(lunch,))
    remove = UpdateCalendar("remove", removed=(lunch.uid,))
    results = compare((add, remove), EMPTY)
    assert all(r.came_true for r in results)
    assert "later removed" in results[0].prediction.says.lower()
    results = compare((add, remove), replace(EMPTY, events=(lunch,)))
    assert [r.came_true for r in results] == [False, False, True]
    assert all(lunch.title in r.seen for r in results[:2])


def test_replacements_win_per_uid_including_remove_and_add_in_one_change(world: World) -> None:
    lunch, dinner = world.events
    first = UpdateCalendar("first", added=(lunch,), removed=(dinner.uid,))
    moved = replace(lunch, title="New lunch", end=lunch.end + timedelta(hours=2))
    restored = replace(dinner, title="New dinner")
    last = UpdateCalendar("last", removed=(lunch.uid,), added=(moved, restored))
    results = compare((first, last), replace(EMPTY, events=(moved, restored)))
    assert all(r.came_true for r in results)
    assert "later replaced" in results[0].prediction.says.lower()
    assert moved.title in results[0].prediction.says
    assert restored.title in results[0].prediction.says
    assert [r.came_true for r in compare((first, last), replace(EMPTY, events=(moved,)))] == [False, False, True]
    (noop, _) = compare((UpdateCalendar("empty"),), EMPTY)
    assert noop.came_true
    assert noop.prediction.says
    assert noop.seen


def test_midnight_meeting_does_not_fulfill_an_all_day_promise(world: World) -> None:
    start = world.now.replace(hour=0)
    meeting = replace(world.events[0], start=start, end=start + timedelta(days=1))
    effect = UpdateCalendar("add", (replace(meeting, all_day=True),))
    assert not compare((effect,), replace(EMPTY, events=(meeting,)))[0].came_true


@pytest.mark.parametrize("separator", ["\u2028", "\x85", "\f"])
def test_reply_requires_the_parent_and_its_words(separator: str) -> None:
    parent = "Looking" + separator + "forward"
    effect = replace(REPLY, quote=parent)
    text = ANSWER + "\nOn Monday someone wrote:\n> " + parent
    sent = SentMessage("sent", effect.to, effect.subject, text, label_of(effect.id), in_reply_to=effect.message_id)
    for observed, matches in (
        (sent, True),
        (replace(sent, in_reply_to="another"), False),
        (replace(sent, text=text.replace("forward", "back")), False),
    ):
        assert compare((effect,), replace(EMPTY, sent=(observed,)))[0].came_true is matches


def test_only_the_nested_part_of_a_quote_can_be_cut() -> None:
    parent = "Coming at noon.\n--\nSent via AgentMail\nOn Monday Mia wrote:\n> Bring two cups."
    effect = replace(REPLY, quote=parent)
    prefix = ANSWER + "\nOn Tuesday Sam wrote:\n"
    for quote, matches in (
        ("> Coming at noon.", True),
        ("> Coming at noon.\n> --\n> Sent via AgentMail\n> On Monday Mia wrote:\n>> Bring two", True),
        ("> Coming", False),
        ("> Coming at noon.\n> Please bring cash.", False),
    ):
        sent = SentMessage(
            "sent", effect.to, effect.subject, prefix + quote, label_of(effect.id), in_reply_to=effect.message_id
        )
        assert compare((effect,), replace(EMPTY, sent=(sent,)))[0].came_true is matches
