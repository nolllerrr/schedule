"""Select the study day relevant at the supplied local time."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, time, timezone, tzinfo
from typing import Literal

from schedule_bot.domain import Lesson
from schedule_bot.repository import ScheduleRepository


def current_schedule(
    repository: ScheduleRepository,
    *,
    role: Literal["student", "teacher"],
    target: str,
    now: datetime,
) -> tuple[date, list[Lesson]] | None:
    """Keep today until all lessons end, then select the next published study day.

    ``now`` must be in the bot's local timezone. Unknown end times keep today's
    schedule relevant until midnight rather than switching prematurely.
    """
    today = now.date()
    lessons = repository.lessons_for(role=role, target=target, lesson_date=today)
    if lessons and not _all_lessons_finished(lessons, now):
        return today, lessons

    for lesson_date in repository.published_dates():
        if lesson_date <= today:
            continue
        lessons = repository.lessons_for(
            role=role, target=target, lesson_date=lesson_date
        )
        if lessons:
            return lesson_date, lessons
    return None


def _all_lessons_finished(lessons: list[Lesson], now: datetime) -> bool:
    end_times: list[time] = []
    for lesson in lessons:
        end = _lesson_clock_time(lesson.end_time)
        if end is None:
            return False
        end_times.append(end)
    return bool(end_times) and now.time().replace(tzinfo=None) >= max(end_times)


def _lesson_clock_time(value: str | None) -> time | None:
    if not value:
        return None
    try:
        parsed = time.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is None else None


def _local_lesson_time(day: date, value: str | None, zone: tzinfo) -> datetime | None:
    clock_time = _lesson_clock_time(value)
    if clock_time is None:
        return None
    local = datetime.combine(day, clock_time, zone)
    # A workbook provides no offset to resolve a skipped or repeated wall time.
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        return None
    return local


def lesson_times(lesson: Lesson, zone: tzinfo) -> tuple[datetime | None, datetime | None]:
    return (
        _local_lesson_time(lesson.lesson_date, lesson.start_time, zone),
        _local_lesson_time(lesson.lesson_date, lesson.end_time, zone),
    )


def current_and_next_lessons(
    lessons: Iterable[Lesson], *, now: datetime,
) -> tuple[Lesson | None, Lesson | None]:
    """Find current and future slots by recorded times in the school timezone."""
    zone = now.tzinfo
    if zone is None:
        raise ValueError("A timezone-aware clock is required")
    instant = now.astimezone(timezone.utc)
    current: Lesson | None = None
    current_key: tuple[datetime, int] | None = None
    upcoming: Lesson | None = None
    upcoming_key: tuple[datetime, int] | None = None
    for lesson in lessons:
        start, end = lesson_times(lesson, zone)
        if start is None:
            continue
        key = (start.astimezone(timezone.utc), lesson.position)
        if key[0] > instant:
            if upcoming_key is None or key < upcoming_key:
                upcoming, upcoming_key = lesson, key
        elif end is not None and instant < end.astimezone(timezone.utc):
            if current_key is None or key < current_key:
                current, current_key = lesson, key
    return current, upcoming
