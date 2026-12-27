import asyncio
import fcntl
import logging
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import BinaryIO, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite
from pydantic import BaseModel, ConfigDict, TypeAdapter
from ytc_contract.messages import Ghost

from keeper.application.errors import UNREAD_WORLD, Busy, ChapterNameTaken, DailyLimit, FutureClosed, run_reference
from keeper.application.ports import Baseline, Clock, Commit, Future, Run, RunResult, Step
from keeper.domain.choices import Choice, choice_from_future
from keeper.domain.effects import Effect, UpdateCalendar
from keeper.domain.prophecy import Outcome, label_of
from keeper.domain.text import RUN_LINK
from keeper.domain.world import CalendarEvent

# aiosqlite logs bound parameters on its worker thread, outside the request context.
logging.getLogger("aiosqlite").addFilter(lambda record: not RUN_LINK.search(record.getMessage()))

_VERSION = 7
_DREAMING = """
    SELECT id FROM runs WHERE status='dreaming'
    UNION ALL SELECT run_id FROM visitors WHERE status='working'
"""
_SCHEMA = (
    """CREATE TABLE runs (
        id TEXT PRIMARY KEY NOT NULL, errand TEXT NOT NULL, started_day TEXT NOT NULL, choice_day TEXT,
        status TEXT NOT NULL CHECK (status IN ('dreaming','ready','failed')),
        phase TEXT CHECK (phase IN ('claimed','writing','verifying','verified','unreadable')),
        commit_json TEXT, calendar_source BLOB
    )""",
    """CREATE TABLE futures (
        run_id TEXT NOT NULL REFERENCES runs(id), ghost TEXT NOT NULL, data TEXT NOT NULL,
        PRIMARY KEY (run_id, ghost)
    )""",
    "CREATE UNIQUE INDEX one_dream ON runs(status) WHERE status = 'dreaming'",
    "CREATE UNIQUE INDEX one_execution ON runs((1)) WHERE phase IN ('claimed','writing','verifying')",
    "CREATE INDEX starts_per_day ON runs(started_day)",
    "CREATE INDEX choices_per_day ON runs(choice_day)",
)

type _ZonePair = tuple[str, str]


def _zone(moment: datetime) -> str:
    return moment.tzinfo.key if isinstance(moment.tzinfo, ZoneInfo) else moment.tzname() or ""


def _zones(events: tuple[CalendarEvent, ...]) -> tuple[_ZonePair, ...]:
    return tuple((_zone(e.start), _zone(e.end)) for e in events)


def _zoned(moment: datetime, name: str) -> datetime:
    offset = moment.utcoffset()
    if offset is None:
        raise ValueError("A stored calendar time needs an offset.")
    if not name:
        return moment
    try:
        zone = ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return moment.astimezone(timezone(offset, name))
    return moment.astimezone(zone)


class _SavedFuture(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, ser_json_bytes="base64", val_json_bytes="base64")
    future: Future
    # JSON timestamps carry offsets. Keep the calendar's named zones so a resumed write can render TZID.
    seed_zones: tuple[_ZonePair, ...]
    added_zones: dict[str, tuple[_ZonePair, ...]]

    @classmethod
    def capture(cls, future: Future) -> Self:
        return cls(
            future=future,
            seed_zones=_zones(future.seed_events),
            added_zones={e.id: _zones(e.added) for e in future.effects if isinstance(e, UpdateCalendar)},
        )

    def restore(self) -> Future:
        def restore_events(
            events: tuple[CalendarEvent, ...], zones: tuple[_ZonePair, ...]
        ) -> tuple[CalendarEvent, ...]:
            return tuple(
                replace(e, start=_zoned(e.start, start), end=_zoned(e.end, end))
                for e, (start, end) in zip(events, zones, strict=True)
            )

        def restore_effect(effect: Effect) -> Effect:
            if isinstance(effect, UpdateCalendar):
                return replace(effect, added=restore_events(effect.added, self.added_zones[effect.id]))
            return effect

        selected = {e.id for e in self.future.executable}
        if tuple(e for e in self.future.effects if e.id in selected) != self.future.executable:
            raise ValueError("Executable effects must be an ordered subset of the journal.")
        effects = tuple(restore_effect(e) for e in self.future.effects)
        return replace(
            self.future,
            seed_events=restore_events(self.future.seed_events, self.seed_zones),
            effects=effects,
            executable=tuple(e for e in effects if e.id in selected),
        )


_FUTURE = TypeAdapter(_SavedFuture)
_COMMIT = TypeAdapter(Commit)
_RUN = TypeAdapter(Run)


class _PrivateText(str):
    """aiosqlite includes the repr of bound parameters in debug logs."""

    def __repr__(self) -> str:
        return "<private>"


def _saved(future: Future) -> _PrivateText:
    return _PrivateText(_FUTURE.dump_json(_SavedFuture.capture(future)).decode())


async def _row(db: aiosqlite.Connection, sql: str, *args: object) -> sqlite3.Row | None:
    async with db.execute(sql, args) as cursor:
        return await cursor.fetchone()


def _commit(data: str, run_id: str) -> Commit:
    try:
        return _COMMIT.validate_json(data, strict=True, extra="forbid")
    except ValueError:
        raise ValueError(f"Invalid commit stored for run {run_reference(run_id)}.") from None


class DatabaseOwned(Busy):
    pass


class RunRepository:
    def __init__(
        self,
        path: str | Path,
        clock: Clock,
        daily_runs: int = 40,
        daily_choices: int = 10,
        starts_per_visitor: int = 8,
        choices_per_visitor: int = 4,
    ) -> None:
        self._path = path
        self._clock = clock
        self.daily_runs = daily_runs
        self.daily_choices = daily_choices
        self.starts_per_visitor = starts_per_visitor
        self.choices_per_visitor = choices_per_visitor
        self._owner: BinaryIO | None = None
        self._lock = asyncio.Lock()
        self._db: aiosqlite.Connection | None = None

    async def __aenter__(self) -> Self:
        async with self._lock:
            await self._connection()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        async with self._lock:
            if self._db is not None:
                await self._db.close()
                self._db = None
            self._unlock()

    def _unlock(self) -> None:
        if self._owner is not None:
            self._owner.close()
            self._owner = None

    def _lock_database(self) -> None:
        if self._path == ":memory:":
            return
        lock = Path(str(Path(self._path).resolve()) + ".lock").open("ab")  # noqa: SIM115 - held until aclose
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            raise DatabaseOwned("Another keeper already owns this database.") from None
        self._owner = lock

    async def _connection(self) -> aiosqlite.Connection:
        if self._db is not None:
            return self._db
        self._lock_database()
        db = None
        try:
            db = await aiosqlite.connect(self._path, isolation_level=None)
            db.row_factory = sqlite3.Row
            version = await self._version(db)
            await db.execute_fetchall("PRAGMA journal_mode=WAL")
            # A process-local salt makes yesterday's and a prior process's hashes useless.
            await db.execute("PRAGMA temp_store=MEMORY")
            await db.execute("""CREATE TEMP TABLE visits (
                day TEXT NOT NULL, visitor BLOB NOT NULL, kind TEXT NOT NULL, reservation TEXT
            )""")
            await db.execute("PRAGMA foreign_keys=OFF")
            await db.execute("BEGIN IMMEDIATE")
            if version == 0:
                for statement in _SCHEMA:
                    await db.execute(statement)
            elif version in (1, 2):
                # Rebuild the parent table to widen the phase constraint; preserve the futures' foreign key.
                await db.execute(_SCHEMA[0].replace("CREATE TABLE runs", "CREATE TABLE migrated"))
                await db.execute(
                    "INSERT INTO migrated SELECT *, NULL FROM runs"
                    if version == 1
                    else "INSERT INTO migrated SELECT * FROM runs"
                )
                await db.execute("DROP TABLE runs")
                await db.execute("ALTER TABLE migrated RENAME TO runs")
                for statement in _SCHEMA[2:]:
                    await db.execute(statement)
            if version < 4:
                await db.execute("ALTER TABLE runs ADD COLUMN choice_notice TEXT")
            if version < 5:
                await db.execute(
                    """CREATE TABLE IF NOT EXISTS visitors (
                        run_id TEXT PRIMARY KEY NOT NULL REFERENCES runs(id),
                        letter TEXT NOT NULL, believer_day TEXT,
                        status TEXT CHECK (status IN ('working','finished','failed')), data TEXT
                    )"""
                )
                await db.execute("CREATE INDEX IF NOT EXISTS believers_per_day ON visitors(believer_day)")
            await db.execute("""CREATE TABLE IF NOT EXISTS chapters (
                run_id TEXT PRIMARY KEY NOT NULL REFERENCES runs(id),
                day TEXT NOT NULL, revision INTEGER NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','written','failed'))
            )""")
            # Older keepers queued visitor runs. Drop their entries before recovery can retry them.
            await db.execute("DELETE FROM chapters WHERE run_id IN (SELECT run_id FROM visitors)")
            if version < 7:
                # The pre-write snapshot remains valid across retries. The old upper bound hid unrelated mail.
                await db.execute("""UPDATE runs SET commit_json=json_remove(commit_json,'$.observation_end')
                    WHERE commit_json IS NOT NULL AND json_type(commit_json,'$.observation_end') IS NOT NULL""")
            await db.execute(f"PRAGMA user_version={_VERSION}")
            await db.execute("CREATE TABLE IF NOT EXISTS choices (run_id TEXT UNIQUE NOT NULL, data TEXT NOT NULL)")
            if version in (1, 2, 3):
                phase = "unreadable" if version == 3 else "writing"
                await db.execute(
                    """DELETE FROM choices WHERE run_id IN (SELECT id FROM runs
                    WHERE phase=? AND json_extract(commit_json,'$.baseline') IS NULL)""",
                    (phase,),
                )
                await db.execute(
                    """UPDATE runs SET phase=NULL, choice_day=NULL, commit_json=NULL, choice_notice=?
                    WHERE phase=? AND json_extract(commit_json,'$.baseline') IS NULL""",
                    (UNREAD_WORLD, phase),
                )
            if version in (1, 2):
                previous = await db.execute_fetchall(
                    "SELECT id FROM runs WHERE phase IN ('writing','verifying','verified') ORDER BY choice_day,rowid"
                )
                for row in previous:
                    run = await self._run(db, row[0])
                    if run is not None:
                        await self._record_choice(db, run)
            await db.commit()
            await db.execute("PRAGMA foreign_keys=ON")
        except BaseException:
            if db is not None:
                await db.close()
            self._unlock()
            raise
        self._db = db
        return db

    @staticmethod
    async def _version(db: aiosqlite.Connection) -> int:
        rows = await db.execute_fetchall("PRAGMA user_version")
        version = int(next(iter(rows))[0])
        if version > _VERSION:
            raise ValueError(f"Database version {version} is newer than supported version {_VERSION}.")
        return version

    @asynccontextmanager
    async def _transaction(self, *, write: bool = True) -> AsyncGenerator[aiosqlite.Connection]:
        async with self._lock:
            db = await self._connection()
            try:
                await db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
                await db.commit()
            except BaseException:
                await db.rollback()
                raise

    async def _run(self, db: aiosqlite.Connection, run_id: str) -> Run | None:
        row = await _row(
            db,
            """SELECT runs.*, v.letter, v.status AS believer_status, v.data AS believer,
                      c.day, c.revision, c.status AS book_status
               FROM runs LEFT JOIN visitors v ON v.run_id=runs.id
               LEFT JOIN chapters c ON c.run_id=runs.id WHERE runs.id=?""",
            run_id,
        )
        if row is None:
            return None
        rows = await db.execute_fetchall("SELECT ghost,data FROM futures WHERE run_id=? ORDER BY rowid", (run_id,))
        try:
            futures = []
            for entry in rows:
                future = _FUTURE.validate_json(entry["data"], strict=True, extra="forbid").restore()
                if future.ghost != entry["ghost"]:
                    raise ValueError("The stored ghost differs.")
                futures.append(future)
            commit = _commit(row["commit_json"], run_id) if row["commit_json"] is not None else None
            if commit and row["calendar_source"] is not None:
                commit = replace(commit, calendar_source=row["calendar_source"])
            if (commit.phase if commit else None) != row["phase"]:
                raise ValueError("The stored phase differs.")
            return _RUN.validate_python(
                {
                    "id": row["id"],
                    "errand": row["errand"],
                    "status": row["status"],
                    "futures": futures,
                    "commit": commit,
                    "choice_notice": row["choice_notice"],
                    "letter": row["letter"],
                    "chapter": {"day": row["day"], "revision": row["revision"], "status": row["book_status"]}
                    if row["day"]
                    else None,
                    "believer_status": row["believer_status"],
                    "believer": _FUTURE.validate_json(row["believer"], strict=True, extra="forbid").restore()
                    if row["believer"] is not None
                    else None,
                }
            )
        except ValueError, KeyError, TypeError:
            raise ValueError(f"Invalid data stored for run {run_reference(run_id)}.") from None

    async def bind_world(self, world: str) -> None:
        async with self._transaction() as db:
            await db.execute(
                "CREATE TABLE IF NOT EXISTS world (id INTEGER PRIMARY KEY CHECK(id=1), name TEXT NOT NULL)"
            )
            await db.execute("INSERT OR IGNORE INTO world VALUES (1,?)", (world,))
            row = await _row(db, "SELECT name FROM world WHERE id=1")
            if row is None or row[0] != world:
                raise ValueError("YTC_DATABASE belongs to another world. Choose that world's database.")

    async def get_run(self, run_id: str) -> Run | None:
        async with self._transaction(write=False) as db:
            return await self._run(db, run_id)

    async def other_mail_labels(self, run_id: str) -> frozenset[str]:
        async with self._transaction(write=False) as db:
            rows = await db.execute_fetchall(
                """SELECT json_extract(e.value,'$.id') FROM runs r
                   JOIN futures f ON f.run_id=r.id AND f.ghost=json_extract(r.commit_json,'$.ghost')
                   JOIN json_each(f.data,'$.future.executable') e
                   WHERE r.id<>? AND r.phase IN ('writing','verifying','verified','unreadable')
                   AND json_type(e.value,'$.to')='array'""",
                (run_id,),
            )
            return frozenset(label_of(row[0]) for row in rows)

    async def dreaming_runs(self) -> tuple[str, ...]:
        async with self._transaction(write=False) as db:
            rows = await db.execute_fetchall(_DREAMING)
            return tuple(str(row[0]) for row in rows)

    async def unfinished_commit(self) -> str | None:
        async with self._transaction(write=False) as db:
            row = await _row(db, "SELECT id FROM runs WHERE phase IN ('claimed','writing','verifying')")
            return str(row[0]) if row else None

    def _day(self) -> str:
        return self._clock.now().astimezone(UTC).date().isoformat()

    async def _visit(
        self, db: aiosqlite.Connection, day: str, visitor: bytes | None, reservation: str | None = None
    ) -> None:
        if visitor is None:
            return
        # One row per accepted operation at most, bounded by the two global allowances.
        await db.execute("DELETE FROM visits WHERE day<>?", (day,))
        kind, limit = ("choice", self.choices_per_visitor) if reservation else ("start", self.starts_per_visitor)
        count = await _row(db, "SELECT COUNT(*) FROM visits WHERE visitor=? AND kind=?", visitor, kind)
        if count and count[0] >= limit:
            raise DailyLimit(limit=limit, personal=True)
        await db.execute("INSERT INTO visits VALUES (?,?,?,?)", (day, visitor, kind, reservation))

    async def starts_left(self) -> int:
        async with self._transaction(write=False) as db:
            return await self._remaining(db, self._day())

    async def choices_left(self) -> int:
        async with self._transaction(write=False) as db:
            count = await _row(db, "SELECT COUNT(*) FROM runs WHERE choice_day=?", self._day())
            return max(0, self.daily_choices - (count[0] if count else 0))

    async def _remaining(self, db: aiosqlite.Connection, day: str) -> int:
        count = await _row(
            db,
            """SELECT (SELECT COUNT(*) FROM runs WHERE started_day=?)
                    + (SELECT COUNT(*) FROM visitors WHERE believer_day=?)""",
            day,
            day,
        )
        return max(0, self.daily_runs - (count[0] if count else 0))

    async def _available_day(self, db: aiosqlite.Connection, visitor: bytes | None) -> str:
        if await _row(db, _DREAMING):
            raise Busy("A run is already dreaming.")
        day = self._day()
        if not await self._remaining(db, day):
            raise DailyLimit(limit=self.daily_runs)
        await self._visit(db, day, visitor)
        return day

    async def create_run(
        self, run_id: str, errand: str, letter: str | None = None, visitor: bytes | None = None
    ) -> None:
        async with self._transaction() as db:
            day = await self._available_day(db, visitor)
            # Runs started on different days may still be chosen on the same UTC day.
            if await _row(db, "SELECT 1 FROM runs WHERE substr(id,1,6)=?", run_id[:6]):
                raise ChapterNameTaken
            try:
                await db.execute(
                    "INSERT INTO runs(id,errand,status,started_day) VALUES(?,?,'dreaming',?)",
                    (run_id, _PrivateText(errand), day),
                )
                if letter is not None:
                    await db.execute("INSERT INTO visitors(run_id,letter) VALUES(?,?)", (run_id, _PrivateText(letter)))
            except sqlite3.IntegrityError:
                raise ValueError("A run already has that id.") from None

    async def reserve_believer(self, run_id: str, visitor: bytes | None = None) -> Run:
        async with self._transaction() as db:
            run = await self._run(db, run_id)
            if run is None or not run.can_believe():
                raise FutureClosed("This run cannot send another ghost.")
            day = await self._available_day(db, visitor)
            await db.execute("UPDATE visitors SET believer_day=?,status='working' WHERE run_id=?", (day, run_id))
            return replace(run, believer_status="working")

    async def finish_believer(self, run_id: str, future: Future | None) -> None:
        async with self._transaction() as db:
            await db.execute(
                "UPDATE visitors SET status=?,data=? WHERE run_id=? AND status='working'",
                (future.status if future else "failed", _saved(future) if future else None, run_id),
            )

    async def save_future(self, run_id: str, future: Future) -> None:
        data = _saved(future)
        async with self._transaction() as db:
            await db.execute("INSERT INTO futures(run_id,ghost,data) VALUES(?,?,?)", (run_id, future.ghost, data))

    async def finish_run(self, run_id: str, status: RunResult) -> None:
        async with self._transaction() as db:
            await db.execute("UPDATE runs SET status=? WHERE id=? AND status='dreaming'", (status, run_id))

    async def claim_commit(self, run_id: str, ghost: Ghost, visitor: bytes | None = None) -> bool:
        async with self._transaction() as db:
            run = await self._run(db, run_id)
            if run is None:
                raise FutureClosed("Choose a finished future.")
            if run.commit is not None:
                return False
            if run.believer_status == "working":
                raise FutureClosed("The believer is still out. Choose when it is back.")
            if await _row(db, "SELECT 1 FROM runs WHERE phase IN ('claimed','writing','verifying')"):
                raise Busy("Another commit is unfinished.")
            future = run.future(ghost)
            if run.status != "ready" or future.status != "finished" or future.verdict.closed:
                raise FutureClosed("Choose a finished, open future.")
            day = self._day()
            count = await _row(db, "SELECT COUNT(*) FROM runs WHERE choice_day=?", day)
            if count and count[0] >= self.daily_choices:
                raise DailyLimit(limit=self.daily_choices)
            await self._visit(db, day, visitor, run_id)
            commit = Commit(ghost, tuple(Step(e.id) for e in future.executable), started_at=self._clock.now())
            await db.execute(
                "UPDATE runs SET choice_notice=NULL,choice_day=?,phase='claimed',commit_json=? WHERE id=?",
                (day, _COMMIT.dump_json(commit).decode(), run_id),
            )
            return True

    async def _claimed(self, db: aiosqlite.Connection, run_id: str) -> Commit:
        row = await _row(db, "SELECT commit_json FROM runs WHERE id=?", run_id)
        if row is None or row[0] is None:
            raise FutureClosed("Choose a finished future first.")
        return _commit(row[0], run_id)

    async def _save(self, db: aiosqlite.Connection, run_id: str, commit: Commit) -> None:
        await db.execute(
            "UPDATE runs SET phase=?,commit_json=? WHERE id=?",
            (commit.phase, _PrivateText(_COMMIT.dump_json(commit).decode()), run_id),
        )

    async def release_claim(self, run_id: str, notice: str = UNREAD_WORLD) -> None:
        async with self._transaction() as db:
            await db.execute("DELETE FROM visits WHERE reservation=?", (run_id,))
            await db.execute(
                "UPDATE runs SET choice_notice=?, phase=NULL, choice_day=NULL, commit_json=NULL "
                "WHERE id=? AND phase='claimed'",
                (notice, run_id),
            )

    async def save_baseline(self, run_id: str, baseline: Baseline, calendar_source: bytes | None = None) -> None:
        async with self._transaction() as db:
            commit = await self._claimed(db, run_id)
            if commit.phase == "claimed":
                await db.execute("UPDATE visits SET reservation=NULL WHERE reservation=?", (run_id,))
                await db.execute("UPDATE runs SET calendar_source=? WHERE id=?", (calendar_source, run_id))
                await self._save(db, run_id, replace(commit, baseline=baseline, phase="writing"))
                run = await self._run(db, run_id)
                if run is None:
                    raise FutureClosed("Missing claimed run.")
                await self._record_choice(db, run)

    @staticmethod
    async def _record_choice(db: aiosqlite.Connection, run: Run) -> None:
        choice = choice_from_future(run.future(run.claimed().ghost))
        await db.execute(
            "INSERT OR IGNORE INTO choices(run_id,data) VALUES(?,?)",
            (run.id, TypeAdapter(Choice).dump_json(choice).decode()),
        )

    async def recent_choices(self) -> tuple[Choice, ...]:
        async with self._transaction(write=False) as db:
            rows = await db.execute_fetchall("SELECT data FROM choices ORDER BY rowid DESC LIMIT 10")
            return tuple(
                TypeAdapter(Choice).validate_json(row[0], strict=True, extra="forbid") for row in reversed(list(rows))
            )

    async def pending_books(self) -> tuple[str, ...]:
        async with self._transaction(write=False) as db:
            rows = await db.execute_fetchall("""SELECT c.run_id FROM chapters c JOIN runs r ON r.id=c.run_id
                WHERE c.status!='written' AND r.phase IN ('verified','unreadable')""")
            return tuple(str(row[0]) for row in rows)

    async def finish_book(self, run_id: str, revision: int, *, written: bool) -> None:
        async with self._transaction() as db:
            await db.execute(
                "UPDATE chapters SET status=? WHERE run_id=? AND revision=?",
                ("written" if written else "failed", run_id, revision),
            )

    async def _queue_chapter(self, db: aiosqlite.Connection, run_id: str) -> None:
        # Atomic with releasing the execution slot. Look again revises the same dated chapter.
        await db.execute(
            """INSERT INTO chapters SELECT ?,?,1,'pending'
            WHERE NOT EXISTS (SELECT 1 FROM visitors WHERE run_id=?)
            ON CONFLICT(run_id) DO UPDATE SET revision=revision+1, status='pending'""",
            (run_id, self._day(), run_id),
        )

    async def mark_unreadable(self, run_id: str, *, notice: str | None = None) -> None:
        async with self._transaction() as db:
            commit = await self._claimed(db, run_id)
            if commit.phase in {"verifying", "writing"}:
                await self._save(db, run_id, replace(commit, phase="unreadable"))
                await db.execute("UPDATE runs SET choice_notice=? WHERE id=?", (notice, run_id))
                await self._queue_chapter(db, run_id)

    async def reopen_comparison(self, run_id: str) -> None:
        async with self._transaction() as db:
            commit = await self._claimed(db, run_id)
            if commit.phase != "unreadable" and not (commit.phase == "verifying" and commit.needs_writes()):
                return
            if commit.baseline is None:
                raise FutureClosed("No pre-write snapshot exists for this comparison.")
            if await _row(db, "SELECT 1 FROM runs WHERE id!=? AND phase IN ('claimed','writing','verifying')", run_id):
                raise Busy("Another commit is unfinished.")
            await self._save(db, run_id, replace(commit, phase="writing" if commit.needs_writes() else "verifying"))
            await db.execute("UPDATE runs SET choice_notice=NULL WHERE id=?", (run_id,))

    async def save_step(self, run_id: str, step: Step, expected: Step) -> bool:
        async with self._transaction() as db:
            commit = await self._claimed(db, run_id)
            if commit.phase != "writing" or expected.effect_id != step.effect_id or expected not in commit.steps:
                return False
            steps = tuple(step if s.effect_id == step.effect_id else s for s in commit.steps)
            await self._save(db, run_id, replace(commit, steps=steps))
            return True

    async def finish_writes(self, run_id: str) -> None:
        async with self._transaction() as db:
            commit = await self._claimed(db, run_id)
            if commit.phase == "writing":
                await self._save(db, run_id, replace(commit, phase="verifying"))

    async def save_comparison(self, run_id: str, outcomes: tuple[Outcome, ...] | None) -> bool:
        async with self._transaction() as db:
            commit = await self._claimed(db, run_id)
            if commit.phase == "verified":
                return False
            if commit.phase != "verifying":
                raise Busy("Wait for the commit to finish writing.")
            await self._save(
                db, run_id, replace(commit, phase="verifying" if outcomes is None else "verified", outcomes=outcomes)
            )
            if outcomes is not None:
                await self._queue_chapter(db, run_id)
            return True
