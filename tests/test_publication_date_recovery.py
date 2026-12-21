from __future__ import annotations

import asyncio
import hashlib
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openpyxl import Workbook, load_workbook
from test_publication_regressions import active_and_outbox, subjects

from schedule_bot.bot import app
from schedule_bot.downloader import ScheduleDownloader
from schedule_bot.import_validation import ImportQuarantinedError
from schedule_bot.parser import ExcelScheduleParser, ScheduleParseError
from schedule_bot.parser.diagnostics import PublicationCaption
from schedule_bot.parser.excel import WEEKDAYS
from schedule_bot.publications import PublicationInput
from schedule_bot.repository import ScheduleRepository
from schedule_bot.schedule_api_data import ScheduleApiData
from schedule_bot.services import ScheduleUpdater


TODAY = date(2026, 11, 20)
MONDAY = date(2026, 11, 23)
MISNAMED = "26.-27.11.2026.xlsx"
CORRECTED = "23.11.2026.xlsx"
LABEL = "23.11.2026г."
DECEMBER_FILENAME = "07.-09.12.2026.xlsx"
DECEMBER_LABEL = "07.–10.12.2026г."


def write_workbook(
    path: Path, sheets: list[tuple[str, date, str]], *, subject="Синтетическое занятие"
):
    workbook = Workbook()
    workbook.remove(workbook.active)
    for title, day, state in sheets:
        sheet = workbook.create_sheet(title)
        sheet.sheet_state = state
        sheet["C4"] = "ПД-12"
        sheet["A6"] = WEEKDAYS[day.weekday()].capitalize()
        sheet["B6"] = "1 пара"
        sheet["B7"] = "09.00-10.30"
        sheet["C6"] = subject
        sheet["C8"] = "Преподаватель"
    workbook.save(path)
    workbook.close()
    return path


def write_group_workbook(
    path: Path,
    groups_by_date: dict[date, tuple[str, ...]],
    *,
    boundary_dates: set[date] | None = None,
):
    write_workbook(path, [(f"{day:%d.%m.%Y}", day, "visible") for day in groups_by_date])
    workbook = load_workbook(path)
    for sheet, (day, groups) in zip(workbook.worksheets, groups_by_date.items(), strict=True):
        for column, group in enumerate(groups):
            start = 3 + column * 4
            sheet.cell(4, start, group)
            sheet.cell(6, start, "Синтетическое занятие")
            sheet.cell(8, start, "Преподаватель")
        if boundary_dates is None or day in boundary_dates:
            boundary = 3 + 4 * len(groups)
            sheet.cell(4, boundary, "Группа")
            sheet.cell(4, boundary + 1, "День недели")
            sheet.cell(6, boundary, "1 пара")
            sheet.cell(7, boundary, "09.00-10.30")
            sheet.cell(6, boundary + 1, WEEKDAYS[day.weekday()].capitalize())
    workbook.save(path)
    workbook.close()
    return path


@pytest.fixture
def incident_workbook(tmp_path):
    return write_workbook(
        tmp_path / MISNAMED,
        [
            ("23 ноября 2026", MONDAY, "visible"),
            *(
                (f"{day} ноября 2026" + " " * (day - 9), date(2026, 11, day), "hidden")
                for day in range(10, 14)
            ),
        ],
    )


class PublicationSource:
    def __init__(self):
        self.links = []
        self.files = {}
        self.not_modified = []

    def request(self, request: httpx.Request) -> httpx.Response:
        filename = request.url.path.removeprefix("/")
        if filename == "":
            anchors = "".join(
                f'<a href="/{name}">{caption}</a>' for name, caption in self.links
            )
            return httpx.Response(
                200, text=f"<table><tr><td>{anchors}</td></tr></table>"
            )
        content = self.files[filename]
        etag = f'"{hashlib.sha256(content).hexdigest()}"'
        if request.headers.get("If-None-Match") == etag:
            self.not_modified.append(filename)
            return httpx.Response(304)
        return httpx.Response(200, content=content, headers={"ETag": etag})


class MockScheduleDownloader(ScheduleDownloader):
    def __init__(self, download_dir, source):
        super().__init__("https://source.test/", download_dir)
        self.source = source

    def _client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.source.request))

    async def find_all(self, *, today=TODAY):
        return await super().find_all(today=today)


@pytest.fixture
def system(tmp_path, monkeypatch):
    source = PublicationSource()
    downloader = MockScheduleDownloader(tmp_path / "downloads", source)
    repository = ScheduleRepository(tmp_path / "schedule.db")
    repository.save_profile(123, role="student", target="ПД-12")
    updater = ScheduleUpdater(downloader, ExcelScheduleParser(), repository)
    notifier = SimpleNamespace(
        notify_import=AsyncMock(), notify_admins_error=AsyncMock()
    )
    analytics = SimpleNamespace(track=AsyncMock())
    lock = asyncio.Lock()
    monkeypatch.setattr(app, "sync_schedule_pins", AsyncMock())

    async def automatic():
        await app.automatic_update_job(updater, notifier, analytics, lock, AsyncMock())

    async def manual():
        message = SimpleNamespace(from_user=SimpleNamespace(id=123), answer=AsyncMock())
        settings = SimpleNamespace(
            admin_telegram_ids=(123,),
            timezone="Europe/Moscow",
            schedule_stale_after_minutes=120,
        )
        await app.manual_update(
            message, None, settings, repository, updater, notifier, lock, analytics
        )
        return message.answer.await_args.args[0]

    return SimpleNamespace(
        source=source,
        repository=repository,
        notifier=notifier,
        automatic=automatic,
        manual=manual,
    )


@pytest.mark.asyncio
async def test_expanded_publication_accepts_explicitly_smaller_group_grid_on_new_day(system, tmp_path):
    monday, tuesday, wednesday = (date(2026, 12, day) for day in (21, 22, 23))
    full_groups = ("ПД-12", "ИС-21", "ИС-22")
    system.repository.save_profile(124, role="student", target="ИС-21")
    system.repository.save_profile(125, role="student", target="ИС-22")
    previous = write_group_workbook(
        tmp_path / "21.-22.12.2026.xlsx", {monday: full_groups, tuesday: full_groups},
    )
    system.source.links = [(previous.name, "21.–22.12.2026г.")]
    system.source.files[previous.name] = previous.read_bytes()
    assert "Импорт завершён" in await system.manual()
    _, _, deliveries_before = active_and_outbox(system.repository)

    expanded = write_group_workbook(
        tmp_path / "21.-23.12.2026.xlsx",
        {monday: full_groups, tuesday: full_groups, wednesday: ("ПД-12",)},
    )
    parsed = ExcelScheduleParser().parse(expanded)
    assert parsed.group_boundary_dates == (monday, tuesday, wednesday)
    assert parsed.validation_errors == ()
    system.source.links = [(expanded.name, "21.–23.12.2026г.")]
    system.source.files[expanded.name] = expanded.read_bytes()
    await system.automatic()

    system.notifier.notify_admins_error.assert_not_awaited()
    result = system.notifier.notify_import.await_args.args[0]
    assert result.new_dates == (wednesday,)
    assert {change.lesson_date for change in result.changes} == {wednesday}
    assert {change.group_name for change in result.changes} == {"ПД-12"}
    assert result.parsed.date_groups[wednesday] == ("ПД-12",)
    assert subjects(system.repository, day=tuesday, group="ИС-22") == ["Синтетическое занятие"]
    assert system.repository.published_dates() == [monday, tuesday, wednesday]
    _, _, deliveries = after = active_and_outbox(system.repository)
    assert len(deliveries) == len(deliveries_before) + 1
    api = ScheduleApiData(system.repository.database_path, timezone_name="Europe/Moscow", stale_after_minutes=120)
    assert api.day("ИС-22", wednesday).status == "not_published"
    assert api.day("ПД-12", wednesday).status == "available"
    assert await system.manual() == "Новых файлов нет."
    assert active_and_outbox(system.repository) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["missing_boundary", "gap_before_boundary", "prior_coverage"])
async def test_smaller_group_grid_requires_evidence_and_preserves_prior_coverage(system, tmp_path, scenario):
    monday, tuesday = date(2026, 12, 21), date(2026, 12, 22)
    full_groups = ("ПД-12", "ИС-21", "ИС-22")
    filename = "21.-22.12.2026.xlsx"
    if scenario == "prior_coverage":
        previous = write_group_workbook(tmp_path / filename, {monday: full_groups, tuesday: full_groups})
        system.source.links = [(filename, "21.–22.12.2026г.")]
        system.source.files[filename] = previous.read_bytes()
        assert "Импорт завершён" in await system.manual()
    before = active_and_outbox(system.repository)
    smaller = write_group_workbook(
        tmp_path / filename, {monday: full_groups, tuesday: ("ПД-12",)},
        boundary_dates={monday} if scenario == "missing_boundary" else {monday, tuesday},
    )
    if scenario == "gap_before_boundary":
        workbook = load_workbook(smaller)
        workbook.worksheets[1].insert_cols(7, amount=8)
        workbook.save(smaller)
        workbook.close()
    system.source.links = [(filename, "21.–22.12.2026г.")]
    system.source.files[filename] = smaller.read_bytes()
    await system.automatic()
    error = system.notifier.notify_admins_error.await_args.args[0]
    assert isinstance(error, ImportQuarantinedError)
    assert f"{tuesday}: пропущены группы ИС-21, ИС-22" in error.reasons
    assert active_and_outbox(system.repository) == before


@pytest.mark.asyncio
async def test_incident_recovers_automatically_and_source_rename_does_not_resend(
    system, incident_workbook
):
    system.source.links = [(MISNAMED, LABEL)]
    system.source.files[MISNAMED] = incident_workbook.read_bytes()
    await system.automatic()

    active, _, deliveries = before = active_and_outbox(system.repository)
    assert [row[0] for row in active] == [MONDAY.isoformat()]
    assert subjects(system.repository, day=MONDAY, group="ПД-12") == [
        "Синтетическое занятие"
    ]
    assert len(deliveries) == 1
    result = system.notifier.notify_import.await_args.args[0]
    assert result.filename == MISNAMED
    assert system.repository.schedule_freshness()["last_error_code"] is None
    system.notifier.notify_admins_error.assert_not_awaited()

    assert await system.manual() == "Новых файлов нет."
    assert system.source.not_modified == [MISNAMED]
    assert active_and_outbox(system.repository) == before

    system.source.links = [(CORRECTED, LABEL)]
    system.source.files[CORRECTED] = incident_workbook.read_bytes()
    await system.automatic()
    assert system.notifier.notify_import.await_args.args[0].skipped
    assert active_and_outbox(system.repository) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "caption", "last_day"),
    [
        ("14.12.2026.xlsx", "14.11.2026г.", 14),
        ("14.12.2026.xlsx", "14.–15.11.2026г.", 14),
        ("14.-15.12.2026.xlsx", "14.–15.11.2026г.", 15),
    ],
)
async def test_previous_month_caption_uses_confirmed_file_dates_without_resending(
    system, tmp_path, filename, caption, last_day
):
    previous_day = date(2026, 12, 11)
    previous_workbook = write_workbook(
        tmp_path / "11.12.2026.xlsx",
        [("11 декабря 2026", previous_day, "visible")],
        subject="Расписание пятницы",
    )
    system.source.links = [(previous_workbook.name, "11.12.2026г.")]
    system.source.files[previous_workbook.name] = previous_workbook.read_bytes()
    assert "Импорт завершён" in await system.manual()
    _, _, previous_deliveries = active_and_outbox(system.repository)

    confirmed_days = tuple(date(2026, 12, day) for day in range(14, last_day + 1))
    workbook = write_workbook(
        tmp_path / filename,
        [(f"{day.day} декабря 2026", day, "visible") for day in confirmed_days]
        + [(f"{day} декабря 2026", date(2026, 12, day), "hidden") for day in range(9, 12)],
    )
    system.source.links = [(workbook.name, caption)]
    system.source.files[workbook.name] = workbook.read_bytes()
    await system.automatic()

    system.notifier.notify_admins_error.assert_not_awaited()
    result = system.notifier.notify_import.await_args.args[0]
    assert result.new_dates == confirmed_days
    assert system.repository.published_dates() == [previous_day, *confirmed_days]
    assert subjects(system.repository, day=previous_day, group="ПД-12") == ["Расписание пятницы"]
    for day in confirmed_days:
        assert subjects(system.repository, day=day, group="ПД-12") == ["Синтетическое занятие"]
    _, _, deliveries = after = active_and_outbox(system.repository)
    assert len(deliveries) == len(previous_deliveries) + len(confirmed_days)
    assert await system.manual() == "Новых файлов нет."
    assert system.source.not_modified == [workbook.name]
    assert active_and_outbox(system.repository) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_state", ["visible", "hidden", "veryHidden"])
async def test_previous_month_caption_ignores_unadvertised_template_dates(
    system, tmp_path, extra_state,
):
    monday = date(2026, 12, 21)
    tuesday = date(2026, 12, 22)
    previous = write_workbook(
        tmp_path / "22.12.2026.xlsx",
        [("22 декабря 2026", tuesday, "visible")],
        subject="Прежнее расписание вторника",
    )
    system.source.links = [(previous.name, "22.12.2026г.")]
    system.source.files[previous.name] = previous.read_bytes()
    assert "Импорт завершён" in await system.manual()
    active_before, _, deliveries_before = active_and_outbox(system.repository)

    workbook = write_workbook(
        tmp_path / "21.12.2026.xlsx",
        [
            ("21 декабря 2026", monday, "visible"),
            ("22 декабря 2026", tuesday, extra_state),
            *((f"{day} декабря 2026", date(2026, 12, day), "hidden") for day in (16, 17, 18)),
        ],
    )
    system.source.links = [(workbook.name, "21.11.2026г.")]
    system.source.files[workbook.name] = workbook.read_bytes()
    await system.automatic()

    system.notifier.notify_admins_error.assert_not_awaited()
    result = system.notifier.notify_import.await_args.args[0]
    assert result.new_dates == (monday,)
    assert result.parsed.dates == (monday,)
    assert system.repository.published_dates() == [monday, tuesday]
    assert subjects(system.repository, day=tuesday, group="ПД-12") == ["Прежнее расписание вторника"]
    active, _, deliveries = after = active_and_outbox(system.repository)
    assert active[-1:] == active_before
    assert len(deliveries) == len(deliveries_before) + 1
    assert system.repository.schedule_freshness()["last_error_code"] is None
    assert await system.manual() == "Новых файлов нет."
    assert system.source.not_modified == [workbook.name]
    assert active_and_outbox(system.repository) == after

    system.source.links = [(workbook.name, "21.12.2026г.")]
    assert await system.manual() == "Новых файлов нет."
    assert active_and_outbox(system.repository) == after


@pytest.mark.asyncio
async def test_previous_month_caption_updates_visible_days_after_hidden_prefix(
    system, tmp_path
):
    filename = "14.-17.12.2026.xlsx"
    days = tuple(date(2026, 12, day) for day in range(14, 18))
    sheets = [(f"{day:%d.%m.%Y}", day, "visible") for day in days]
    initial = write_workbook(tmp_path / filename, sheets, subject="Прежнее расписание")
    system.source.links = [(filename, "14.–17.12.2026г.")]
    system.source.files[filename] = initial.read_bytes()
    assert "Импорт завершён" in await system.manual()
    active_before, _, deliveries_before = active_and_outbox(system.repository)

    updated = write_workbook(
        tmp_path / filename,
        [(title, day, "hidden") for title, day, _ in sheets[:2]]
        + sheets[2:]
        + [("11.12.2026", date(2026, 12, 11), "hidden")],
        subject="Обновлённое расписание",
    )
    system.source.links = [(filename, "14.–17.11.2026г.")]
    system.source.files[filename] = updated.read_bytes()
    await system.automatic()

    system.notifier.notify_admins_error.assert_not_awaited()
    result = system.notifier.notify_import.await_args.args[0]
    assert result.parsed.dates == days[2:]
    assert {change.lesson_date for change in result.changes} == set(days[2:])
    assert system.repository.published_dates() == list(days)
    for day in days[:2]:
        assert subjects(system.repository, day=day, group="ПД-12") == ["Прежнее расписание"]
    for day in days[2:]:
        assert subjects(system.repository, day=day, group="ПД-12") == ["Обновлённое расписание"]
    active, _, deliveries = after = active_and_outbox(system.repository)
    assert active[:2] == active_before[:2]
    assert len(deliveries) == len(deliveries_before) + 2
    assert await system.manual() == "Новых файлов нет."
    assert system.source.not_modified == [filename]
    assert active_and_outbox(system.repository) == after

    for corrected_caption in ("14.–17.12.2026г.", "Скачать"):
        system.source.links = [(filename, corrected_caption)]
        assert await system.manual() == "Новых файлов нет."
        assert active_and_outbox(system.repository) == after


@pytest.mark.asyncio
@pytest.mark.parametrize(("filename", "caption"), [
    (DECEMBER_FILENAME, DECEMBER_LABEL),
    ("07.-10.12.2026.xlsx", "07.–09.12.2026г."),
])
async def test_nested_ranges_use_confirmed_days_and_keep_previously_published_day(
    system, tmp_path, filename, caption
):
    thursday = date(2026, 12, 10)
    thursday_file = write_workbook(
        tmp_path / "10.12.2026.xlsx",
        [("10 декабря 2026", thursday, "visible")],
        subject="Расписание четверга",
    )
    system.source.links = [(thursday_file.name, "10.12.2026г.")]
    system.source.files[thursday_file.name] = thursday_file.read_bytes()
    assert "Импорт завершён" in await system.manual()

    confirmed_days = tuple(date(2026, 12, day) for day in (7, 8, 9))
    workbook = write_workbook(
        tmp_path / filename,
        [(f"{day.day} декабря 2026", day, "visible") for day in confirmed_days]
        + [(f"{day} декабря 2026", date(2026, 12, day), "hidden") for day in (3, 4)]
        + [("11 декабря 2026", date(2026, 12, 11), "visible")],
    )
    system.source.links = [(workbook.name, caption)]
    system.source.files[workbook.name] = workbook.read_bytes()
    await system.automatic()

    system.notifier.notify_admins_error.assert_not_awaited()
    result = system.notifier.notify_import.await_args.args[0]
    assert result.new_dates == confirmed_days
    active, _, _ = after = active_and_outbox(system.repository)
    assert [row[0] for row in active] == [
        day.isoformat() for day in (*confirmed_days, thursday)
    ]
    assert subjects(system.repository, day=thursday, group="ПД-12") == [
        "Расписание четверга"
    ]
    assert await system.manual() == "Новых файлов нет."
    assert active_and_outbox(system.repository) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["07.–09.12.2026.xlsx", "07-09.12.2026.xlsx"])
async def test_compact_filename_range_publishes_all_dates(system, tmp_path, filename):
    days = tuple(date(2026, 12, day) for day in (7, 8, 9))
    path = write_workbook(
        tmp_path / filename, [(day.strftime("%d.%m.%Y"), day, "visible") for day in days],
    )
    system.source.links = [(filename, "Скачать")]
    system.source.files[filename] = path.read_bytes()
    assert "Импорт завершён" in await system.manual()
    active, _, _ = active_and_outbox(system.repository)
    assert [row[0] for row in active] == [day.isoformat() for day in days]


@pytest.mark.asyncio
async def test_empty_day_requires_explicit_marker_even_when_dates_agree(system, tmp_path):
    first_day, empty_day = date(2026, 12, 7), date(2026, 12, 8)
    path = write_workbook(
        tmp_path / "07.-08.12.2026.xlsx",
        [(day.strftime("%d.%m.%Y"), day, "visible") for day in (first_day, empty_day)],
    )
    workbook = load_workbook(path)
    sheet = workbook.worksheets[1]
    sheet["C6"] = sheet["C8"] = None
    workbook.save(path)
    workbook.close()

    system.source.links = [(path.name, "07.–08.12.2026г.")]
    system.source.files[path.name] = path.read_bytes()
    before = active_and_outbox(system.repository)
    assert "IMPORT_QUARANTINED" in await system.manual()
    assert active_and_outbox(system.repository) == before

    workbook = load_workbook(path)
    workbook.worksheets[1]["A1"] = "ЗАНЯТИЙ НЕТ"
    workbook.save(path)
    workbook.close()
    system.source.files[path.name] = path.read_bytes()
    assert "Импорт завершён" in await system.manual()
    result = system.notifier.notify_import.await_args.args[0]
    assert result.new_dates == (first_day, empty_day)
    assert result.parsed.confirmed_empty_dates == (empty_day,)


@pytest.mark.asyncio
async def test_cached_bytes_recheck_new_caption_and_failed_batch_recovers(
    system, incident_workbook, tmp_path
):
    friday_file = write_workbook(
        tmp_path / "friday.xlsx", [("20 ноября 2026", TODAY, "visible")]
    )
    system.source.links = [(CORRECTED, LABEL)]
    system.source.files[CORRECTED] = incident_workbook.read_bytes()
    await system.automatic()
    before = active_and_outbox(system.repository)
    system.notifier.notify_import.reset_mock()

    system.source.links = [
        ("20.11.2026.xlsx", "20.11.2026г."),
        (CORRECTED, "24.11.2026г."),
    ]
    system.source.files["20.11.2026.xlsx"] = friday_file.read_bytes()
    message = await system.manual()
    assert "PARSE_ERROR" in message
    assert "Файл: 23.11.2026.xlsx" in message
    assert "Даты в подписи: 2026-11-24" in message
    assert "2026-11-23" in message and "диапазон в имени" in message
    assert system.source.not_modified == [CORRECTED]
    assert active_and_outbox(system.repository) == before
    await system.automatic()
    system.notifier.notify_import.assert_not_awaited()
    error = system.notifier.notify_admins_error.await_args.args[0]
    assert isinstance(error, ScheduleParseError)
    assert "ScheduleParseError" not in str(error)
    assert "лист" in str(error).lower()
    assert active_and_outbox(system.repository) == before
    assert (
        system.repository.schedule_freshness()["last_error_code"]
        == "ScheduleParseError"
    )

    system.source.links[-1] = (CORRECTED, LABEL)
    replacement = write_workbook(
        tmp_path / "replacement.xlsx",
        [("23 ноября 2026", MONDAY, "visible")],
        subject="Исправленное занятие",
    )
    system.source.files[CORRECTED] = replacement.read_bytes()
    assert "Импорт завершён" in await system.manual()
    assert subjects(system.repository, day=MONDAY, group="ПД-12") == [
        "Исправленное занятие"
    ]
    assert subjects(system.repository, day=TODAY, group="ПД-12") == [
        "Синтетическое занятие"
    ]
    assert system.repository.schedule_freshness()["last_error_code"] is None
    recovered = active_and_outbox(system.repository)
    await system.automatic()
    assert active_and_outbox(system.repository) == recovered


@pytest.mark.parametrize(
    ("sheets", "reason"),
    [
        (
            [("26 ноября 2026", 26, "hidden")],
            "дата подтверждает диапазон в имени файла",
        ),
        (
            [("10 ноября 2026", 10, "visible")],
            "лист вне подписи не является старым скрытым шаблоном",
        ),
        (
            [("25 ноября 2026", 25, "hidden")],
            "лист вне подписи не является старым скрытым шаблоном",
        ),
        ([("23.11.2026", 23, "hidden")], "дата листа повторяется"),
        ([("23 ноября 2026 – 24", 24, "hidden")], "дата не распознана"),
        ([("личная заметка", 10, "hidden")], "дата не распознана"),
    ],
)
def test_conflicting_evidence_rejects_workbook(tmp_path, sheets, reason):
    path = write_workbook(
        tmp_path / MISNAMED,
        [
            ("23 ноября 2026", MONDAY, "visible"),
            *((title, date(2026, 11, day), state) for title, day, state in sheets),
        ],
    )
    downloader = ScheduleDownloader("https://source.test/", tmp_path)
    link = downloader.find_all_in_html(
        f'<table><tr><td><a href="/{MISNAMED}">{LABEL}</a></td></tr></table>'
    )[0]

    with pytest.raises(ScheduleParseError, match=reason) as caught:
        ExcelScheduleParser().parse(path, caption=link.caption)
    assert "личная заметка" not in str(caught.value)


@pytest.mark.parametrize("extra_sheet", [
    ("14 ноября 2026", date(2026, 11, 14), "hidden"),
    ("14.12.2026", date(2026, 12, 14), "hidden"),
    ("14 ноября 2026", date(2026, 11, 14), "visible"),
])
def test_previous_month_caption_rejects_conflicting_sheet_evidence(tmp_path, extra_sheet):
    file_day, caption_day = date(2026, 12, 14), date(2026, 11, 14)
    path = write_workbook(
        tmp_path / "14.12.2026.xlsx",
        [("14 декабря 2026", file_day, "visible"), extra_sheet],
    )
    with pytest.raises(ScheduleParseError, match="не подтверждают диапазон"):
        ExcelScheduleParser().parse(path, caption=PublicationCaption(((caption_day, caption_day),)))


@pytest.mark.parametrize("day", [14, 15, 16])
def test_previous_month_range_rejects_even_hidden_caption_dates(tmp_path, day):
    path = write_workbook(
        tmp_path / "14.12.2026.xlsx",
        [
            ("14 декабря 2026", date(2026, 12, 14), "visible"),
            (f"{day} ноября 2026", date(2026, 11, day), "hidden"),
        ],
    )
    caption = PublicationCaption(((date(2026, 11, 14), date(2026, 11, 16)),))
    with pytest.raises(ScheduleParseError, match="не подтверждают диапазон"):
        ExcelScheduleParser().parse(path, caption=caption)


@pytest.mark.parametrize(
    ("other_sheets", "caption_end_day", "reason"),
    [
        ([], 15, "не подтверждают диапазон"),
        ([(12, 15, "visible"), (12, 15, "hidden")], 15, "дата листа повторяется"),
        ([(12, 15, "visible"), (11, 15, "hidden")], 15, "подписью предыдущего месяца"),
    ],
)
def test_previous_month_caption_requires_unambiguous_file_range(
    tmp_path, other_sheets, caption_end_day, reason
):
    sheets = [("14.12.2026", date(2026, 12, 14), "visible")]
    for month, day, state in other_sheets:
        sheet_date = date(2026, month, day)
        title = f"{sheet_date:%d.%m.%Y}" + (" " if state == "hidden" else "")
        sheets.append((title, sheet_date, state))
    path = write_workbook(tmp_path / "14.-15.12.2026.xlsx", sheets)
    caption = PublicationCaption(((date(2026, 11, 14), date(2026, 11, caption_end_day)),))
    with pytest.raises(ScheduleParseError, match=reason):
        ExcelScheduleParser().parse(path, caption=caption)


@pytest.mark.parametrize("caption_end_day", [14, 15, 16])
def test_previous_month_caption_uses_file_range_with_different_caption_end(
    tmp_path, caption_end_day,
):
    days = tuple(date(2026, 12, day) for day in (14, 15))
    path = write_workbook(
        tmp_path / "14.-15.12.2026.xlsx",
        [(f"{day:%d.%m.%Y}", day, "visible") for day in days]
        + [("11.12.2026", date(2026, 12, 11), "visible")],
    )
    caption = PublicationCaption(((date(2026, 11, 14), date(2026, 11, caption_end_day)),))
    parsed = ExcelScheduleParser().parse(path, caption=caption)
    assert parsed.dates == days
    assert {lesson.lesson_date for lesson in parsed.lessons} == set(days)


def test_previous_month_caption_uses_contiguous_visible_days_between_hidden_edges(tmp_path):
    days = tuple(date(2026, 12, day) for day in range(14, 19))
    states = ("hidden", "visible", "visible", "hidden", "veryHidden")
    path = write_workbook(
        tmp_path / "14.-18.12.2026.xlsx",
        [(f"{day:%d.%m.%Y}", day, state) for day, state in zip(days, states, strict=True)],
    )
    caption = PublicationCaption(((date(2026, 11, 14), date(2026, 11, 18)),))
    parsed = ExcelScheduleParser().parse(path, caption=caption)
    assert (parsed.start_date, parsed.end_date) == (days[1], days[2])
    assert parsed.dates == days[1:3]
    assert {lesson.lesson_date for lesson in parsed.lessons} == set(days[1:3])


def test_previous_month_caption_requires_visible_day_in_declared_range(tmp_path):
    path = write_workbook(
        tmp_path / "14.12.2026.xlsx",
        [
            ("14.12.2026", date(2026, 12, 14), "hidden"),
            ("15.12.2026", date(2026, 12, 15), "visible"),
        ],
    )
    caption_day = date(2026, 11, 14)
    with pytest.raises(ScheduleParseError, match="лист скрыт"):
        ExcelScheduleParser().parse(path, caption=PublicationCaption(((caption_day, caption_day),)))


@pytest.mark.parametrize(
    ("states", "extra_sheets", "reason"),
    [
        (("hidden", None, "visible", "visible"), [], "не подтверждают диапазон"),
        (("hidden", "visible", "hidden", "visible"), [], "лист скрыт"),
        (
            ("hidden", "hidden", "visible", "visible"),
            [("14.11.2026", date(2026, 11, 14), "hidden")],
            "подписью предыдущего месяца",
        ),
        (
            ("hidden", "hidden", "visible", "visible"),
            [("14 декабря 2026", date(2026, 12, 14), "hidden")],
            "дата листа повторяется",
        ),
    ],
)
def test_previous_month_caption_rejects_ambiguous_hidden_prefix(
    tmp_path, states, extra_sheets, reason
):
    sheets = [
        (f"{day}.12.2026", date(2026, 12, day), state)
        for day, state in enumerate(states, start=14)
        if state is not None
    ]
    path = write_workbook(tmp_path / "14.-17.12.2026.xlsx", sheets + extra_sheets)
    caption = PublicationCaption(((date(2026, 11, 14), date(2026, 11, 17)),))
    with pytest.raises(ScheduleParseError, match=reason):
        ExcelScheduleParser().parse(path, caption=caption)


@pytest.mark.parametrize("caption_day", [date(2026, 11, 13), date(2027, 1, 14)])
def test_other_disjoint_single_day_captions_do_not_use_file_date(tmp_path, caption_day):
    path = write_workbook(
        tmp_path / "14.12.2026.xlsx",
        [("14 декабря 2026", date(2026, 12, 14), "visible")],
    )
    with pytest.raises(ScheduleParseError, match="не подтверждают диапазон"):
        ExcelScheduleParser().parse(path, caption=PublicationCaption(((caption_day, caption_day),)))


def test_previous_month_caption_still_applies_if_only_its_day_is_confirmed(tmp_path):
    caption_day = date(2026, 11, 14)
    path = write_workbook(
        tmp_path / "14.12.2026.xlsx",
        [("14 ноября 2026", caption_day, "visible")],
    )
    parsed = ExcelScheduleParser().parse(
        path, caption=PublicationCaption(((caption_day, caption_day),)),
    )
    assert parsed.dates == (caption_day,)
    assert {lesson.lesson_date for lesson in parsed.lessons} == {caption_day}


def test_caption_combines_duplicate_links_and_selects_date_outside_filename_window(
    tmp_path,
):
    downloader = ScheduleDownloader("https://source.test/", tmp_path)
    links = downloader.find_all_in_html(
        '<table><tr><td><a href="/05.01.2026.xlsx">23.11.2026г.</a>'
        '<a href="/05.01.2026.xlsx">24.11.2026г.</a>'
        '<a href="/06.01.2026.xlsx">Скачать</a></td></tr></table>'
    )
    assert downloader.select_publications(links, today=TODAY) == [links[0]]
    assert links[0].caption.ranges == (
        (MONDAY, MONDAY),
        (date(2026, 11, 24), date(2026, 11, 24)),
    )
    assert links[0].caption.conflicts_with((links[0].start_date, links[0].end_date))


def test_multiday_caption_requires_a_unique_visible_worksheet_for_every_date(tmp_path):
    path = write_workbook(
        tmp_path / MISNAMED,
        [
            ("23 ноября 2026", MONDAY, "visible"),
            ("24 ноября 2026", date(2026, 11, 24), "hidden"),
        ],
    )
    downloader = ScheduleDownloader("https://source.test/", tmp_path)
    link = downloader.find_all_in_html(
        f'<table><tr><td><a href="/{MISNAMED}">23.–24.11.2026г.</a></td></tr></table>'
    )[0]
    with pytest.raises(ScheduleParseError, match="лист скрыт"):
        ExcelScheduleParser().parse(path, caption=link.caption)

    workbook = load_workbook(path)
    workbook.worksheets[1].sheet_state = "visible"
    workbook.save(path)
    workbook.close()
    parsed = ExcelScheduleParser().parse(path, caption=link.caption)
    assert parsed.dates == (MONDAY, date(2026, 11, 24))
    assert {lesson.lesson_date for lesson in parsed.lessons} == set(parsed.dates)


@pytest.mark.parametrize(
    ("extra_sheets", "reason"),
    [
        ([], "листы не подтверждают"),
        ([(9, "hidden"), (10, "visible")], "лист скрыт"),
    ],
)
@pytest.mark.parametrize(("filename", "caption"), [
    (DECEMBER_FILENAME, DECEMBER_LABEL),
    ("07.-10.12.2026.xlsx", "07.–09.12.2026г."),
])
def test_nested_ranges_require_complete_and_unambiguous_narrower_range(
    tmp_path, extra_sheets, reason, filename, caption
):
    path = write_workbook(
        tmp_path / filename,
        [
            (f"{day} декабря 2026", date(2026, 12, day), state)
            for day, state in [(7, "visible"), (8, "visible"), *extra_sheets]
        ],
    )
    downloader = ScheduleDownloader("https://source.test/", tmp_path)
    link = downloader.find_all_in_html(
        f'<table><tr><td><a href="/{path.name}">{caption}</a></td></tr></table>'
    )[0]
    with pytest.raises(ScheduleParseError, match=reason):
        ExcelScheduleParser().parse(path, caption=link.caption)


@pytest.mark.parametrize(("filename", "caption"), [
    (DECEMBER_FILENAME, "06.–09.12.2026г."),
    ("06.-09.12.2026.xlsx", "07.–09.12.2026г."),
])
def test_nested_ranges_ignore_hidden_sheet_within_wider_range(tmp_path, filename, caption):
    path = write_workbook(
        tmp_path / filename,
        [
            (f"{day} декабря 2026", date(2026, 12, day), "hidden" if day == 6 else "visible")
            for day in (6, 7, 8, 9)
        ],
    )
    downloader = ScheduleDownloader("https://source.test/", tmp_path)
    link = downloader.find_all_in_html(
        f'<table><tr><td><a href="/{path.name}">{caption}</a></td></tr></table>'
    )[0]
    parsed = ExcelScheduleParser().parse(path, caption=link.caption)
    assert parsed.dates == tuple(date(2026, 12, day) for day in (7, 8, 9))


@pytest.mark.parametrize("state,expected_days", [
    ("visible", (7, 8, 9, 10)), ("hidden", (7, 8, 9)),
])
@pytest.mark.parametrize("filename,caption", [
    (DECEMBER_FILENAME, DECEMBER_LABEL),
    ("07.-10.12.2026.xlsx", "07.–09.12.2026г."),
])
def test_nested_ranges_use_wider_scope_only_when_visible_sheets_confirm_it(tmp_path, state, expected_days, filename, caption):
    path = write_workbook(tmp_path / filename, [
        (f"{day:02}.12.2026", date(2026, 12, day), state if day == 10 else "visible")
        for day in range(7, 11)
    ])
    link = ScheduleDownloader("https://source.test/", tmp_path).find_all_in_html(
        f'<table><tr><td><a href="/{filename}">{caption}</a></td></tr></table>'
    )[0]
    parsed = ExcelScheduleParser().parse(path, caption=link.caption)
    assert parsed.dates == tuple(date(2026, 12, day) for day in expected_days)


@pytest.mark.parametrize("last_day", [9, 10])
def test_partially_overlapping_ranges_require_one_corroborated_scope(tmp_path, last_day):
    path = write_workbook(tmp_path / DECEMBER_FILENAME, [
        (f"{day:02}.12.2026", date(2026, 12, day), "visible") for day in range(7, last_day + 1)
    ])
    caption = PublicationCaption(((date(2026, 12, 8), date(2026, 12, 10)),))
    if last_day == 9:
        assert ExcelScheduleParser().parse(path, caption=caption).dates == tuple(date(2026, 12, day) for day in range(7, 10))
    else:
        with pytest.raises(ScheduleParseError, match="Пересекающиеся диапазоны"):
            ExcelScheduleParser().parse(path, caption=caption)


def test_previous_month_caption_can_cross_calendar_year(tmp_path):
    days = (date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 2))
    path = write_workbook(tmp_path / "30.12.-02.01.2027.xlsx", [
        (f"{day:%d.%m.%Y} г.", day, "visible") for day in days
    ])
    caption = PublicationCaption(((date(2026, 11, 30), date(2026, 12, 2)),))
    assert ExcelScheduleParser().parse(path, caption=caption).dates == days


@pytest.mark.parametrize("caption_day", [date(2026, 12, 20), date(2025, 12, 21)])
def test_disjoint_caption_typo_can_be_resolved_by_printed_day_heading(tmp_path, caption_day):
    day = date(2026, 12, 21)
    path = write_workbook(tmp_path / "21.12.2026.xlsx", [("21 декабря 2026", day, "visible")])
    workbook = load_workbook(path)
    workbook.active["G2"] = "Расписание учебных занятий на 21 декабря 2026 учебного года"
    workbook.save(path)
    workbook.close()
    caption = PublicationCaption(((caption_day, caption_day),))
    parsed = ExcelScheduleParser().parse(path, caption=caption)
    assert parsed.dates == (day,)
    with pytest.raises(ScheduleParseError, match="не подтверждают диапазон"):
        ExcelScheduleParser().parse(path, caption=PublicationCaption(((date(2026, 12, 22),) * 2,)))

    workbook = load_workbook(path)
    workbook.active["G2"] = "Расписание учебных занятий на 22 декабря 2026 учебного года"
    workbook.save(path)
    workbook.close()
    with pytest.raises(ScheduleParseError, match="дата в заголовке расписания не подтверждена"):
        ExcelScheduleParser().parse(path, caption=caption)


@pytest.mark.parametrize("template_title", ["Шаблон", "31.02.2026"])
def test_undated_hidden_template_does_not_block_corroborated_publication(tmp_path, template_title):
    day = date(2026, 12, 21)
    path = write_workbook(tmp_path / "21.12.2026.xlsx", [
        ("21.12.2026", day, "visible"), (template_title, date(2026, 12, 18), "hidden"),
    ])
    for caption in (PublicationCaption(), PublicationCaption(((date(2026, 11, 21),) * 2,))):
        assert ExcelScheduleParser().parse(path, caption=caption).dates == (day,)


@pytest.mark.asyncio
async def test_aligned_caption_rechecks_legacy_snapshot_and_retains_hidden_day(system, tmp_path):
    first, second = date(2026, 12, 14), date(2026, 12, 15)
    path = write_workbook(tmp_path / "14.-15.12.2026.xlsx", [
        (f"{day:%d.%m.%Y}", day, "visible") for day in (first, second)
    ])
    old_parsed = ExcelScheduleParser().parse(path)
    workbook = load_workbook(path)
    workbook.worksheets[0].sheet_state = "hidden"
    workbook.save(path)
    workbook.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    system.repository.reconcile_publications([
        PublicationInput(f"https://source.test/{path.name}", f"{digest}:{first}:{second}", old_parsed),
    ])
    active_before, _, deliveries_before = active_and_outbox(system.repository)
    system.source.links = [(path.name, "14.–15.12.2026г.")]
    system.source.files[path.name] = path.read_bytes()
    await system.automatic()
    system.notifier.notify_admins_error.assert_not_awaited()
    result = system.notifier.notify_import.await_args.args[0]
    assert result.parsed.dates == (second,)
    assert result.changes == ()
    active, _, deliveries = after = active_and_outbox(system.repository)
    assert active[0] == active_before[0]
    assert deliveries == deliveries_before
    assert await system.manual() == "Новых файлов нет."
    assert active_and_outbox(system.repository) == after


@pytest.mark.parametrize("states", [("visible", "hidden", "visible"), ("hidden", "hidden", "hidden")])
def test_agreeing_filename_rejects_unconfirmed_visible_scope(tmp_path, states):
    sheets = [(f"{day}.12.2026", date(2026, 12, day), state) for day, state in zip((7, 8, 9), states, strict=True)]
    # Excel itself requires at least one visible tab, even if it is outside the publication.
    sheets.append(("10.12.2026", date(2026, 12, 10), "visible"))
    path = write_workbook(tmp_path / DECEMBER_FILENAME, sheets)
    with pytest.raises(ScheduleParseError, match="Скрытые листы"):
        ExcelScheduleParser().parse(path)


@pytest.mark.asyncio
async def test_invalid_filename_requires_caption_and_visible_worksheets(system, tmp_path):
    filename = "schedule.xlsx"
    path = write_workbook(tmp_path / filename, [
        ("23.11.2026 г.", MONDAY, "visible"),
        ("24.11.2026", date(2026, 11, 24), "hidden"),
    ])
    system.source.links = [(filename, LABEL)]
    system.source.files[filename] = path.read_bytes()
    await system.automatic()
    system.notifier.notify_admins_error.assert_not_awaited()
    assert system.repository.published_dates() == [MONDAY]
    before = active_and_outbox(system.repository)
    assert await system.manual() == "Новых файлов нет."

    workbook = load_workbook(path)
    workbook.worksheets[1].sheet_state = "visible"
    workbook.save(path)
    workbook.close()
    system.source.files[filename] = path.read_bytes()
    assert "PARSE_ERROR" in await system.manual()
    assert active_and_outbox(system.repository) == before


def test_caption_recovery_checks_the_layout(incident_workbook, tmp_path):
    workbook = load_workbook(incident_workbook)
    workbook.active["A6"] = "Четверг"
    workbook.save(incident_workbook)
    workbook.close()
    downloader = ScheduleDownloader("https://source.test/", tmp_path)
    link = downloader.find_all_in_html(
        f'<table><tr><td><a href="/{MISNAMED}">{LABEL}</a></td></tr></table>'
    )[0]
    with pytest.raises(ScheduleParseError, match="блок дня не найден"):
        ExcelScheduleParser().parse(incident_workbook, caption=link.caption)


def test_unrecognized_dated_caption_is_not_treated_as_a_neutral_label(
    incident_workbook, tmp_path
):
    downloader = ScheduleDownloader("https://source.test/", tmp_path)
    link = downloader.find_all_in_html(
        f'<table><tr><td><a href="/{CORRECTED}">23.11 или 24.11.2026</a></td></tr></table>'
    )[0]
    with pytest.raises(ScheduleParseError, match="Неоднозначные даты"):
        ExcelScheduleParser().parse(
            incident_workbook,
            source_filename=link.filename,
            caption=link.caption,
        )


def test_no_sheets_diagnostic_includes_calendar_and_layout_failures(tmp_path):
    path = tmp_path / "23.11.2026.xlsx"
    workbook = Workbook()
    workbook.active.title = "23 ноября 2026"
    workbook.create_sheet("24 ноября 2026")
    workbook.create_sheet("Название скрыто в диагностике")
    sheet = workbook.create_sheet("23.11.2026")
    sheet["C4"] = "ПД-12"
    workbook.save(path)
    workbook.close()

    with pytest.raises(
        ScheduleParseError, match="No schedule sheets were parsed"
    ) as caught:
        ExcelScheduleParser().parse(path)
    details = str(caught.value)
    assert "Файл: 23.11.2026.xlsx" in details
    assert "2026-11-24" in details
    assert "дата вне диапазона" in details
    assert "группы не найдены" in details
    assert "блок дня не найден" in details
    assert "дата не распознана" in details
    assert "Название скрыто" not in details
