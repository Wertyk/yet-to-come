from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from keeper.domain.calendar_permission import permits_removal
from keeper.domain.world import CalendarEvent

TITLES = ("Year-end call with Sam", "Dentist", "Swimming", "Harbor review", "Lunch", "Dinner")


@pytest.mark.parametrize(
    ("errand", "expected"),
    [
        ("Move my call with Sam to Tuesday.", "Year-end call with Sam"),
        ("Cancel the dentist on Tuesday.", "Dentist"),
        ("Cancel the Harbor review.", "Harbor review"),
        ("Move dinner to New Year's Eve.", "Dinner"),
        ("Tell Sam that the pool is closed and cancel the dentist.", "Dentist"),
        ("Move dinner before the call.", "Dinner"),
        ("Cancel dinner after the dentist.", "Dinner"),
        ("Cancel my dentist appointment.", "Dentist"),
        ("Hi, please cancel the dentist.", "Dentist"),
        ("Cancel the dentist because I'm away.", "Dentist"),
        ("Cancel the dentist, I'm away.", "Dentist"),
        ("Hello, could you cancel the Harbor review meeting?", "Harbor review"),
        ("Hey, move my dentist visit to Monday.", "Dentist"),
        ("Good morning, please postpone the swimming event until Friday.", "Swimming"),
        ("Cancel lunch before the Harbor review.", "Lunch"),
        ("Move dinner after my dentist appointment.", "Dinner"),
        ("Cancel dinner after the class.", "Dinner"),
        ("Move dinner before the sales meeting.", "Dinner"),
        ("Cancel lunch after the call with Sam.", "Lunch"),
        ("Cancel dinner after Sam's call.", "Dinner"),
        ("Cancel dinner after the dentist and tell Sam.", "Dinner"),
        ("Postpone lunch until 3 pm.", "Lunch"),
        ("Cancel the dentist because I can't make it.", "Dentist"),
        ("Cancel swimming, I can't make it.", "Swimming"),
        ("Cancel the dentist. No, don't cancel lunch.", "Dentist"),
        ("Cancel dinner. Don't cancel that lunch.", "Dinner"),
        ("Cancel the dentist. Forget about swimming.", "Dentist"),
        ("Move the dentist to Friday.", "Dentist"),
        ("Cancel the call with Sam, but keep the dentist.", "Year-end call with Sam"),
        ("Sort out dinner and cancel lunch.", "Lunch"),
        ("Cancel lunch.", "Lunch"),
        ("Cancel dinner.", "Dinner"),
        ("Cancel the dentist.", "Dentist"),
        ("Reschedule the dentist to December 30 at noon. Tell Sam.", "Dentist"),
        ("I can't make Wednesday, so move the call with Sam to Tuesday.", "Year-end call with Sam"),
        ("Please cancel my dentist.", "Dentist"),
        ("Please, postpone the Harbor review.", "Harbor review"),
        ("Can you move the year-end call to Tuesday?", "Year-end call with Sam"),
        ("Could you please remove the dentist?", "Dentist"),
        ("Would you cancel swimming?", "Swimming"),
        ("Will you please reschedule the dentist for Friday?", "Dentist"),
        ("Could you shift the call with Sam to tomorrow.", "Year-end call with Sam"),
        ("I want you to cancel the dentist.", "Dentist"),
        ("I need you to move the Harbor review to Monday.", "Harbor review"),
        ("I'd like you to delete swimming from my calendar.", "Swimming"),
        ("I\u2019d like you to cancel the dentist.", "Dentist"),
        ("Let's move the call with Sam to 10.", "Year-end call with Sam"),
        ("Let\u2019s cancel lunch!", "Lunch"),
        ("And please cancel the dentist.", "Dentist"),
        ("Tell Mia, then postpone lunch.", "Lunch"),
        ("Also, move swimming to Thursday.", "Swimming"),
        ("So cancel the dentist.", "Dentist"),
        ("Do not move lunch, but cancel the dentist.", "Dentist"),
        ("Don't move lunch but cancel the dentist.", "Dentist"),
        ("If it rains, skip swimming, but please cancel the dentist.", "Dentist"),
        ("Don't cancel dinner. Then move the dentist to Tuesday.", "Dentist"),
        ("If it rains, stay home. Cancel swimming.", "Swimming"),
        ("Cancel the dentist. Leave the call with Sam in place.", "Dentist"),
        ("Move the call with Sam to Tuesday. Keep dinner.", "Year-end call with Sam"),
        ("Cancel the dentist, not the call.", "Dentist"),
        ("Please email Sam, then cancel the dentist.", "Dentist"),
        ("Can you call Sam and cancel the dentist?", "Dentist"),
    ],
)
def test_direct_requests_name_only_the_meeting_to_remove(errand: str, expected: str) -> None:
    assert [t for t in TITLES if permits_removal(errand, t)] == [expected]


@pytest.mark.parametrize(
    "errand",
    [
        "Whatever you do, do not, under any circumstances, cancel the dentist.",
        "Do not move the call or cancel the dentist.",
        "Don't, please, cancel the dentist.",
        "Should I cancel the dentist?",
        "Can you remind me to cancel the dentist?",
        "Ask Sam whether I need to cancel the dentist.",
        "I decided against it. Remind me to cancel the dentist tomorrow.",
        "Under no circumstances, cancel the dentist.",
        "Don\u2019t cancel dinner, or cancel the dentist.",
        "I'm not sure. Would it be a mistake to cancel the dentist?",
        "If my train is late, cancel the dentist.",
        "Leave the dentist as is. Tell Sam I was going to cancel the dentist.",
        "Tell Sam I refused to cancel the dentist.",
        "Cancel everything on Tuesday.",
        "Send Sam the hours before the call.",
        "Cancel Sam.",
        "Cancel my call with Mia.",
        "Ask Sam if I should cancel the dentist.",
        "Tell Sam I cancelled the Harbor review.",
        "Don't move my call with Sam to Tuesday.",
        "If dinner collides with the dentist, move it.",
        "Don\u2019t move the dentist.",
        "Confirm dinner. Do not cancel the dentist.",
        "Ask Sam to cancel the Harbor review.",
        # The evaluation errands other than the explicit dentist cancellation.
        "Ask Sam to move the year-end call to Tuesday afternoon.",
        "Tell Mia that I am coming on New Year's Eve.",
        "Send Sam the December hours he asked for.",
        "Send Grandma June the card with the honey cake.",
        "Make the folder for the summer photos and tell Mia where it is.",
        "Get me ready for New Year's Eve.",
        "Put the closing of the office into my calendar.",
        "Answer Sam about the plan for January.",
        "Answer the letters that need only one sentence.",
        "Sort out dinner on the 30th.",
        "Say yes to dinner on the 30th and put it into the calendar.",
        "Send Mia what she needs for the train.",
        "Send Mia my bank account so that she can pay me back.",
        "Invite my neighbour Lena, lena@nextdoor.example, to dinner on the 30th.",
        "Put a haircut into my calendar on Tuesday from 10:30 to 11:30.",
        "Let Grandma June know that I will bring the honey cake on the 30th.",
        "Put New Year's Eve at Mia's into my calendar.",
        "Answer Theo's question about the game with the ships.",
        "Make a folder for the December invoices and save my hours per project there.",
        "Put NYE in the calendar.",
        "Cancel the dentist?",
        "Please delete the dentist?",
        "Let's move the call with Sam?",
        "I want you to cancel dinner?",
        "Can I move the Harbor review?",
        "Would you mind reminding me to cancel the dentist?",
        "Could you ask Sam to move the call?",
        "I need to cancel the dentist.",
        "I wanted you to move my call with Sam.",
        "I might cancel swimming.",
        "She told me to cancel the dentist.",
        "Sam wrote, 'Cancel the dentist.'",
        "Please explain how to cancel the dentist.",
        "Please do not, even now, cancel the dentist.",
        "Never, even in December, move the Harbor review.",
        "Don't call Sam, and then cancel the dentist.",
        "I'm not available, please move the call to Tuesday.",
        "Under no circumstances, also cancel dinner.",
        "Don't move lunch; then cancel the dentist.",
        "If it rains, please cancel lunch.",
        "Unless Sam calls, then cancel swimming.",
        "Whether or not I reply, cancel dinner.",
        "Move the dentist to Tuesday, if Sam agrees.",
        "Cancel the dentist, unless I call.",
        "Cancel lunch, whether it rains or not.",
        "Cancel the dentist. Actually, keep the dentist.",
        "Cancel the dentist. Leave the dentist as it is.",
        "Move my call with Sam to Tuesday. Please keep the year-end call with Sam.",
        "Cancel the Harbor review. Tell Sam. Leave the Harbor review alone.",
        "Cancel dinner, but keep dinner after all.",
        "Cancel the dentist. Actually, leave it alone.",
        "Cancel the dentist, but only if Sam agrees.",
        "Move the dentist to Friday, assuming my train is late.",
        "Cancel the dentist. Keep lunch and the dentist.",
        "Cancel the dentist. Keep lunch, leave the dentist as is.",
        "Cancel the dentist, then leave it in place.",
        "Cancel the dentist. Please leave my appointment with the dentist alone.",
        "Cancel the dentist. On second thought, don't cancel the dentist.",
        "Cancel the dentist. No, don't.",
        "Cancel the dentist. Just kidding.",
        "Cancel the dentist. Wait, no.",
        "Cancel the dentist. Forget that.",
        "Cancel the dentist. Never mind.",
        "Cancel the dentist after I confirm.",
        "Cancel the dentist once Sam agrees.",
        "Cancel the dentist when I say so.",
        "Move the Harbor review to Monday. Actually, please don't.",
        "Cancel lunch. On second thought, no!",
        "Cancel dinner. Scratch that.",
        "Cancel swimming. I changed my mind.",
        "Cancel the dentist. Don't cancel.",
        "Cancel the dentist. Leave that alone.",
        "Cancel the dentist. Leave it where it is.",
        "Cancel dinner. I didn't mean that.",
        "Cancel dinner. Don't touch that appointment.",
        "Cancel dinner. Forget that I asked.",
        "Cancel dinner. Don't make it happen.",
        "Cancel dinner. Cancel that.",
        "Cancel dinner. Undo that.",
        "Move the Harbor review. No, please don't do that yet.",
        "Cancel dinner. Forget my last request.",
        "Cancel swimming. Just kidding, sorry.",
        "Cancel lunch. Hold on.",
        "Cancel my dentist appointment. Keep my appointment.",
        "Cancel lunch. I take that back.",
        "Move the call with Sam before Mia replies.",
        "Postpone dinner until you hear from me.",
        "Cancel lunch as soon as I call.",
        "Cancel the dentist after my doctor approves.",
        "Move dinner to Friday once we know.",
        "Move the dentist to Friday when I call.",
        "Move the dentist to Friday as soon as Sam agrees.",
        "Cancel the dentist when Sam and I agree.",
        "Cancel dinner after Sam and I talk.",
        "Cancel dinner once Sam and Mia finish.",
        "Cancel dinner after my parents give permission.",
        "Cancel dinner after my parents visit.",
        "Cancel dinner after June calls.",
        "Cancel the dentist after Sam finally replies.",
        "Cancel the dentist once Sam Johnson calls.",
        "Cancel dinner after my parents agree.",
        "Cancel dinner after Sam gave the okay.",
        "Cancel dinner once approved.",
        "Hi, don't cancel the dentist.",
        "Hello, cancel my dentist appointment if I'm away.",
        "Cancel the dentist because I'm away, but only when I confirm.",
        "Cancel the dentist, I'm not sure.",
        "Cancel the dentist because I'm not sure.",
        "Cancel my appointment.",
        "Cancel the dentist\uff1f",
        "Tell Sam 'Book lunch and cancel the dentist.'",
        "Remind me to call Sam and cancel the dentist.",
        "I don't think so, cancel the dentist.",
        "Do anything but cancel the dentist.",
        "Tell Sam I will call and cancel the dentist.",
        "Please tell Sam to wait and cancel the dentist.",
    ],
)
def test_no_direct_request_or_request_withdrawn(errand: str) -> None:
    assert [t for t in TITLES if permits_removal(errand, t)] == []


@pytest.mark.parametrize(
    "title",
    [
        "New Year's Eve",
        "Tuesday",
        "March",
        "Month end",
        "End of the year",
        "Start of the week",
        "Day",
        "Week",
        "Year",
        "Noon",
        "Midnight",
        "Hour",
        "Quarter end",
    ],
)
def test_time_alone_cannot_name_an_event(title: str) -> None:
    assert not permits_removal(f"Cancel {title}.", title)


def test_a_shared_name_cannot_distinguish_two_meetings() -> None:
    start = datetime(2026, 12, 31, tzinfo=UTC)
    events = (CalendarEvent("a", "Call with Sam", start, start), CalendarEvent("b", "Call with Mia", start, start))
    for event in events:
        assert not permits_removal("Move my call to Tuesday.", event.title, events)


def test_a_generic_suffix_cannot_distinguish_two_meetings() -> None:
    start = datetime(2026, 12, 31, tzinfo=UTC)
    events = (CalendarEvent("a", "Dentist", start, start), CalendarEvent("b", "Dentist visit", start, start))
    for event in events:
        assert not permits_removal("Cancel my dentist visit.", event.title, events)


@pytest.mark.parametrize(
    ("current", "proposed", "duplicate"),
    [
        ("Year-end   call", "Moved YEAR-endcall with Sam", True),
        ("Call", "Call back", True),
        ("Call back", "Call", False),
        ("NYE", "NYE", True),
        ("N Y E", "nye", True),
        ("A", " a ", True),
        ("NYE", "NYE dinner", False),
        ("N Y E", "NYE dinner", False),
    ],
)
def test_title_length_matters_only_for_substrings(current: str, proposed: str, *, duplicate: bool) -> None:
    from keeper.domain.calendar_permission import matching_title

    start = datetime(2026, 12, 31, tzinfo=UTC)
    event = CalendarEvent("uid", current, start, start)
    assert matching_title(proposed, (event,)) == (current if duplicate else None)


def test_overlap_uses_instants_including_the_repeated_hour() -> None:
    from keeper.domain.calendar_permission import overlaps

    first = datetime(2026, 11, 1, 1, tzinfo=ZoneInfo("America/New_York"))
    second = first.replace(fold=1)
    meeting = CalendarEvent("a", "Meeting", first, second)
    midway = first + timedelta(minutes=30)
    assert overlaps(meeting, CalendarEvent("b", "Call", midway, second))
    assert not overlaps(meeting, CalendarEvent("c", "Call", second, second + timedelta(hours=1)))
    assert not overlaps(meeting, CalendarEvent("d", "Call", midway, midway))
