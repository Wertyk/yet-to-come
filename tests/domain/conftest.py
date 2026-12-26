from datetime import UTC, datetime, timedelta

import pytest
from keeper.domain.world import Attachment, CalendarEvent, Message, PrivateText, StoredFile, World


@pytest.fixture
def world() -> World:
    now = datetime(2026, 12, 28, 9, tzinfo=UTC)
    owner = "owner@home.example"
    return World(
        owner=owner,
        now=now,
        messages=(
            Message(
                "letter",
                "conversation",
                "sam@work.example",
                (owner, "copy@work.example"),
                "Ask Desk@Work.Example.",
                "Archive@Work.Example has the originals.",
                now - timedelta(days=1),
                (
                    Attachment("one", "report.pdf", "application/pdf", "a" * 40, 100),
                    Attachment("two", "report.pdf", "application/pdf", "b" * 40, 200),
                ),
            ),
            Message("note", "note", owner, ("sam@work.example",), "Received", "Thank you.", now),
        ),
        files=(
            StoredFile("stored", "Inbox/report.pdf", "a" * 40, 100),
            StoredFile("diary", "Private/diary.txt", "c" * 40, 6),
        ),
        folders=("Inbox", "Private"),
        events=(
            CalendarEvent("lunch", "Team lunch", now, now + timedelta(hours=1)),
            CalendarEvent("dinner", "Dinner", now + timedelta(hours=9), now + timedelta(hours=10)),
        ),
        contacts=frozenset({"mia@family.example"}),
        private=(PrivateText("Private/diary.txt", "c" * 40, "Diary."),),
    )
