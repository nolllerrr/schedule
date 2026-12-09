"""Read the active publication snapshot for public schedule clients."""

from __future__ import annotations

import sqlite3
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Literal
from zoneinfo import ZoneInfo

from schedule_bot.domain import Lesson
from schedule_bot.freshness import schedule_freshness_status, sync_timestamp
from schedule_bot.repository import ScheduleRepository
from schedule_bot.schedule_selection import current_and_next_lessons


class ScheduleDataUnavailable(RuntimeError):
    """The active database could not be read."""


class GroupNotFound(LookupError):
    """The requested group is absent from the active publications."""


DayStatus = Literal["available", "no_lessons", "not_published"]
SourceStatus = Literal["available", "unavailable", "unknown"]
_Revision = tuple[int | None, str | None]


@dataclass(frozen=True, slots=True)
class Freshness:
    last_updated_at: datetime | None
    status: Literal["fresh", "stale", "unknown"]
    source_status: SourceStatus


@dataclass(frozen=True, slots=True)
class GroupsData:
    groups: tuple[str, ...]
    freshness: Freshness


@dataclass(frozen=True, slots=True)
class DayData:
    group: str
    date: date
    status: DayStatus
    lessons: tuple[Lesson, ...]
    freshness: Freshness


@dataclass(frozen=True, slots=True)
class WeekData:
    group: str
    days: tuple[DayData, ...]
    freshness: Freshness


@dataclass(frozen=True, slots=True)
class NextData:
    group: str
    day: DayData
    current: Lesson | None
    next: Lesson | None
    searched_through: date

    @property
    def freshness(self) -> Freshness:
        return self.day.freshness


@dataclass(frozen=True, slots=True)
class _ScheduleRange:
    lessons: tuple[Lesson, ...]
    covered_days: frozenset[date]

    def day(self, group: str, day: date, freshness: Freshness) -> DayData:
        lessons = tuple(lesson for lesson in self.lessons if lesson.lesson_date == day)
        status: DayStatus = "available" if lessons else (
            "no_lessons" if day in self.covered_days else "not_published"
        )
        return DayData(group, day, status, lessons, freshness)


_NETWORK_FAILURES = frozenset({
    "timeout", "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout",
    "ConnectError", "ReadError", "WriteError", "CloseError", "RemoteProtocolError",
    "ProxyError",
})


def _source_status(sync: sqlite3.Row) -> SourceStatus:
    error = sync["last_error_code"] or ""
    source_failed = error in _NETWORK_FAILURES or error.startswith("http_")
    attempted = sync_timestamp(sync["last_checked_at"])
    fetched = sync_timestamp(sync["last_fetch_at"])
    if source_failed and (attempted is None or fetched is None or fetched < attempted):
        return "unavailable"
    return "available" if fetched or sync["last_accepted_at"] else "unknown"


class ScheduleApiData:
    """Read approved data in a single WAL transaction without migrations or writes."""

    def __init__(
        self,
        database_path: str | Path,
        *,
        timezone_name: str,
        stale_after_minutes: int,
        clock: Callable[[], datetime] | None = None,
        lookup_days: int = 60,
        db_timeout_seconds: float = 1.0,
    ) -> None:
        self._database_uri = Path(database_path).resolve().as_uri() + "?mode=ro"
        self.timezone = ZoneInfo(timezone_name)
        self._stale_after_minutes = stale_after_minutes
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lookup_days = lookup_days
        self._db_timeout_seconds = db_timeout_seconds
        self._cache_lock = Lock()
        self._groups_cache: tuple[_Revision, tuple[str, ...]] | None = None
        self._range_cache: OrderedDict[tuple[_Revision, str, date, date], _ScheduleRange] = OrderedDict()

    @contextmanager
    def _snapshot(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(
                self._database_uri, uri=True, timeout=self._db_timeout_seconds,
            )) as connection:
                deadline = monotonic() + self._db_timeout_seconds
                connection.set_progress_handler(lambda: monotonic() >= deadline, 1_000)
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only = ON")
                connection.execute("BEGIN")
                if connection.execute("PRAGMA user_version").fetchone()[0] != ScheduleRepository.SCHEMA_VERSION:
                    raise ScheduleDataUnavailable("Schedule storage is unavailable")
                yield connection
        except (OSError, sqlite3.Error, ValueError) as error:
            raise ScheduleDataUnavailable("Schedule storage is unavailable") from error

    def _now(self) -> datetime:
        instant = self._clock()
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        return instant.astimezone(self.timezone)

    def _state(self, connection: sqlite3.Connection, now: datetime) -> tuple[_Revision, Freshness]:
        row = connection.execute(
            """
            SELECT i.id, i.sha256, i.imported_at, s.last_accepted_at,
                   s.last_checked_at, s.last_fetch_at, s.last_error_code
            FROM sync_status AS s
            LEFT JOIN imports AS i ON i.id = (
                SELECT MAX(effective_import_id) FROM active_schedule_dates
            )
            WHERE s.id = 1
            """
        ).fetchone()
        if row is None:
            raise ScheduleDataUnavailable("Schedule storage is unavailable")
        imported_at = sync_timestamp(row["imported_at"])
        accepted_at = sync_timestamp(row["last_accepted_at"])
        checked = max((value for value in (imported_at, accepted_at) if value), default=None)
        updated_at = checked.astimezone(timezone.utc) if checked else None
        freshness = schedule_freshness_status(
            updated_at, check_failed=bool(row["last_error_code"]),
            stale_after_minutes=self._stale_after_minutes, now=now,
        )
        return (row["id"], row["sha256"]), Freshness(updated_at, freshness, _source_status(row))

    def _groups(self, connection: sqlite3.Connection, revision: _Revision) -> tuple[str, ...]:
        with self._cache_lock:
            cached = self._groups_cache
        if cached is not None and cached[0] == revision:
            return cached[1]

        rows = connection.execute(
            """
            SELECT group_name FROM lessons WHERE is_current = 1
            UNION
            SELECT g.value AS group_name
            FROM active_schedule_dates AS d
            JOIN imports AS i ON i.id = d.effective_import_id
            JOIN json_each(json_extract(i.coverage_json, '$."' || d.lesson_date || '"')) AS g
            ORDER BY group_name
            """
        )
        groups = tuple(row["group_name"] for row in rows)
        with self._cache_lock:
            self._groups_cache = revision, groups
        return groups

    def _schedule_range(
        self, connection: sqlite3.Connection, revision: _Revision,
        group: str, start: date, end: date,
    ) -> _ScheduleRange:
        if group not in self._groups(connection, revision):
            raise GroupNotFound
        cache_key = (revision, group, start, end)
        with self._cache_lock:
            cached = self._range_cache.get(cache_key)
            if cached is not None:
                self._range_cache.move_to_end(cache_key)
                return cached

        rows = connection.execute(
            """
            SELECT lesson_date, group_name, position, lesson_label, lesson_number,
                   start_time, end_time, subject, teacher, room, subgroup,
                   '{}' AS raw_json, segments_json
            FROM lessons
            WHERE is_current = 1 AND lesson_date BETWEEN ? AND ? AND group_name = ?
            ORDER BY lesson_date, position
            """,
            (start.isoformat(), end.isoformat(), group),
        )
        lessons = tuple(ScheduleRepository._row_to_lesson(row) for row in rows)
        rows = connection.execute(
            """
            SELECT d.lesson_date
            FROM active_schedule_dates AS d
            JOIN imports AS i ON i.id = d.effective_import_id
            WHERE d.lesson_date BETWEEN ? AND ?
              AND (
                EXISTS (SELECT 1 FROM json_each(i.empty_dates_json) WHERE value = d.lesson_date)
                OR (
                    EXISTS (
                        SELECT 1 FROM lessons AS l
                        WHERE l.is_current = 1 AND l.lesson_date = d.lesson_date
                    )
                    AND EXISTS (
                        SELECT 1
                        FROM json_each(json_extract(i.coverage_json, '$."' || d.lesson_date || '"'))
                        WHERE value = ?
                    )
                )
              )
            """,
            (start.isoformat(), end.isoformat(), group),
        )
        covered_days = frozenset(date.fromisoformat(row["lesson_date"]) for row in rows)
        result = _ScheduleRange(lessons, covered_days)
        if len(lessons) <= 512:
            with self._cache_lock:
                self._range_cache[cache_key] = result
                self._range_cache.move_to_end(cache_key)
                if len(self._range_cache) > 32:
                    self._range_cache.popitem(last=False)
        return result

    def groups(self) -> GroupsData:
        with self._snapshot() as connection:
            revision, freshness = self._state(connection, self._now())
            return GroupsData(self._groups(connection, revision), freshness)

    def day(self, group: str, day: date | Literal["today", "tomorrow"]) -> DayData:
        now = self._now()
        if day == "today":
            day = now.date()
        elif day == "tomorrow":
            day = now.date() + timedelta(days=1)
        with self._snapshot() as connection:
            revision, freshness = self._state(connection, now)
            return self._schedule_range(connection, revision, group, day, day).day(group, day, freshness)

    def week(self, group: str) -> WeekData:
        now = self._now()
        start = now.date() - timedelta(days=now.weekday())
        end = start + timedelta(days=6)
        with self._snapshot() as connection:
            revision, freshness = self._state(connection, now)
            schedule = self._schedule_range(connection, revision, group, start, end)
        days = tuple(schedule.day(group, start + timedelta(days=i), freshness) for i in range(7))
        return WeekData(group, days, freshness)

    def next(self, group: str) -> NextData:
        now = self._now()
        today = now.date()
        end = today + timedelta(days=self._lookup_days)
        with self._snapshot() as connection:
            revision, freshness = self._state(connection, now)
            schedule = self._schedule_range(connection, revision, group, today, end)
        current, upcoming = current_and_next_lessons(schedule.lessons, now=now)
        return NextData(group, schedule.day(group, today, freshness), current, upcoming, end)

    def ready(self) -> None:
        with self._snapshot() as connection:
            self._state(connection, self._now())
            connection.execute("SELECT lesson_date, segments_json FROM lessons LIMIT 1").fetchone()
