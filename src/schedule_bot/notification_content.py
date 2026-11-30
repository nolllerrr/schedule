"""Build delivery text from the import snapshot, without database or API calls."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Iterator

from schedule_bot.domain import Lesson, ScheduleChange
from schedule_bot.message_utils import split_message
from schedule_bot.presentation import format_changes, format_schedule


MAX_DAY_LESSONS = 16


def _lesson_snapshot(lesson: Lesson | None) -> dict | None:
    if lesson is None:
        return None
    return {key: value for key, value in lesson.to_dict().items() if key != "raw_data"}


def _profile_day(
    lessons: Sequence[Lesson], *, role: str, target: str, lesson_date: date,
) -> list[Lesson]:
    day_lessons = []
    for lesson in lessons:
        if lesson.lesson_date != lesson_date:
            continue
        if role == "student":
            if lesson.group_name == target:
                day_lessons.append(lesson)
        elif (projected := lesson.for_teacher(target)) is not None:
            day_lessons.append(projected)
    return day_lessons


def notification_deliveries(
    changes: tuple[ScheduleChange, ...],
    *,
    role: str,
    target: str,
    new_dates: tuple[date, ...],
    lessons: tuple[Lesson, ...],
    old_lessons: Sequence[Lesson] | None = None,
) -> Iterator[dict]:
    for lesson_date in sorted({change.lesson_date for change in changes}):
        day_changes = tuple(
            change for change in changes if change.lesson_date == lesson_date
        )
        profile = dict(role=role, target=target, lesson_date=lesson_date)
        payload = {"role": role, "target": target, "date": lesson_date.isoformat()}
        media_content = {}
        if lesson_date in new_dates:
            day_lessons = _profile_day(lessons, **profile)
            text = "<b>Опубликовано новое расписание</b>\n\n" + format_schedule(day_lessons, **profile)
            if day_lessons:
                media_content["lessons"] = [_lesson_snapshot(lesson) for lesson in day_lessons]
        else:
            text = format_changes(day_changes)
            payload["kind"] = "changes"
            if old_lessons is not None:
                before_day = _profile_day(old_lessons, **profile)
                after_day = _profile_day(lessons, **profile)
                before_text = format_schedule(before_day, **profile) if before_day else "Занятий нет."
                after_text = format_schedule(after_day, **profile) if after_day else "Занятий нет."
                text += f"\n\n<b>Было</b>\n{before_text}\n\n<b>Стало</b>\n{after_text}"
                if max(len(before_day), len(after_day)) <= MAX_DAY_LESSONS:
                    media_content["before_lessons"] = [_lesson_snapshot(lesson) for lesson in before_day]
                    media_content["after_lessons"] = [_lesson_snapshot(lesson) for lesson in after_day]
            if old_lessons is None or media_content:
                media_content["changes"] = [
                    {"kind": change.kind, "before": _lesson_snapshot(change.before),
                     "after": _lesson_snapshot(change.after)}
                    for change in day_changes
                ]
        chunks = split_message(text)
        has_media_metadata = bool(media_content) or payload.get("kind") == "changes"
        for index, chunk in enumerate(chunks):
            media = None
            if has_media_metadata:
                render = index == 0 and bool(media_content)
                media = dict(payload, render=render, last=index == len(chunks) - 1)
                if render:
                    media.update(media_content, following_chunks=len(chunks) - 1)
            yield {"text": chunk, "card_payload": media}


def notification_chunks(changes, *, role, target, new_dates, lessons, old_lessons=None) -> Iterator[str]:
    for item in notification_deliveries(
        changes, role=role, target=target, new_dates=new_dates, lessons=lessons, old_lessons=old_lessons,
    ):
        yield item["text"]
