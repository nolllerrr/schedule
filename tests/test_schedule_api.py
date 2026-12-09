from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from pathlib import Path
from threading import Event
from zoneinfo import ZoneInfo

import httpx
import pytest

from schedule_bot.config import ScheduleApiSettings
from schedule_bot.domain import Lesson, LessonSegment, ParsedSchedule
from schedule_bot.publications import PublicationInput
from schedule_bot.repository import ScheduleRepository
from schedule_bot.schedule_api import create_app
from schedule_bot.schedule_selection import current_and_next_lessons, lesson_times


GROUP = "ИС-22"
HEADER_ONLY_GROUP = "ПД-12"
OTHER_GROUP = "Т-21"
FRIDAY = date(2026, 11, 27)
SATURDAY = date(2026, 11, 28)
SUNDAY = date(2026, 11, 29)
MONDAY = date(2026, 11, 30)
TUESDAY = date(2026, 12, 1)
PUBLISHED_AT = datetime(2026, 11, 27, 5, 30, tzinfo=timezone.utc)
PRIVATE_MARKER = "private-value-never-send-550216"
SOURCE_URL = f"https://ptgh.onego.ru/9006/?credentials={PRIVATE_MARKER}"


@dataclass
class Clock:
    now: datetime = datetime(2026, 11, 27, 7, 15, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now


def lesson(
    day: date,
    number: int,
    start: str,
    end: str,
    discipline: str,
    *,
    group: str = GROUP,
) -> Lesson:
    return Lesson(
        lesson_date=day,
        group_name=group,
        position=number,
        lesson_label=f"{number} пара",
        lesson_number=number,
        start_time=start,
        end_time=end,
        subject=discipline,
        teacher="Иванов И.И.",
        room="211",
        raw_data={"A1": PRIVATE_MARKER},
    )


@pytest.fixture
def publication() -> ParsedSchedule:
    split = lesson(FRIDAY, 3, "11:15", "12:00", "Информатика").with_segments((
        LessonSegment("Информатика", "Петрова П.П.", "312", "1"),
        LessonSegment("Программирование", "Сидоров С.С.", None, "2"),
    ))
    class_hour = Lesson(FRIDAY, GROUP, 4, "кл.час", None, None, None, "Классный час")
    return ParsedSchedule(
        source_filename=f"{PRIVATE_MARKER}.xlsx",
        start_date=FRIDAY,
        end_date=TUESDAY,
        dates=(FRIDAY, SATURDAY, MONDAY, TUESDAY),
        lessons=(
            lesson(FRIDAY, 1, "09:20", "10:20", "Математика"),
            split,
            class_hour,
            lesson(MONDAY, 1, "08:10", "09:40", "Физика"),
            lesson(TUESDAY, 1, "09:00", "10:30", "Практика", group=OTHER_GROUP),
        ),
        warnings=(PRIVATE_MARKER,),
        date_groups={
            FRIDAY: (GROUP, HEADER_ONLY_GROUP),
            SATURDAY: (GROUP, HEADER_ONLY_GROUP),
            MONDAY: (GROUP, HEADER_ONLY_GROUP),
            TUESDAY: (OTHER_GROUP,),
        },
        confirmed_empty_dates=(SATURDAY,),
    )


@pytest.fixture
def repository(tmp_path: Path, publication: ParsedSchedule) -> ScheduleRepository:
    repository = ScheduleRepository(tmp_path / "schedule.sqlite3")
    result = repository.reconcile_publications(
        [PublicationInput(SOURCE_URL, PRIVATE_MARKER, publication)],
        approval_reason="Synthetic fixture has different groups on different days",
    )
    # Keep historic fixture metadata independent of the machine clock.
    with closing(sqlite3.connect(repository.database_path)) as connection, connection:
        connection.execute("UPDATE imports SET imported_at = ?", (PUBLISHED_AT.isoformat(),))
        connection.execute(
            "UPDATE sync_status SET last_accepted_at = ?, last_import_id = ? WHERE id = 1",
            (PUBLISHED_AT.isoformat(), result.import_id),
        )
    repository.save_profile(827316023, role="student", target=GROUP)
    repository.save_chat_profile(
        -1009123434911,
        chat_type="supergroup",
        chat_title=PRIVATE_MARKER,
        target=GROUP,
        configured_by=827316023,
    )
    return repository


@pytest.fixture
def settings(repository: ScheduleRepository) -> ScheduleApiSettings:
    return ScheduleApiSettings(database_path=repository.database_path)


def client_for(settings: ScheduleApiSettings, clock: Clock | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(settings, clock=clock or Clock())),
        base_url="http://schedule.test",
    )


@pytest.mark.parametrize("day", [date(2026, 3, 29), date(2026, 10, 25)])
def test_school_clock_leaves_unresolvable_dst_times_unset(day: date) -> None:
    candidate = lesson(day, 1, "02:30", "03:15", "Практика")
    zone = ZoneInfo("Europe/Berlin")
    start, end = lesson_times(candidate, zone)
    assert start is None
    assert end == datetime(day.year, day.month, day.day, 3, 15, tzinfo=zone)
    assert current_and_next_lessons([candidate], now=end) == (None, None)


def test_lesson_selector_orders_by_actual_start_and_preserves_partial_times() -> None:
    zone = ZoneInfo("Europe/Moscow")
    earlier = replace(lesson(FRIDAY, 3, "09:41", "10:25", "Математика"), end_time=None)
    later = lesson(FRIDAY, 1, "11:15", "12:30", "Практика")
    before = datetime(2026, 11, 27, 9, 40, tzinfo=zone)
    after = datetime(2026, 11, 27, 9, 50, tzinfo=zone)

    assert current_and_next_lessons([later, earlier], now=before) == (None, earlier)
    assert current_and_next_lessons([later, earlier], now=after) == (None, later)


def test_api_settings_load_without_a_telegram_bot_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("TIMEZONE", "Asia/Tokyo")
    monkeypatch.setenv("SCHEDULE_STALE_AFTER_MINUTES", "17")
    monkeypatch.setenv("SCHEDULE_API_HOST", "127.0.0.2")
    monkeypatch.setenv("SCHEDULE_API_PORT", "8127")
    monkeypatch.setenv("SCHEDULE_API_RATE_LIMIT", "23")

    settings = ScheduleApiSettings.from_env()
    assert settings == ScheduleApiSettings(
        database_path=tmp_path / "test.db", timezone="Asia/Tokyo", stale_after_minutes=17,
        host="127.0.0.2", port=8127, rate_limit=23,
    )


@pytest.mark.parametrize(("name", "value"), [
    ("TIMEZONE", f"invalid/{PRIVATE_MARKER}"),
    ("SCHEDULE_API_HOST", PRIVATE_MARKER),
    ("SCHEDULE_API_PORT", "65536"),
    ("SCHEDULE_API_PORT", PRIVATE_MARKER),
    ("SCHEDULE_API_RATE_LIMIT", "0"),
    ("SCHEDULE_STALE_AFTER_MINUTES", "10081"),
])
def test_api_settings_reject_invalid_env_without_echoing_values(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str,
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name) as error:
        ScheduleApiSettings.from_env()
    assert PRIVATE_MARKER not in str(error.value)


@pytest.mark.asyncio
async def test_groups_and_day_endpoints_follow_the_public_contract(settings: ScheduleApiSettings) -> None:
    async with client_for(settings) as client:
        groups_response = await client.get("/api/v1/groups")
        today = await client.get("/api/v1/schedule/today", params={"group": GROUP})
        by_date = await client.get("/api/v1/schedule", params={"group": GROUP, "date": FRIDAY})
        tomorrow = await client.get("/api/v1/schedule/tomorrow", params={"group": GROUP})

    assert groups_response.status_code == today.status_code == by_date.status_code == tomorrow.status_code == 200
    groups = groups_response.json()
    assert set(groups) == {"groups", "timezone", "freshness"}
    assert {group["id"]: group["name"] for group in groups["groups"]} == {
        GROUP: GROUP, HEADER_ONLY_GROUP: HEADER_ONLY_GROUP, OTHER_GROUP: OTHER_GROUP,
    }

    day = today.json()
    assert day == by_date.json()
    assert set(day) == {"group", "date", "timezone", "status", "lessons", "freshness"}
    assert day["group"] == {"id": GROUP, "name": GROUP}
    assert day["date"] == FRIDAY.isoformat()
    assert day["timezone"] == groups["timezone"] == "Europe/Moscow"
    assert day["status"] == "available"
    assert day["freshness"] == groups["freshness"]
    assert set(day["freshness"]) == {"status", "source_status", "last_updated_at"}
    assert day["freshness"]["status"] == "fresh"
    assert datetime.fromisoformat(day["freshness"]["last_updated_at"]) == PUBLISHED_AT

    single, split, class_hour = day["lessons"]
    assert single == {
        "date": FRIDAY.isoformat(), "number": 1, "position": 1, "label": "1 пара",
        "discipline": "Математика", "start_at": "2026-11-27T09:20:00+03:00",
        "end_at": "2026-11-27T10:20:00+03:00", "teacher": "Иванов И.И.", "room": "211",
        "segments": [{"discipline": "Математика", "teacher": "Иванов И.И.", "room": "211", "subgroup": None}],
        "replacement": None,
    }
    assert split["number"] == 3
    assert split["segments"] == [
        {"discipline": "Информатика", "teacher": "Петрова П.П.", "room": "312", "subgroup": "1"},
        {"discipline": "Программирование", "teacher": "Сидоров С.С.", "room": None, "subgroup": "2"},
    ]
    assert class_hour["discipline"] == "Классный час"
    assert class_hour["label"] == "кл.час"
    for key in ("number", "start_at", "end_at", "teacher", "room", "replacement"):
        assert class_hour[key] is None

    assert tomorrow.json()["date"] == SATURDAY.isoformat()
    assert tomorrow.json()["status"] == "no_lessons"
    assert tomorrow.json()["lessons"] == []


@pytest.mark.asyncio
async def test_week_distinguishes_empty_and_unpublished_dates(settings: ScheduleApiSettings) -> None:
    async with client_for(settings) as client:
        week = await client.get("/api/v1/schedule/week", params={"group": GROUP})
        header_only = await client.get("/api/v1/schedule/today", params={"group": HEADER_ONLY_GROUP})
        uncovered = await client.get("/api/v1/schedule", params={"group": GROUP, "date": TUESDAY})
        unpublished = await client.get("/api/v1/schedule", params={"group": GROUP, "date": SUNDAY})

    assert week.status_code == header_only.status_code == uncovered.status_code == unpublished.status_code == 200
    week_body = week.json()
    assert week_body["group"] == {"id": GROUP, "name": GROUP}
    assert week_body["timezone"] == "Europe/Moscow"
    assert week_body["week_start"] == "2026-11-23"
    assert week_body["week_end"] == SUNDAY.isoformat()
    assert [day["date"] for day in week_body["days"]] == [f"2026-11-{number}" for number in range(23, 30)]
    assert [day["status"] for day in week_body["days"]] == ["not_published"] * 4 + [
        "available", "no_lessons", "not_published",
    ]
    assert header_only.json()["status"] == "no_lessons"
    assert uncovered.json()["status"] == unpublished.json()["status"] == "not_published"
    assert header_only.json()["lessons"] == uncovered.json()["lessons"] == unpublished.json()["lessons"] == []


@pytest.mark.asyncio
async def test_legacy_unconfirmed_empty_day_is_not_published(settings: ScheduleApiSettings) -> None:
    # Reproduce an active snapshot created before empty days required a marker.
    with closing(sqlite3.connect(settings.database_path)) as connection, connection:
        connection.execute(
            """
            UPDATE imports SET empty_dates_json = '[]'
            WHERE id = (SELECT effective_import_id FROM active_schedule_dates WHERE lesson_date = ?)
            """,
            (SATURDAY.isoformat(),),
        )

    async with client_for(settings) as client:
        response = await client.get(
            "/api/v1/schedule", params={"group": GROUP, "date": SATURDAY.isoformat()},
        )

    assert response.status_code == 200
    assert response.json()["status"] == "not_published"
    assert response.json()["lessons"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("utc_time", "current_number", "next_date", "next_number"),
    [
        ("2026-11-27T06:19:59+00:00", None, FRIDAY, 1),
        ("2026-11-27T06:20:00+00:00", 1, FRIDAY, 3),
        ("2026-11-27T07:19:59+00:00", 1, FRIDAY, 3),
        ("2026-11-27T07:20:00+00:00", None, FRIDAY, 3),
        ("2026-11-27T08:15:00+00:00", 3, MONDAY, 1),
        ("2026-11-27T09:00:00+00:00", None, MONDAY, 1),
        ("2026-11-27T20:59:59+00:00", None, MONDAY, 1),
        ("2026-11-27T21:00:00+00:00", None, MONDAY, 1),
        ("2026-11-29T09:00:00+00:00", None, MONDAY, 1),
        ("2026-11-30T06:40:00+00:00", None, None, None),
    ],
)
async def test_next_uses_published_times_across_gaps_and_local_midnight(
    settings: ScheduleApiSettings,
    utc_time: str,
    current_number: int | None,
    next_date: date | None,
    next_number: int | None,
) -> None:
    now = datetime.fromisoformat(utc_time)
    async with client_for(settings, Clock(now)) as client:
        response = await client.get("/api/v1/schedule/next", params={"group": GROUP})
    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"current", "date", "freshness", "group", "next", "searched_through", "status", "timezone"}
    assert payload["date"] == now.astimezone(ZoneInfo(settings.timezone)).date().isoformat()
    current = payload["current"]
    next_lesson = payload["next"]
    assert (current["number"] if current else None) == current_number
    assert (next_lesson["number"] if next_lesson else None) == next_number
    assert (next_lesson["date"] if next_lesson else None) == (next_date.isoformat() if next_date else None)


@pytest.mark.asyncio
async def test_api_uses_configured_timezone_for_calendar_and_hours(settings: ScheduleApiSettings) -> None:
    clock = Clock(datetime(2026, 11, 27, 17, 10, tzinfo=timezone.utc))
    async with client_for(replace(settings, timezone="Asia/Tokyo"), clock) as client:
        today = await client.get("/api/v1/schedule/today", params={"group": GROUP})
        explicit = await client.get("/api/v1/schedule", params={"group": GROUP, "date": FRIDAY})
    assert today.json()["date"] == SATURDAY.isoformat()
    assert today.json()["timezone"] == "Asia/Tokyo"
    assert explicit.json()["lessons"][0]["start_at"] == "2026-11-27T09:20:00+09:00"


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [
    {"group": GROUP, "date": "27.11.2026"},
    {"group": GROUP, "date": "2026-02-30"},
    {"group": GROUP},
    {"date": FRIDAY},
    {"group": "", "date": FRIDAY},
    {"group": "И" * 129, "date": FRIDAY},
    {"group": f"\x00{PRIVATE_MARKER}", "date": FRIDAY},
    {"group": GROUP, "date": FRIDAY, "unexpected": PRIVATE_MARKER},
    [("group", GROUP), ("group", PRIVATE_MARKER), ("date", FRIDAY)],
])
async def test_invalid_params_are_redacted(
    settings: ScheduleApiSettings, params: dict[str, object] | list[tuple[str, object]],
) -> None:
    async with client_for(settings) as client:
        response = await client.get("/api/v1/schedule", params=params)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"
    assert PRIVATE_MARKER not in response.text


@pytest.mark.asyncio
async def test_unknown_group_and_private_data_are_never_exposed(settings: ScheduleApiSettings) -> None:
    async with client_for(settings) as client:
        unknown = await client.get("/api/v1/schedule/today", params={"group": "ZZ-404"})
        hostile = await client.get("/api/v1/schedule/today", params={"group": f"' OR 1=1 -- {PRIVATE_MARKER}"})
        read = await client.get("/api/v1/schedule/today", params={"group": GROUP})
        groups = await client.get("/api/v1/groups")
        write = await client.post("/api/v1/schedule/today", params={"group": GROUP})

    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "group_not_found"
    assert hostile.status_code in {404, 422}
    assert write.status_code == 405
    assert groups.status_code == read.status_code == 200
    for response in (unknown, hostile, read, groups, write):
        for secret in (PRIVATE_MARKER, "827316023", "1009123434911", "raw_data", "source_url", "sha256"):
            assert secret not in response.text


@pytest.mark.asyncio
async def test_stale_schedule_is_served_with_last_successful_update(settings: ScheduleApiSettings) -> None:
    clock = Clock(datetime(2026, 11, 27, 7, 30, tzinfo=timezone.utc))
    async with client_for(replace(settings, stale_after_minutes=30), clock) as client:
        response = await client.get("/api/v1/schedule/today", params={"group": GROUP})
    assert response.status_code == 200
    assert response.json()["status"] == "available"
    freshness = response.json()["freshness"]
    assert freshness["status"] == "stale"
    assert datetime.fromisoformat(freshness["last_updated_at"]) == PUBLISHED_AT


@pytest.mark.asyncio
async def test_source_outage_and_recovery_preserve_last_known_schedule(
    repository: ScheduleRepository,
    settings: ScheduleApiSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = "/api/v1/schedule/today"
    clock = Clock()
    monkeypatch.setattr(repository, "_utc_timestamp", lambda _value: clock().isoformat())
    async with client_for(settings, clock) as client:
        original = await client.get(path, params={"group": GROUP})
        repository.record_sync_check(phase="failed", error_code="ReadTimeout")
        outage = await client.get(path, params={"group": GROUP}, headers={"If-None-Match": original.headers["etag"]})
        assert outage.status_code == 200
        assert outage.json()["status"] == "available"
        assert outage.json()["lessons"] == original.json()["lessons"]
        outage_freshness = outage.json()["freshness"]
        assert outage_freshness["source_status"] == "unavailable"
        assert outage_freshness["status"] == "stale"
        assert datetime.fromisoformat(outage_freshness["last_updated_at"]) == PUBLISHED_AT
        assert "ReadTimeout" not in outage.text

        repository.record_sync_check(phase="fetch")
        repository.record_sync_check(phase="accepted")
        recovered = await client.get(path, params={"group": GROUP}, headers={"If-None-Match": outage.headers["etag"]})
        assert recovered.status_code == 200
        assert recovered.json()["lessons"] == original.json()["lessons"]
        recovered_freshness = recovered.json()["freshness"]
        assert recovered_freshness["source_status"] == "available"
        assert recovered_freshness["status"] == "fresh"
        assert datetime.fromisoformat(recovered_freshness["last_updated_at"]) == clock.now


@pytest.mark.asyncio
async def test_liveness_readiness_and_db_failure_recover_without_db_creation(tmp_path: Path) -> None:
    path = tmp_path / "missing.sqlite3"
    async with client_for(ScheduleApiSettings(database_path=path)) as client:
        live = await client.get("/healthz")
        assert live.status_code == 200
        assert live.json() == {"status": "ok"}
        assert (await client.get("/readyz")).status_code == 503
        unavailable = await client.get("/api/v1/groups")
        assert unavailable.status_code == 503
        assert unavailable.json()["error"]["code"] == "schedule_unavailable"
        assert str(path) not in unavailable.text
        assert not path.exists()

        path.write_text(PRIVATE_MARKER, encoding="utf-8")
        corrupt = await client.get("/readyz")
        assert corrupt.status_code == 503
        assert PRIVATE_MARKER not in corrupt.text

        path.unlink()
        ScheduleRepository(path).initialize()
        readiness = await client.get("/readyz")
        assert readiness.status_code == 200
        assert readiness.json() == {"status": "ready"}
        loaded = await client.get("/api/v1/groups")
        assert loaded.status_code == 200
        assert loaded.json()["groups"] == []
        assert loaded.json()["freshness"]["last_updated_at"] is None


@pytest.mark.asyncio
async def test_etag_and_cache_follow_committed_import(
    repository: ScheduleRepository,
    publication: ParsedSchedule,
    settings: ScheduleApiSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    params = {"group": GROUP, "date": FRIDAY}
    path = "/api/v1/schedule"
    import_before_commit = Event()
    can_commit = Event()
    enqueue = repository._enqueue_import_notifications

    def pause_before_commit(*args, **kwargs):
        enqueue(*args, **kwargs)
        import_before_commit.set()
        if not can_commit.wait(5):
            raise TimeoutError("Test did not release the import transaction")

    monkeypatch.setattr(repository, "_enqueue_import_notifications", pause_before_commit)
    changed_publication = replace(publication, lessons=(
        replace(publication.lessons[0], subject="Геометрия"),
        *publication.lessons[1:],
    ))

    async with client_for(settings) as client:
        before = await client.get(path, params=params)
        etag = before.headers["etag"]
        assert etag.startswith('W/"')
        assert before.headers["cache-control"] == "public, no-cache"
        same = await client.get(path, params=params, headers={"If-None-Match": f'"other",{etag}'})
        assert same.status_code == 304
        assert same.content == b""
        assert same.headers["etag"] == etag
        strong_tag = etag.removeprefix("W/")
        for condition in (f'"other,tag", {strong_tag}', "*"):
            response = await client.get(path, params=params, headers={"If-None-Match": condition})
            assert response.status_code == 304

        writer = asyncio.create_task(asyncio.to_thread(
            repository.reconcile_publications,
            [PublicationInput(SOURCE_URL, "changed", changed_publication)],
            approval_reason="Fixture day coverage is intentionally different",
        ))
        try:
            assert await asyncio.to_thread(import_before_commit.wait, 5)
            uncommitted = await client.get(path, params=params)
            assert uncommitted.json()["lessons"][0]["discipline"] == "Математика"
            assert uncommitted.headers["etag"] == etag
        finally:
            can_commit.set()
            await writer

        after = await client.get(path, params=params, headers={"If-None-Match": etag})
    assert after.status_code == 200
    assert after.headers["etag"] != etag
    assert after.json()["lessons"][0]["discipline"] == "Геометрия"
    assert repository.lessons_for(role="student", target=GROUP, lesson_date=FRIDAY)[0].subject == "Геометрия"
    assert repository.get_profile(827316023)["target"] == GROUP


@pytest.mark.asyncio
async def test_rate_limit_and_request_limits(
    settings: ScheduleApiSettings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks = 15.0
    monkeypatch.setattr("schedule_bot.schedule_api.monotonic", lambda: ticks)
    app = create_app(replace(settings, rate_limit=2), clock=Clock())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("192.0.2.20", 6000)),
        base_url="http://schedule.test",
    ) as client:
        assert (await client.get("/api/v1/groups")).status_code == 200
        assert (await client.get("/api/v1/groups")).status_code == 200
        limited = await client.get("/api/v1/groups", headers={"X-Forwarded-For": "192.0.2.21"})
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "rate_limit_exceeded"
        assert limited.headers["Retry-After"] == "45"
        assert (await client.get("/healthz")).status_code == 200
        ticks = 60.0
        assert (await client.get("/api/v1/groups")).status_code == 200

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("192.0.2.21", 6000)),
        base_url="http://schedule.test",
    ) as other_client:
        assert (await other_client.get("/api/v1/groups")).status_code == 200

    async with client_for(settings) as client:
        query = await client.get("/api/v1/schedule/today", params={"group": "a" * 1025})
        headers = await client.get("/api/v1/groups", headers={"X-Test": "x" * 8193})
        body = await client.request("GET", "/api/v1/groups", content=b"body")
        assert query.status_code == 414
        assert headers.status_code == 431
        assert body.status_code == 413


@pytest.mark.asyncio
async def test_openapi_describes_all_public_schedule_reads(settings: ScheduleApiSettings) -> None:
    async with client_for(settings) as client:
        spec = await client.get("/api/v1/openapi.json")
    assert spec.status_code == 200
    live_contract = spec.json()
    contract_path = Path(__file__).resolve().parents[1] / "docs" / "schedule-api.openapi.json"
    assert live_contract == json.loads(contract_path.read_text(encoding="utf-8"))
    paths = live_contract["paths"]
    schedule_paths = {
        "/api/v1/groups", "/api/v1/schedule", "/api/v1/schedule/today", "/api/v1/schedule/tomorrow",
        "/api/v1/schedule/week", "/api/v1/schedule/next",
    }
    assert {path for path in paths if path.startswith("/api/v1/")} == schedule_paths
    for path in schedule_paths:
        assert set(paths[path]) == {"get"}
        assert "schema" in paths[path]["get"]["responses"]["200"]["content"]["application/json"]
    assert {parameter["name"] for parameter in paths["/api/v1/schedule"]["get"]["parameters"] if parameter["in"] == "query"} == {"group", "date"}
