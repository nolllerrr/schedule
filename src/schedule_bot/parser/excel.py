from __future__ import annotations

import re
from collections import Counter
from dataclasses import replace
from datetime import date, time, timedelta
from pathlib import Path
from typing import Iterable

from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from schedule_bot.parser.diagnostics import (
    DateRange, PublicationCaption, ScheduleParseError as ScheduleParseError,
    WorkbookDiagnostic, format_date_range,
)
from schedule_bot.parser.workbook import (
    ValueWorksheet as Worksheet, WorkbookLimits, WorkbookValues,
)

from schedule_bot.domain import Lesson, LessonSegment, ParsedSchedule


_WORKBOOK_ERRORS = (ValueError, BadZipFile, ParseError, KeyError, IndexError, TypeError, OverflowError)

RUSSIAN_MONTHS = {
    "января": 1,
    "февраля": 2,
    "марта": 3,
    "апреля": 4,
    "мая": 5,
    "июня": 6,
    "июля": 7,
    "августа": 8,
    "сентября": 9,
    "октября": 10,
    "ноября": 11,
    "декабря": 12,
}

WEEKDAYS = {
    0: "понедельник",
    1: "вторник",
    2: "среда",
    3: "четверг",
    4: "пятница",
    5: "суббота",
    6: "воскресенье",
}

WEEKDAY_ALIASES = {
    "понедельник": "понедельник",
    "вторник": "вторник",
    "вторинк": "вторник",
    "среда": "среда",
    "четверг": "четверг",
    "пятница": "пятница",
    "суббота": "суббота",
    "воскресенье": "воскресенье",
}

GROUP_PATTERN = re.compile(r"^[А-ЯЁA-Z]{1,4}\s*-\s*\d{1,3}$", re.IGNORECASE)
LESSON_PATTERN = re.compile(r"^(?P<number>\d+)(?:\s*-\s*я)?\s*пара$", re.IGNORECASE)
CLASS_HOUR_PATTERN = re.compile(r"^(?:кл\.?|класс\.?|классный)\s*час$", re.IGNORECASE)
TIME_PATTERN = re.compile(
    r"(?P<start>\d{1,2}[.:]\d{2})\s*[-‐‑‒–—−]\s*(?P<end>\d{1,2}[.:]\d{2})"
)
DATE_RANGE_DASHES = str.maketrans("‐‑‒–—−", "------")
type ControlOverrides = dict[tuple[int, int], str]
type ControlSignature = tuple[str, object] | None


def normalize_text(value: object) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value).replace("\xa0", " ")).strip()


def normalize_group(value: object) -> str:
    text = normalize_text(value).upper().translate(DATE_RANGE_DASHES)
    return re.sub(r"\s*-\s*", "-", text)


def parse_filename_date_range(filename: str, *, exact: bool = False) -> DateRange:
    stem = Path(filename).stem
    name = stem.translate(DATE_RANGE_DASHES)
    match_date = re.fullmatch if exact else re.search
    full = match_date(
        r"(?<![\d.])(?P<sd>\d{1,2})\.(?P<sm>\d{1,2})\.(?P<sy>\d{2,4})"
        r"\s*-\s*"
        r"(?P<ed>\d{1,2})\.(?P<em>\d{1,2})\.(?P<ey>\d{2,4})(?!\d)",
        name,
    )
    if full:
        sy = _expand_year(int(full.group("sy")))
        ey = _expand_year(int(full.group("ey")))
        return (
            date(sy, int(full.group("sm")), int(full.group("sd"))),
            date(ey, int(full.group("em")), int(full.group("ed"))),
        )

    partial = match_date(
        r"(?<![\d.])(?P<sd>\d{1,2})\.(?P<sm>\d{1,2})\.?\s*-\s*"
        r"(?P<ed>\d{1,2})\.(?P<em>\d{1,2})\.(?P<year>\d{2,4})(?!\d)",
        name,
    )
    if partial:
        year = _expand_year(int(partial.group("year")))
        start_month = int(partial.group("sm"))
        end_month = int(partial.group("em"))
        start_year = year - 1 if start_month > end_month else year
        return (
            date(start_year, start_month, int(partial.group("sd"))),
            date(year, end_month, int(partial.group("ed"))),
        )

    compact = match_date(
        r"(?<![\d.])(?P<sd>\d{1,2})\.?\s*-\s*(?P<ed>\d{1,2})\."
        r"(?P<month>\d{1,2})\.(?P<year>\d{2,4})(?!\d)",
        name,
    )
    if compact:
        year = _expand_year(int(compact.group("year")))
        month = int(compact.group("month"))
        start_day = int(compact.group("sd"))
        end_day = int(compact.group("ed"))
        end_date = date(year, month, end_day)
        # In a compact range the month belongs to the ending date. When the
        # starting day is larger, the range began in the previous month.
        start_month = (
            date(year, month, 1) - timedelta(days=1)
            if start_day > end_day
            else end_date
        )
        return (
            date(start_month.year, start_month.month, start_day),
            end_date,
        )

    # Preserve the original title punctuation when matching a single date.
    single = match_date(
        r"(?<![\d.\-])(?P<day>\d{1,2})\.(?P<month>\d{1,2})\."
        r"(?P<year>\d{2,4})(?!\d)",
        stem,
    )
    if single:
        # A complete endpoint of a malformed range cannot establish a single day.
        range_fragment = (
            re.search(r"\d\.*\s*(?:-\s*)+$", name[:single.start()])
            or re.match(r"\.*\s*(?:-\s*)+\d+(?:\.|\s*$)", name[single.end():])
        )
        if not range_fragment:
            lesson_date = date(
                _expand_year(int(single.group("year"))),
                int(single.group("month")),
                int(single.group("day")),
            )
            return lesson_date, lesson_date
    raise ScheduleParseError(
        f"Cannot determine the schedule date range from filename: {filename}"
    )


def parse_sheet_date(title: str, *, exact: bool = False) -> date | None:
    normalized = normalize_text(title).lower()
    if exact:
        normalized = re.sub(r"\s*(?:года|г\.?)$", "", normalized).strip()
    match_date = re.fullmatch if exact else re.search
    match = match_date(
        r"(?P<day>\d{1,2})\s+(?P<month>[а-яё]+)\s+(?P<year>\d{4})",
        normalized,
    )
    if match and match.group("month") in RUSSIAN_MONTHS:
        return date(
            int(match.group("year")),
            RUSSIAN_MONTHS[match.group("month")],
            int(match.group("day")),
        )
    numeric = match_date(
        r"(?P<day>\d{1,2})\.(?P<month>\d{1,2})\.(?P<year>\d{2,4})",
        normalized,
    )
    if numeric:
        return date(
            _expand_year(int(numeric.group("year"))),
            int(numeric.group("month")),
            int(numeric.group("day")),
        )
    return None


def _expand_year(value: int) -> int:
    return value + 2000 if value < 100 else value


class ExcelScheduleParser:
    def __init__(self, *, limits: WorkbookLimits | None = None) -> None:
        self.limits = limits or WorkbookLimits()

    def parse(
        self,
        path: str | Path,
        *,
        source_filename: str | None = None,
        caption: PublicationCaption = PublicationCaption(),
    ) -> ParsedSchedule:
        source_path = Path(path)
        filename = source_filename or source_path.name
        try:
            declared = parse_filename_date_range(filename)
            if declared[0] > declared[1]:
                raise ValueError("Invalid schedule date range in filename")
        except ValueError as error:
            if caption.single_range is None:
                raise ScheduleParseError(
                    "Cannot determine the schedule date range from filename",
                    diagnostic=WorkbookDiagnostic(filename, None, caption),
                ) from error
            declared = None
        diagnostic = WorkbookDiagnostic(filename, declared, caption)
        date_range = declared or caption.single_range
        assert date_range is not None
        try:
            with WorkbookValues(source_path, self.limits) as workbook:
                return self._parse_workbook(
                    workbook, filename, *date_range, caption=caption,
                    filename_confirmed=declared is not None,
                )
        except _WORKBOOK_ERRORS as error:
            if isinstance(error, ScheduleParseError):
                raise
            raise ScheduleParseError(
                f"Cannot read schedule workbook: {error}", diagnostic=diagnostic,
            ) from error

    @staticmethod
    def _resolve_date_range(
        workbook: WorkbookValues, diagnostic: WorkbookDiagnostic, declared: DateRange,
    ) -> tuple[DateRange, bool]:
        caption = diagnostic.caption
        if caption.single_range is None:
            raise ScheduleParseError("Неоднозначные даты в подписи ссылки", diagnostic=diagnostic)

        declared_start, declared_end = declared
        caption_start, caption_end = caption.single_range
        filename_unavailable = diagnostic.declared is None
        counts = Counter(day for day, _ in diagnostic.sheets)
        worksheets = [
            (day, reason, part in workbook.hidden_sheet_parts)
            for (_, part), (day, reason) in zip(workbook.sheets, diagnostic.sheets, strict=True)
        ]
        visible_days = {day for day, _, hidden in worksheets if day is not None and not hidden}
        month_gap = (
            (declared_start.year - caption_start.year) * 12
            + declared_start.month - caption_start.month
        )
        previous_month_caption = (
            month_gap == 1
            and declared_start.day == caption_start.day
            and caption_end < declared_start
            and declared_start in counts
        )
        filename_within_caption = caption_start <= declared_start and declared_end <= caption_end
        caption_within_filename = declared_start <= caption_start and caption_end <= declared_end
        nested = not filename_unavailable and (filename_within_caption or caption_within_filename)
        overlap = not filename_unavailable and max(declared_start, caption_start) <= min(declared_end, caption_end)
        confirm_filename = not filename_unavailable and (filename_within_caption or previous_month_caption)
        start, end = declared if confirm_filename else (caption_start, caption_end)
        confirm_heading = False
        if nested:
            wider = (min(declared_start, caption_start), max(declared_end, caption_end))
            extra_visible = any(wider[0] <= day <= wider[1] and not start <= day <= end for day in visible_days)
            if extra_visible and sum(wider[0] <= day <= wider[1] for day in counts if day is not None) == (wider[1] - wider[0]).days + 1:
                start, end = wider
                confirm_filename = wider == declared
        elif overlap:
            # Partial overlap can be resolved only when one whole advertised range
            # is visible and the other range has no visible extra date.
            candidates = [
                candidate for candidate, other in ((declared, caption.single_range), (caption.single_range, declared))
                if sum(candidate[0] <= day <= candidate[1] and counts[day] == 1 for day in visible_days)
                == (candidate[1] - candidate[0]).days + 1
                and not any(other[0] <= day <= other[1] and not candidate[0] <= day <= candidate[1] for day in visible_days)
            ]
            if len(candidates) == 1:
                start, end = candidates[0]
                confirm_filename = candidates[0] == declared
            else:
                raise ScheduleParseError(
                    "Пересекающиеся диапазоны имени и подписи не подтверждаются однозначно",
                    diagnostic=diagnostic,
                )
        elif not filename_unavailable and not previous_month_caption and caption_end < declared_start:
            # A different kind of caption typo can be resolved from the filename
            # only when the visible tabs and the printed daily headings agree.
            if (
                sum(declared_start <= day <= declared_end and counts[day] == 1 for day in visible_days)
                == (declared_end - declared_start).days + 1
                and all(declared_start <= day <= declared_end for day in visible_days)
                and not any(day is not None and caption_start <= day <= caption_end for day in counts)
            ):
                start, end = declared
                confirm_filename = True
                confirm_heading = True
        filename_match = "дата подтверждает диапазон в имени файла"
        outside_reason = (
            "лист вне диапазона в имени не является старым скрытым шаблоном"
            if confirm_filename else "лист вне подписи не является старым скрытым шаблоном"
        )
        visible_start, visible_end = start, end
        if previous_month_caption or nested:
            # Only the contiguous visible part of the declared range is published.
            selected_visible = [day for day in visible_days if start <= day <= end]
            if selected_visible:
                visible_start, visible_end = min(selected_visible), max(selected_visible)

        confirmed = 0
        rejected = False
        sheets = []
        for day, reason, hidden in worksheets:
            if day is None:
                if hidden and (previous_month_caption or overlap or filename_unavailable or confirm_heading) and reason in {
                    "пропущен: дата не распознана (скрытый лист)", "некорректная календарная дата скрытого листа",
                }:
                    reason = "пропущен скрытый шаблон без календарной даты"
                else:
                    rejected = True
            elif not filename_unavailable and not overlap and not confirm_filename and declared_start <= day <= declared_end:
                reason = filename_match
                rejected = True
            elif previous_month_caption and caption_start <= day <= caption_end:
                reason = "дата листа совпадает с подписью предыдущего месяца"
                rejected = True
            elif start <= day <= end:
                if counts[day] != 1:
                    reason = "дата листа повторяется"
                    rejected = True
                elif hidden and visible_start <= day <= visible_end:
                    reason = "лист скрыт"
                    rejected = True
                else:
                    confirmed += 1
                    if hidden:
                        reason = "скрытый лист за пределами видимой части диапазона"
                    else:
                        reason = filename_match if confirm_filename else "дата совпадает с подписью"
            elif previous_month_caption:
                # Neither a stale template nor a prepared worksheet for a future day
                # can extend the publication beyond its corroborated filename.
                reason = "пропущен: дата вне диапазона имени файла"
            elif overlap and (
                day < min(declared_start, caption_start) or day > max(declared_end, caption_end)
            ):
                reason = "пропущен: дата вне обоих диапазонов"
            elif overlap and hidden:
                reason = "скрытый лист за пределами подтверждённого диапазона"
            elif (filename_unavailable or confirm_heading) and hidden:
                reason = "скрытый лист за пределами подписи"
            elif not overlap and hidden and day < caption_start:
                reason = "старый скрытый лист шаблона"
            else:
                reason = outside_reason
                rejected = True
            sheets.append((day, reason))

        if rejected or confirmed != (end - start).days + 1:
            raise ScheduleParseError(
                "Подпись ссылки и имя файла расходятся, листы не подтверждают диапазон однозначно",
                diagnostic=replace(diagnostic, sheets=tuple(sheets)),
            )
        return (visible_start, visible_end), confirm_heading

    @staticmethod
    def _printed_date_matches(worksheet: Worksheet, header_row: int, sheet_date: date) -> bool:
        dates = []
        for row in range(1, header_row):
            for column in range(1, worksheet.max_column + 1):
                text = normalize_text(worksheet.cell(row, column).value).lower()
                match = re.fullmatch(r"расписание(?: учебных)? занятий\s+на\s+(.+)", text)
                if match:
                    title_date = re.sub(r"\s+(?:учебного\s+года|года|г\.?)$", "", match.group(1))
                    try:
                        dates.append(parse_sheet_date(title_date, exact=True))
                    except ValueError:
                        return False
        return bool(dates) and all(day == sheet_date for day in dates)

    @staticmethod
    def _visible_range(
        workbook: WorkbookValues, diagnostic: WorkbookDiagnostic, declared: DateRange,
    ) -> DateRange:
        start, end = declared
        target = [
            (day, part in workbook.hidden_sheet_parts)
            for (_, part), (day, _) in zip(workbook.sheets, diagnostic.sheets, strict=True)
            if day is not None and start <= day <= end
        ]
        if not any(hidden for _, hidden in target):
            return declared
        visible = [day for day, hidden in target if not hidden]
        if (
            not visible or len(target) != (end - start).days + 1
            or len({day for day, _ in target}) != len(target)
            or len(visible) != (max(visible) - min(visible)).days + 1
        ):
            raise ScheduleParseError(
                "Скрытые листы не позволяют однозначно определить видимую часть публикации",
                diagnostic=diagnostic,
            )
        return min(visible), max(visible)

    def _parse_workbook(
        self,
        workbook: WorkbookValues,
        filename: str,
        start_date: date,
        end_date: date,
        *,
        caption: PublicationCaption = PublicationCaption(),
        filename_confirmed: bool = True,
    ) -> ParsedSchedule:
        declared = (start_date, end_date)
        recovering = not filename_confirmed or caption.conflicts_with(declared)
        sheets = []
        invalid_calendar_date = False
        for title, part in workbook.sheets:
            hidden = part in workbook.hidden_sheet_parts
            try:
                day = parse_sheet_date(title, exact=recovering)
            except ValueError:
                if hidden:
                    sheets.append((None, "некорректная календарная дата скрытого листа"))
                else:
                    invalid_calendar_date = True
                    sheets.append((None, "некорректная календарная дата"))
            else:
                reason = "дата прочитана" if day is not None else "пропущен: дата не распознана"
                if recovering and day is None and hidden:
                    try:
                        loose_date = parse_sheet_date(title)
                    except ValueError:
                        reason = "некорректная календарная дата скрытого листа"
                    else:
                        if loose_date is None:
                            reason = "пропущен: дата не распознана (скрытый лист)"
                sheets.append((day, reason))
        diagnostic = WorkbookDiagnostic(filename, declared if filename_confirmed else None, caption, tuple(sheets))
        if invalid_calendar_date:
            raise ScheduleParseError("Некорректная дата листа", diagnostic=diagnostic)

        if recovering:
            (start_date, end_date), confirm_heading = self._resolve_date_range(workbook, diagnostic, declared)
        else:
            start_date, end_date = self._visible_range(workbook, diagnostic, declared)
            confirm_heading = False
        lessons: list[Lesson] = []
        parsed_dates: list[date] = []
        warnings: list[str] = []
        validation_errors: list[str] = []
        date_groups: dict[date, tuple[str, ...]] = {}
        confirmed_empty_dates: list[date] = []
        group_boundary_dates: list[date] = []
        for index, (title, part) in enumerate(workbook.sheets):
            sheet_date, _ = sheets[index]
            if sheet_date is None:
                warnings.append(
                    f"Лист {title!r} пропущен: дата не распознана"
                )
                continue
            if not start_date <= sheet_date <= end_date:
                sheets[index] = (sheet_date, "пропущен: дата вне диапазона")
                continue

            try:
                worksheet = workbook.read_sheet(title, part)
            except _WORKBOOK_ERRORS as error:
                sheets[index] = (sheet_date, "пропущен: не удалось прочитать лист")
                raise ScheduleParseError(
                    f"Cannot read schedule workbook: {error}",
                    diagnostic=replace(diagnostic, sheets=tuple(sheets)),
                ) from error

            header_row, group_columns = self._find_group_header(worksheet)
            if not group_columns:
                sheets[index] = (sheet_date, "пропущен: группы не найдены")
                validation_errors.append(
                    f"Лист {worksheet.title!r} пропущен: группы не найдены"
                )
                continue

            if confirm_heading and not self._printed_date_matches(worksheet, header_row, sheet_date):
                sheets[index] = (
                    sheet_date,
                    "дата подтверждает диапазон в имени файла, но дата в заголовке расписания не подтверждена",
                )
                raise ScheduleParseError(
                    "Подпись ссылки и имя файла расходятся, листы не подтверждают диапазон однозначно",
                    diagnostic=replace(diagnostic, sheets=tuple(sheets)),
                )

            group_boundary = self._find_group_boundary(worksheet, header_row)
            controls = self._mirror_controls(worksheet, group_columns, group_boundary)
            day_row = self._find_matching_day_row(worksheet, sheet_date, group_columns, controls)
            if day_row is None:
                sheets[index] = (sheet_date, "пропущен: блок дня не найден")
                validation_errors.append(
                    f"Лист {worksheet.title!r} пропущен: блок дня не найден"
                )
                continue

            if sheet_date in date_groups:
                validation_errors.append(f"Дата {sheet_date} повторяется на листах")
            date_groups[sheet_date] = tuple(group for _, group in group_columns)
            empty_confirmed = (
                normalize_text(worksheet['A1'].value).upper() == "ЗАНЯТИЙ НЕТ"
            )
            if empty_confirmed:
                confirmed_empty_dates.append(sheet_date)
            previous_errors = len(validation_errors)
            validation_errors.extend(
                self._validate_day_layout(
                    worksheet, header_row=header_row, day_row=day_row,
                    group_columns=group_columns, group_boundary=group_boundary,
                    empty_confirmed=empty_confirmed, controls=controls,
                )
            )
            parsed_dates.append(sheet_date)
            day_lessons = self._parse_day(
                worksheet,
                sheet_date=sheet_date,
                day_row=day_row,
                group_columns=group_columns,
                validation_errors=validation_errors,
                controls=controls,
            )
            lessons.extend(day_lessons)
            if not day_lessons and not empty_confirmed:
                validation_errors.append(f"День {sheet_date} не содержит занятий и отметки ЗАНЯТИЙ НЕТ")
            if (
                len(validation_errors) == previous_errors
                and group_boundary == group_columns[-1][0] + 4
            ):
                group_boundary_dates.append(sheet_date)
            reason = (
                "структура блока дня не прошла проверку"
                if len(validation_errors) > previous_errors else "блок дня распознан"
            )
            sheets[index] = (sheet_date, reason)
            stop_row = self._day_stop_row(worksheet, day_row, controls)
            if any(day_row <= row < stop_row for row, _ in controls):
                warnings.append(f"Лист {title!r}: часть обозначений восстановлена по зеркальной таблице звонков")
        if not parsed_dates:
            raise ScheduleParseError(
                "No schedule sheets were parsed",
                diagnostic=replace(diagnostic, sheets=tuple(sheets)),
            )
        if recovering:
            if validation_errors:
                raise ScheduleParseError(
                    "Листы публикации не прошли проверку структуры",
                    diagnostic=replace(diagnostic, sheets=tuple(sheets)),
                )
            name_range = format_date_range(declared) if filename_confirmed else "не распознан"
            warnings.append(
                f"Видимые листы подтверждают диапазон {format_date_range((start_date, end_date))}. "
                f"Диапазон имени файла: {name_range}. "
                f"В подписи ссылки — {format_date_range(caption.ranges[0])}."
            )
        elif (start_date, end_date) != declared:
            warnings.append(f"Скрытые листы пропущены, видимый диапазон: {format_date_range((start_date, end_date))}.")

        lessons.sort(
            key=lambda item: (item.lesson_date, item.group_name, item.position)
        )
        return ParsedSchedule(
            source_filename=filename,
            start_date=start_date,
            end_date=end_date,
            dates=tuple(sorted(set(parsed_dates))),
            lessons=tuple(lessons),
            warnings=tuple(warnings),
            date_groups=date_groups,
            validation_errors=tuple(validation_errors),
            confirmed_empty_dates=tuple(confirmed_empty_dates),
            group_boundary_dates=tuple(sorted(set(group_boundary_dates))),
        )

    def _find_group_header(
        self, worksheet: Worksheet
    ) -> tuple[int, list[tuple[int, str]]]:
        best: list[tuple[int, str]] = []
        best_row = 0
        for row in range(1, min(worksheet.max_row, 20) + 1):
            candidates: list[tuple[int, str]] = []
            for column in range(3, worksheet.max_column + 1):
                value = normalize_group(worksheet.cell(row, column).value)
                if value and GROUP_PATTERN.fullmatch(value):
                    candidates.append((column, value))
            if len(candidates) > len(best):
                best = candidates
                best_row = row
        return best_row, best

    @staticmethod
    def _find_group_boundary(worksheet: Worksheet, header_row: int) -> int | None:
        # The source's mirrored bell table starts immediately after the last group.
        return next(
            (
                column
                for column in range(3, worksheet.max_column)
                if normalize_text(
                    worksheet.cell(header_row, column).value
                ).casefold() == "группа"
                and normalize_text(
                    worksheet.cell(header_row, column + 1).value
                ).casefold() == "день недели"
            ),
            None,
        )

    @staticmethod
    def _control_value(worksheet: Worksheet, controls: ControlOverrides, row: int, column: int) -> object:
        return controls.get((row, column), worksheet.cell(row, column).value)

    @classmethod
    def _control_signature(cls, value: object) -> ControlSignature:
        label = normalize_text(value).translate(DATE_RANGE_DASHES)
        number = LESSON_PATTERN.fullmatch(label)
        if number:
            return "lesson", int(number.group("number"))
        if CLASS_HOUR_PATTERN.fullmatch(label):
            return "lesson", "class_hour"
        start, end = cls._parse_time(label)
        if start is not None and end is not None:
            return "clock", (start, end)
        return None

    def _mirror_controls(
        self, worksheet: Worksheet, group_columns: list[tuple[int, str]], boundary: int | None,
    ) -> ControlOverrides:
        if boundary != group_columns[-1][0] + 4 or boundary is None:
            return {}
        weekdays: dict[int, tuple[str | None, str | None]] = {}
        labels: dict[int, tuple[ControlSignature, ControlSignature]] = {}
        for row in range(1, worksheet.max_row + 1):
            left_day = WEEKDAY_ALIASES.get(normalize_text(worksheet.cell(row, 1).value).lower())
            right_day = WEEKDAY_ALIASES.get(normalize_text(worksheet.cell(row, boundary + 1).value).lower())
            left_label = self._control_signature(worksheet.cell(row, 2).value)
            right_label = self._control_signature(worksheet.cell(row, boundary).value)
            if (left_day and right_day and left_day != right_day) or (
                left_label and right_label and left_label != right_label
            ):
                return {}
            weekdays[row] = (left_day, right_day)
            labels[row] = (left_label, right_label)

        def agrees(row: int, kind: str) -> bool:
            left, right = labels.get(row, (None, None))
            return left is not None and left == right and left[0] == kind

        controls: ControlOverrides = {}
        for row, (left_day, right_day) in weekdays.items():
            if right_day and not left_day and (agrees(row, "lesson") or agrees(row + 1, "clock")):
                controls[row, 1] = right_day
            left_label, right_label = labels[row]
            if not left_label and right_label is not None:
                kind = right_label[0]
                if (kind == "lesson" and agrees(row + 1, "clock")) or (
                    kind == "clock" and agrees(row - 1, "lesson")
                ):
                    controls[row, 2] = normalize_text(worksheet.cell(row, boundary).value)
        return controls

    def _validate_day_layout(
        self,
        worksheet: Worksheet,
        *,
        header_row: int,
        day_row: int,
        group_columns: list[tuple[int, str]],
        group_boundary: int | None,
        empty_confirmed: bool,
        controls: ControlOverrides,
    ) -> list[str]:
        errors: list[str] = []
        groups = [group for _, group in group_columns]
        if len(groups) != len(set(groups)):
            errors.append(f"Лист {worksheet.title!r}: повторяются заголовки групп")
        # Each supported group occupies four columns, starting at column C.
        stop_row = self._day_stop_row(worksheet, day_row, controls)
        end_column = group_boundary if group_boundary is not None else worksheet.max_column + 1
        last_column = max(
            column for column in range(3, end_column)
            if normalize_text(worksheet.cell(header_row, column).value)
            or any(
                normalize_text(worksheet.cell(row, column).value)
                for row in range(day_row, stop_row)
            )
        )
        starts = {column for column, _ in group_columns}
        for column in range(3, last_column + 1, 4):
            if column not in starts:
                errors.append(
                    f"Лист {worksheet.title!r}: не распознан заголовок "
                    f"{worksheet.cell(header_row, column).coordinate}"
                )
        if any((column - 3) % 4 for column in starts):
            errors.append(f"Лист {worksheet.title!r}: изменена ширина блока группы")
        lesson_rows = tuple(self._lesson_rows_after(worksheet, day_row, controls))
        if any(right - left < 4 for left, right in zip(lesson_rows, lesson_rows[1:])):
            errors.append(f"Лист {worksheet.title!r}: пересекаются четырёхстрочные блоки пар")
        covered_rows = {
            row for lesson_row in lesson_rows for row in range(lesson_row, lesson_row + 4)
        }
        data_end = max(covered_rows, default=day_row - 1) + 1
        if not lesson_rows and not empty_confirmed:
            errors.append(f"Лист {worksheet.title!r}: блоки пар не распознаны")
        for row in range(day_row, stop_row):
            label = normalize_text(self._control_value(worksheet, controls, row, 2))
            has_content = any(
                normalize_text(worksheet.cell(row, column).value)
                for column in range(3, min(last_column + 4, end_column))
            )
            # Footnotes below the last pair may occupy group columns. An orphan
            # inside the pair grid or with its own clock row is schedule data.
            orphan_clock = TIME_PATTERN.search(label) or TIME_PATTERN.search(
                normalize_text(self._control_value(worksheet, controls, row + 1, 2))
            )
            if (
                row not in covered_rows
                and ((has_content and row < data_end) or orphan_clock)
            ) or (
                label and row not in lesson_rows
                and not TIME_PATTERN.search(label) and has_content
            ):
                errors.append(
                    f"Лист {worksheet.title!r}: не распознан блок пары в строке {row}"
                )
        return errors

    def _find_matching_day_row(
        self,
        worksheet: Worksheet,
        sheet_date: date,
        group_columns: list[tuple[int, str]],
        controls: ControlOverrides,
    ) -> int | None:
        expected = WEEKDAYS[sheet_date.weekday()]
        candidates: list[int] = []
        for row in range(1, worksheet.max_row + 1):
            label = normalize_text(self._control_value(worksheet, controls, row, 1)).lower()
            if WEEKDAY_ALIASES.get(label) == expected:
                candidates.append(row)
        if not candidates:
            return None
        return max(
            candidates,
            key=lambda row: self._day_content_score(
                worksheet, row=row, group_columns=group_columns, controls=controls,
            ),
        )

    def _day_content_score(
        self,
        worksheet: Worksheet,
        *,
        row: int,
        group_columns: list[tuple[int, str]],
        controls: ControlOverrides,
    ) -> int:
        score = 0
        for lesson_row in self._lesson_rows_after(worksheet, row, controls):
            for start_column, _ in group_columns:
                if any(
                    normalize_text(worksheet.cell(r, c).value)
                    for r in range(lesson_row, lesson_row + 4)
                    for c in range(start_column, start_column + 4)
                ):
                    score += 1
        return score

    def _lesson_rows_after(
        self, worksheet: Worksheet, day_row: int, controls: ControlOverrides,
    ) -> Iterable[int]:
        stop_row = self._day_stop_row(worksheet, day_row, controls)
        for row in range(day_row, stop_row):
            label = normalize_text(self._control_value(worksheet, controls, row, 2)).translate(DATE_RANGE_DASHES)
            if LESSON_PATTERN.fullmatch(label) or CLASS_HOUR_PATTERN.fullmatch(label):
                yield row

    def _day_stop_row(self, worksheet: Worksheet, day_row: int, controls: ControlOverrides) -> int:
        stop_row = min(worksheet.max_row + 1, day_row + 33)
        for row in range(day_row + 1, stop_row):
            label = normalize_text(self._control_value(worksheet, controls, row, 1)).lower()
            if label in WEEKDAY_ALIASES:
                stop_row = row
                break
        return stop_row

    def _parse_day(
        self,
        worksheet: Worksheet,
        *,
        sheet_date: date,
        day_row: int,
        group_columns: list[tuple[int, str]],
        validation_errors: list[str],
        controls: ControlOverrides,
    ) -> list[Lesson]:
        lessons: list[Lesson] = []
        for position, lesson_row in enumerate(
            self._lesson_rows_after(worksheet, day_row, controls), start=1
        ):
            lesson_label = normalize_text(self._control_value(worksheet, controls, lesson_row, 2)).translate(DATE_RANGE_DASHES)
            number_match = LESSON_PATTERN.fullmatch(lesson_label)
            lesson_number = int(number_match.group("number")) if number_match else None
            start_time, end_time = self._parse_time(
                self._control_value(worksheet, controls, lesson_row + 1, 2)
            )

            for start_column, group_name in group_columns:
                raw_data = self._raw_block(
                    worksheet,
                    row=lesson_row,
                    column=start_column,
                )
                subject_parts = self._values(
                    worksheet,
                    rows=range(lesson_row, lesson_row + 2),
                    columns=range(start_column, start_column + 3),
                )
                teacher_parts = self._values(
                    worksheet,
                    rows=range(lesson_row + 2, lesson_row + 4),
                    columns=range(start_column, start_column + 3),
                )
                room_parts = self._values(
                    worksheet,
                    rows=range(lesson_row, lesson_row + 2),
                    columns=(start_column + 3,),
                )
                if not subject_parts:
                    if teacher_parts or room_parts:
                        validation_errors.append(
                            f"Лист {worksheet.title!r}: у {group_name}, "
                            f"{lesson_label} есть преподаватель/аудитория без предмета"
                        )
                    continue

                subject = " / ".join(subject_parts)
                teacher = " / ".join(teacher_parts) or None
                room = self._format_room(room_parts)
                subgroup = self._detect_subgroup(subject)
                try:
                    segments = self._parse_segments(
                        worksheet, row=lesson_row, column=start_column,
                        subject_parts=subject_parts, teacher_parts=teacher_parts,
                    )
                except ValueError as error:
                    validation_errors.append(
                        f"Лист {worksheet.title!r}: у {group_name}, "
                        f"{lesson_label}: {error}"
                    )
                    segments = ()
                lessons.append(
                    Lesson(
                        lesson_date=sheet_date,
                        group_name=group_name,
                        position=position,
                        lesson_label=lesson_label,
                        lesson_number=lesson_number,
                        start_time=start_time,
                        end_time=end_time,
                        subject=subject,
                        teacher=teacher,
                        room=room,
                        subgroup=subgroup,
                        raw_data=raw_data,
                        segments=segments,
                    )
                )
        return lessons

    def _parse_segments(
        self, worksheet: Worksheet, *, row: int, column: int,
        subject_parts: list[str], teacher_parts: list[str],
    ) -> tuple[LessonSegment, ...]:
        """Accept two explicit subgroup lanes; never zip independent values."""
        markers = self._detect_subgroup(" / ".join(subject_parts))
        if markers != "1,2":
            if len(teacher_parts) > 1:
                raise ValueError("неоднозначная связь нескольких преподавателей")
            return ()

        subjects = self._block_entries(
            worksheet, rows=range(row, row + 2),
            columns=range(column, column + 3),
        )
        if len(subjects) != 2 or {
            self._detect_subgroup(value) for _, _, value in subjects
        } != {"1", "2"}:
            raise ValueError("подгруппы требуют двух отдельных помеченных предметов")

        first, second = subjects
        if first[1] == second[1] and {first[0], second[0]} == {row, row + 1}:
            # Each subject row maps to the same teacher/room row below it.
            subjects.sort()
            teachers = self._lane_values(
                worksheet, rows=range(row + 2, row + 4),
                columns=range(column, column + 3), axis="row",
                lanes=((row + 2, row + 2), (row + 3, row + 3)),
            )
            rooms = self._lane_values(
                worksheet, rows=range(row, row + 2),
                columns=(column + 3,), axis="row",
                lanes=((row, row), (row + 1, row + 1)),
            )
            rooms = tuple(self._format_room([value]) if value else None for value in rooms)
            for subject_row, subject_column, _ in subjects:
                bounds = worksheet.cell_bounds(subject_row, subject_column)
                if (
                    bounds[1] != subject_row or bounds[3] != subject_row
                    or bounds[0] < column or bounds[2] > column + 2
                ):
                    raise ValueError("объединение предмета пересекает подгруппы")
        elif first[0] == second[0] and first[1] != second[1]:
            subjects.sort(key=lambda entry: entry[1])
            if subjects[0][1] != column:
                raise ValueError("не распознаны границы столбцов подгрупп")
            split = subjects[1][1]
            lanes = ((column, split - 1), (split, column + 2))
            for (subject_row, subject_column, _), (left, right) in zip(subjects, lanes):
                bounds = worksheet.cell_bounds(subject_row, subject_column)
                if (
                    bounds[0] < left or bounds[2] > right
                    or bounds[1] < row or bounds[3] > row + 1
                ):
                    raise ValueError("объединение предмета пересекает подгруппы")
            teachers = self._lane_values(
                worksheet, rows=range(row + 2, row + 4),
                columns=range(column, column + 3), axis="column", lanes=lanes,
            )
            room_entries = self._block_entries(
                worksheet, rows=range(row, row + 2), columns=(column + 3,),
            )
            if not room_entries:
                rooms = (None, None)
            elif len(room_entries) == 1:
                room_row, room_column, room_value = room_entries[0]
                bounds = worksheet.cell_bounds(room_row, room_column)
                if bounds != (column + 3, row, column + 3, row + 1):
                    raise ValueError("аудитория не связана с горизонтальными подгруппами")
                rooms = (self._format_room([room_value]),) * 2
            else:
                raise ValueError("аудитории не связаны с горизонтальными подгруппами")
        else:
            raise ValueError("неоднозначная геометрия параллельных подгрупп")

        segments = tuple(
            LessonSegment(
                subject=value, teacher=teachers[index], room=rooms[index],
                subgroup=self._detect_subgroup(value),
            )
            for index, (_, _, value) in enumerate(subjects)
        )
        return tuple(sorted(segments, key=lambda part: part.subgroup or ""))

    @staticmethod
    def _block_entries(
        worksheet: Worksheet, *, rows: Iterable[int], columns: Iterable[int],
    ) -> list[tuple[int, int, str]]:
        return [
            (row, column, value)
            for row in rows for column in columns
            if (value := normalize_text(worksheet.cell(row, column).value))
        ]

    def _lane_values(
        self, worksheet: Worksheet, *, rows: Iterable[int],
        columns: Iterable[int], axis: str,
        lanes: tuple[tuple[int, int], tuple[int, int]],
    ) -> tuple[str | None, str | None]:
        rows, columns = tuple(rows), tuple(columns)
        result: list[list[str]] = [[], []]
        for row, column, value in self._block_entries(
            worksheet, rows=rows, columns=columns,
        ):
            left, top, right, bottom = worksheet.cell_bounds(row, column)
            if (
                left < min(columns) or right > max(columns)
                or top < min(rows) or bottom > max(rows)
            ):
                raise ValueError("объединение пересекает границы поля подгруппы")
            first, last = (top, bottom) if axis == "row" else (left, right)
            for index, (lane_first, lane_last) in enumerate(lanes):
                if first <= lane_last and last >= lane_first:
                    if value not in result[index]:
                        result[index].append(value)
        if any(len(values) > 1 for values in result):
            raise ValueError("несколько значений без однозначной связи с подгруппой")
        return (
            result[0][0] if result[0] else None,
            result[1][0] if result[1] else None,
        )

    @staticmethod
    def _parse_time(value: object) -> tuple[str | None, str | None]:
        match = TIME_PATTERN.search(normalize_text(value))
        if not match:
            return None, None
        try:
            start = ExcelScheduleParser._normalize_clock(match.group("start"))
            end = ExcelScheduleParser._normalize_clock(match.group("end"))
            if time.fromisoformat(start) < time.fromisoformat(end):
                return start, end
        except ValueError:
            pass
        return None, None

    @staticmethod
    def _normalize_clock(value: str) -> str:
        hour, minute = re.split(r"[.:]", value)
        return f"{int(hour):02d}:{int(minute):02d}"

    @staticmethod
    def _values(
        worksheet: Worksheet,
        *,
        rows: Iterable[int],
        columns: Iterable[int],
    ) -> list[str]:
        result: list[str] = []
        for row in rows:
            for column in columns:
                value = normalize_text(worksheet.cell(row, column).value)
                if value and value not in result:
                    result.append(value)
        return result

    @staticmethod
    def _raw_block(
        worksheet: Worksheet, *, row: int, column: int
    ) -> dict[str, str]:
        result: dict[str, str] = {}
        for current_row in range(row, row + 4):
            for current_column in range(column, column + 4):
                cell = worksheet.cell(current_row, current_column)
                value = normalize_text(cell.value)
                if value:
                    result[cell.coordinate] = value
        return result

    @staticmethod
    def _format_room(parts: list[str]) -> str | None:
        if not parts:
            return None
        compact = "".join(part.replace(" ", "").lower() for part in parts)
        if compact in {"сп/з", "сп/зал", "спортзал"}:
            return "спортзал"
        if len(parts) == 2 and parts[0].endswith("/"):
            return parts[0] + parts[1]
        return " / ".join(parts)

    @staticmethod
    def _detect_subgroup(subject: str) -> str | None:
        found = sorted(
            set(
                re.findall(
                    r"\b([12])\s*п\s*/?\s*гр\.?",
                    subject,
                    flags=re.IGNORECASE,
                )
            )
        )
        return ",".join(found) or None
