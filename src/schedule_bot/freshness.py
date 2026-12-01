"""Explain source verification separately from the date of a saved lesson."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from schedule_bot.async_repository import repository_async


def sync_timestamp(value: object) -> datetime | None:
    if not value:
        return None
    checked = datetime.fromisoformat(str(value))
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=timezone.utc)
    return checked


def schedule_freshness_status(
    checked: datetime | None,
    *,
    check_failed: bool,
    stale_after_minutes: int,
    now: datetime | None = None,
) -> Literal["fresh", "stale", "unknown"]:
    if checked is None:
        return "unknown"
    clock = now or datetime.now(timezone.utc)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=timezone.utc)
    stale = clock - checked > timedelta(minutes=stale_after_minutes)
    return "stale" if check_failed or stale else "fresh"


def freshness_notice(state: dict[str, object], *, timezone_name: str = "Europe/Moscow", stale_after_minutes: int = 120, now: datetime | None = None, show_success: bool = True) -> str:
    checked = sync_timestamp(state.get("last_accepted_at"))
    if checked is None:
        return "⚠️ Актуальность сохранённого расписания ещё не подтверждена."
    stamp = checked.astimezone(ZoneInfo(timezone_name)).strftime("%d.%m.%Y %H:%M")
    if schedule_freshness_status(
        checked, check_failed=bool(state.get("last_error_code")),
        stale_after_minutes=stale_after_minutes, now=now,
    ) == "stale":
        return f"⚠️ Сохранённое расписание может быть устаревшим.\nПоследняя успешная проверка: {stamp}."
    return f"ℹ️ Последняя успешная проверка: {stamp}." if show_success else ""


async def with_freshness(text: str, repository, settings=None) -> str:
    state = await repository_async(repository).schedule_freshness()
    notice = freshness_notice(
        state, timezone_name=getattr(settings, "timezone", "Europe/Moscow"),
        stale_after_minutes=getattr(settings, "schedule_stale_after_minutes", 120),
        show_success=False,
    )
    return text + "\n\n" + notice if notice else text
