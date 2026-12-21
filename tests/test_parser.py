from datetime import date
from pathlib import Path

import pytest
from openpyxl import Workbook

from schedule_bot.parser.excel import (
    ExcelScheduleParser,
    ScheduleParseError,
    normalize_group,
    parse_filename_date_range,
)


@pytest.mark.parametrize("filename", [
    "21.-23.09.2026.xlsx",
    "21-23.09.2026.xlsx",
    "21.–23.09.2026.xlsx",
    "Расписание 21 — 23.09.2026.xlsx",
])
def test_compact_filename_date_range(filename: str) -> None:
    assert parse_filename_date_range(filename) == (
        date(2026, 9, 21),
        date(2026, 9, 23),
    )


def test_compact_filename_date_range_across_months() -> None:
    assert parse_filename_date_range("28.-01.10.2026.xlsx") == (
        date(2026, 9, 28),
        date(2026, 10, 1),
    )
    assert parse_filename_date_range("30.-02.01.2027.xlsx") == (
        date(2026, 12, 30),
        date(2027, 1, 2),
    )


@pytest.mark.parametrize("separator", ["-", " – ", "—", "−"])
def test_full_filename_date_range(separator: str) -> None:
    assert parse_filename_date_range(f"14.09.26{separator}18.09.26.xlsx") == (
        date(2026, 9, 14),
        date(2026, 9, 18),
    )


@pytest.mark.parametrize("filename", [
    "05.10.2026.xlsx", "05.10.26.xlsx", "Расписание–05.10.2026.xlsx",
])
def test_single_day_filename(filename: str) -> None:
    assert parse_filename_date_range(filename) == (date(2026, 10, 5),) * 2


@pytest.mark.parametrize("filename", [
    "28.09.-02.10.2026.xlsx", "28.09-02.10.2026.xlsx", "28.09–02.10.2026.xlsx",
])
def test_filename_range_with_shared_year(filename: str) -> None:
    assert parse_filename_date_range(filename) == (
        date(2026, 9, 28), date(2026, 10, 2),
    )


def test_filename_range_with_shared_year_across_new_year() -> None:
    assert parse_filename_date_range("30.12.-02.01.2027.xlsx") == (
        date(2026, 12, 30), date(2027, 1, 2),
    )


@pytest.mark.parametrize("filename", [
    "007 - 09.12.2026.xlsx",
    "007-09.12.2026.xlsx",
    "007–09.12.2026.xlsx",
    "07--09.12.2026.xlsx",
    "07––09.12.2026.xlsx",
    "07.12.2026 -- 09.12.2026.xlsx",
    "07.12.2026 — 09.12.xlsx",
    "07.12.2026 — 09.12.20260.xlsx",
    "07.-09.12.20260.xlsx",
])
def test_malformed_filename_range_is_not_parsed_as_one_day(filename: str) -> None:
    with pytest.raises(ScheduleParseError):
        parse_filename_date_range(filename)


def test_group_normalization() -> None:
    assert normalize_group(" Т -21 ") == "Т-21"
    assert normalize_group(" ИС –22 ") == "ИС-22"


def mirrored_workbook(tmp_path: Path) -> tuple[Workbook, Path]:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "21 декабря 2026"
    for cell, value in {
        "C4": "ИС–22", "G4": "Группа", "H4": "День недели",
        "A6": "Понедельник", "H6": "Понедельник",
        "B6": "1 пара", "G6": "1 пара", "B7": "09.00-10.30", "G7": "09.00-10.30",
        "C6": "Первый предмет", "C8": "Преподаватель",
        "B10": "2 пара", "G10": "2 пара", "B11": "10.50-12.20", "G11": "10.50-12.20",
        "C10": "Второй предмет", "C12": "Преподаватель",
    }.items():
        sheet[cell] = value
    return workbook, tmp_path / "21.12.2026.xlsx"


@pytest.mark.parametrize(("cell", "value"), [
    ("A6", "Понеделник"), ("B6", None), ("B6", "1 урок"), ("B7", "99:99-10:30"),
])
def test_missing_control_recovers_from_corresponding_mirrored_cell(tmp_path, cell, value):
    book, path = mirrored_workbook(tmp_path)
    book.active[cell] = value
    book.save(path)
    book.close()
    parsed = ExcelScheduleParser().parse(path)
    assert not parsed.validation_errors
    assert [lesson.lesson_number for lesson in parsed.lessons] == [1, 2]
    assert [lesson.group_name for lesson in parsed.lessons] == ["ИС-22", "ИС-22"]
    assert parsed.lessons[0].start_time == "09:00"
    assert any("зеркальной таблице" in warning for warning in parsed.warnings)


def test_disagreeing_mirror_cannot_recover_missing_pair(tmp_path):
    book, path = mirrored_workbook(tmp_path)
    book.active["B6"] = None
    book.active["G10"] = "3 пара"
    book.save(path)
    book.close()
    parsed = ExcelScheduleParser().parse(path)
    assert parsed.validation_errors
    assert any("не распознан блок пары" in error for error in parsed.validation_errors)


def test_typographic_slot_labels_and_bad_clock_are_supported_without_inventing_time(tmp_path):
    book, path = mirrored_workbook(tmp_path)
    sheet = book.active
    sheet["B6"] = "1‑я пара"
    sheet["B7"] = "09.00−10.30"
    sheet["B10"] = "Классный час"
    sheet["B11"] = "99.99-12.20"
    for row in (4, 6, 7, 10, 11):
        sheet.cell(row, 7).value = None
        sheet.cell(row, 8).value = None
    book.save(path)
    book.close()
    parsed = ExcelScheduleParser().parse(path)
    assert not parsed.validation_errors
    assert [(lesson.lesson_number, lesson.start_time, lesson.end_time) for lesson in parsed.lessons] == [
        (1, "09:00", "10:30"), (None, None, None),
    ]


def test_workbook_is_limited_by_filename_range(schedule_workbook: Path) -> None:
    parsed = ExcelScheduleParser().parse(schedule_workbook)

    assert parsed.dates == (
        date(2026, 9, 21),
        date(2026, 9, 22),
        date(2026, 9, 23),
    )
    assert len(parsed.groups) == 4
    assert "Т-21" in parsed.groups
    assert all(parsed.start_date <= lesson.lesson_date <= parsed.end_date for lesson in parsed.lessons)


def test_first_lesson_for_pd12(schedule_workbook: Path) -> None:
    parsed = ExcelScheduleParser().parse(schedule_workbook)
    lesson = next(
        item
        for item in parsed.lessons
        if item.lesson_date == date(2026, 9, 22)
        and item.group_name == "ПД-12"
        and item.lesson_number == 1
    )

    assert lesson.start_time == "09:00"
    assert lesson.end_time == "10:30"
    assert lesson.subject == "Теория гос. и права"
    assert lesson.teacher == "Булаева В.В."
    assert lesson.room == "43"


def test_template_data_outside_matching_day_is_ignored(
    schedule_workbook: Path,
) -> None:
    parsed = ExcelScheduleParser().parse(schedule_workbook)

    monday_pd12 = [
        item
        for item in parsed.lessons
        if item.lesson_date == date(2026, 9, 21) and item.group_name == "ПД-12"
    ]
    assert monday_pd12
    assert monday_pd12[0].subject.startswith("МДК.01.03")
    assert all("Экономика организ." not in item.subject for item in monday_pd12)
