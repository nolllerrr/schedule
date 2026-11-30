"""Render complete before/after notification snapshots with the schedule typography."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from io import BytesIO

from PIL import Image

from schedule_bot.card_renderer import (
    ACCENT, MUTED, SLOT_COUNT, WHITE, CardNotSupported, _Canvas, _Typography,
    _field, _time, _time_label,
)
from schedule_bot.domain import Lesson, ScheduleChange
from schedule_bot.notification_content import MAX_DAY_LESSONS
from schedule_bot.presentation import RUSSIAN_MONTHS, RUSSIAN_WEEKDAYS


TEMPLATE_VERSION = "change-cards-v2"
MAX_CHANGES = 6
STYLES = {
    "modified": ("Пара изменилась", "#E7C586", "#353225"),
    "added": ("Добавлена пара", "#83DFB5", "#18372F"),
    "removed": ("Пара убрана", "#EAA6A5", "#3A282D"),
    "moved": ("Перенос пары", "#9BC9EF", "#203346"),
}
_COLUMN_LEFTS = (56, 552)
_COLUMN_WIDTH = 472
_CELL_PADDING = 24
_DAY_TOP = 352
_ROW_GAP = 12
_MAX_DAY_ROWS = 22
_MAX_IMAGE_HEIGHT = 4800

type _LessonKey = tuple[str, int]
type _RowKey = tuple[int, bool, str, int]
type _CellLine = tuple[int, str, int, str, bool]


def _text(c: _Canvas, x: int, y: int, value: str, *, size: int = 30,
          color: str = WHITE, bold: bool = False, lines: int = 1) -> None:
    wrapped, _, fitted = c.typeface.fit(
        value, 408, sizes=range(size, 23, -1), bold=bold,
        lines=lines, max_height=lines * (size + 4),
    )
    for index, line in enumerate(wrapped):
        c.text(x, y + index * (fitted + 4), line, fitted, color, bold)


def _panel(c: _Canvas, left: int, top: int, lesson: Lesson | None, *,
           label: str, color: str, tint: str, show_position: bool) -> None:
    c.box((left, top, left + 472, top + 480), 24, tint)
    x = left + 32
    _text(c, x, top + 28, label, size=26, color=color, bold=True)
    if lesson is None:
        _text(c, x, top + 176, "Нет занятия", size=36, color=MUTED)
        return
    parts = lesson.effective_segments()
    if len(parts) != 1:
        raise CardNotSupported("Параллельные подгруппы доступны полным текстом.")
    part = parts[0]
    heading = _field(lesson.lesson_label) or "Занятие"
    if lesson.lesson_number is not None and str(lesson.lesson_number) not in heading:
        heading += f" · пара {lesson.lesson_number}"
    if show_position:
        heading += f" · позиция {lesson.position}"
    _text(c, x, top + 72, heading, size=28, color=color, lines=2)
    _text(c, x, top + 144, _field(part.subject) or "Предмет не указан",
          size=36, bold=True, lines=3)
    _text(c, x, top + 264, _field(part.teacher) or "Преподаватель не указан",
          size=28, color=MUTED, lines=2)
    _text(c, x, top + 332, "Аудитория: " + (_field(part.room) or "не указана"),
          size=28, lines=2)
    start, end = _time(lesson.start_time), _time(lesson.end_time)
    time = f"{start}–{end}" if start and end else (
        f"с {start}" if start else f"до {end}" if end else "Время не указано"
    )
    _text(c, x, top + 402, time, size=32, color=color, bold=True)
    if part.subgroup:
        _text(c, x, top + 444, "Подгруппа: " + (_field(part.subgroup) or "не указана"), size=24)


def _day_header(c: _Canvas, target: str, lesson_date: date) -> None:
    c.text(56, 52, "schedule", 43, bold=True)
    c.fitted_text(56, 132, "Расписание изменилось", 968,
                  sizes=range(64, 45, -1), bold=True)
    c.text(56, 220, f"{lesson_date.day} {RUSSIAN_MONTHS[lesson_date.month]} · "
           f"{RUSSIAN_WEEKDAYS[lesson_date.weekday()]}", 30, ACCENT)
    c.fitted_text(56, 266, target, 968, sizes=range(32, 23, -1), color=MUTED)


def _validate_changes(changes: Sequence[ScheduleChange], *, role: str, target: str,
                      lesson_date: date) -> None:
    for change in changes:
        if change.kind not in STYLES:
            raise CardNotSupported("Неизвестный вид изменения.")
        if ((change.kind == "added" and (change.before is not None or change.after is None))
                or (change.kind == "removed" and (change.before is None or change.after is not None))
                or (change.kind in {"modified", "moved"} and (change.before is None or change.after is None))):
            raise CardNotSupported("Неполный снимок изменения.")
        for lesson in (change.before, change.after):
            if lesson is not None and (lesson.lesson_date != lesson_date
                                       or (role == "student" and lesson.group_name != target)):
                raise CardNotSupported("Изменение относится к другому дню или группе.")


def _png(c: _Canvas, size: tuple[int, int]) -> bytes:
    output = BytesIO()
    c.image.resize(size, Image.Resampling.LANCZOS).save(output, format="PNG")
    return output.getvalue()


def _lesson_key(lesson: Lesson) -> _LessonKey:
    return lesson.group_name, lesson.position


def _shared_unnumbered_anchors(before: Sequence[Lesson], after: Sequence[Lesson]) -> dict[_LessonKey, int]:
    before_keys = {_lesson_key(lesson) for lesson in before if lesson.lesson_number is None}
    after_keys = {_lesson_key(lesson) for lesson in after if lesson.lesson_number is None}
    numbered: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for lesson in (*before, *after):
        if type(lesson.lesson_number) is int and lesson.lesson_number >= 1:
            numbered[lesson.group_name].append((lesson.position, lesson.lesson_number))

    anchors = {}
    for group, position in before_keys & after_keys:
        previous = max((number for slot, number in numbered[group] if slot < position), default=0)
        following = min((number for slot, number in numbered[group] if slot > position), default=previous + 1)
        # Keep the same row when it can follow and precede the right slots on both days.
        if previous < following:
            anchors[group, position] = following
    return anchors


def _day_rows(lessons: Sequence[Lesson], *, role: str, target: str,
              lesson_date: date, anchors: dict[_LessonKey, int]) -> dict[_RowKey, Lesson]:
    groups: dict[str, list[Lesson]] = defaultdict(list)
    positions: set[_LessonKey] = set()
    for lesson in lessons:
        if (lesson.lesson_date != lesson_date or _lesson_key(lesson) in positions
                or (role == "student" and lesson.group_name != target)
                or (role == "teacher" and lesson.for_teacher(target) != lesson)):
            raise CardNotSupported("Данные занятия не соответствуют расписанию получателя.")
        if lesson.lesson_number is not None and (
            type(lesson.lesson_number) is not int or lesson.lesson_number < 1
        ):
            raise CardNotSupported("Некорректный номер пары.")
        groups[lesson.group_name].append(lesson)
        positions.add(_lesson_key(lesson))

    rows: dict[_RowKey, Lesson] = {}
    counts: dict[tuple[int, bool, str], int] = defaultdict(int)
    for group, group_lessons in groups.items():
        group_lessons.sort(key=lambda lesson: lesson.position)
        numbered = [lesson for lesson in group_lessons if lesson.lesson_number is not None]
        for lesson in group_lessons:
            number = lesson.lesson_number
            if number is None:
                number = anchors.get(_lesson_key(lesson))
                if number is None:
                    last_number = (numbered[-1].lesson_number or 0) if numbered else 0
                    number = next(
                        (other.lesson_number for other in numbered if other.position > lesson.position),
                        last_number + 1,
                    )
            key = (number, lesson.lesson_number is not None, group)
            rows[(*key, counts[key])] = lesson
            counts[key] += 1
    return rows


def _day_cell(typeface: _Typography, lesson: Lesson | None, *, role: str,
              kind: str | None) -> tuple[list[_CellLine], int]:
    if lesson is None:
        return [(53, "Нет пары", 26, MUTED, False)], 104

    lines: list[_CellLine] = []
    y = 56

    def add(value: str, *, size: int, color: str = WHITE, bold: bool = False,
            max_lines: int = 2) -> None:
        nonlocal y
        fitted_lines, _, fitted = typeface.fit(
            value, _COLUMN_WIDTH - 2 * _CELL_PADDING,
            sizes=range(size, 23, -1), bold=bold, lines=max_lines,
            max_height=max_lines * (size + 4),
        )
        for line in fitted_lines:
            lines.append((y, line, fitted, color, bold))
            y += fitted + 4

    if kind is not None:
        title, color, _ = STYLES[kind]
        add(title, size=26, color=color, bold=True, max_lines=1)
        y += 6
    parts = lesson.effective_segments()
    if len(parts) > 2:
        raise CardNotSupported("В паре слишком много подгрупп для карточки.")
    for index, part in enumerate(parts):
        if index:
            y += 12
        add(_field(part.subject) or "Предмет не указан", size=34, bold=True, max_lines=3)
        if teacher := _field(part.teacher):
            add(teacher, size=27, color=MUTED)
        room = _field(part.room) or "не указана"
        metadata = f"Аудитория: {room}"
        if role == "teacher":
            metadata = f"{_field(lesson.group_name)} · {metadata}"
        if subgroup := _field(part.subgroup):
            metadata += f" · Подгруппа: {subgroup}"
        add(metadata, size=27, color=MUTED)
    return lines, y + 13


def _draw_day_cell(c: _Canvas, left: int, top: int, height: int, lesson: Lesson | None,
                   *, label: str, kind: str | None, lines: Sequence[_CellLine]) -> None:
    color, tint = (STYLES[kind][1:] if kind is not None else
                   (ACCENT, "#1A3037" if lesson is not None else "#12242A"))
    right = left + _COLUMN_WIDTH
    c.box((left, top, right, top + height), 20, tint)
    if kind is not None:
        c.box((left + 5, top + 20, left + 10, top + height - 20), 2, color)
    x = left + _CELL_PADDING
    if lesson is not None:
        label = _field(lesson.lesson_label) or label
        time = _time_label(_time(lesson.start_time), _time(lesson.end_time))
        c.fitted_text(right - _CELL_PADDING, top + 18, time, 194,
                      sizes=range(27, 23, -1), color=MUTED, anchor="rt")
    c.fitted_text(x, top + 17, label, 215, sizes=range(28, 22, -1),
                  color=color if lesson is not None else MUTED, bold=True)
    for y, value, size, line_color, bold in lines:
        c.text(x, top + y, value, size, line_color, bold)


def _render_day_changes(changes: Sequence[ScheduleChange], before_lessons: Sequence[Lesson],
                        after_lessons: Sequence[Lesson], *, role: str, target: str,
                        lesson_date: date) -> bytes:
    if (max(len(before_lessons), len(after_lessons)) > MAX_DAY_LESSONS
            or len(changes) > len(before_lessons) + len(after_lessons)):
        raise CardNotSupported("Слишком много занятий для одной карточки.")
    anchors = _shared_unnumbered_anchors(before_lessons, after_lessons)
    profile = dict(role=role, target=target, lesson_date=lesson_date, anchors=anchors)
    before = _day_rows(before_lessons, **profile)
    after = _day_rows(after_lessons, **profile)
    before_kinds = {_lesson_key(change.before): change.kind for change in changes if change.before}
    after_kinds = {_lesson_key(change.after): change.kind for change in changes if change.after}
    if (not before_kinds.keys() <= {_lesson_key(lesson) for lesson in before.values()}
            or not after_kinds.keys() <= {_lesson_key(lesson) for lesson in after.values()}):
        raise CardNotSupported("В расписании отсутствуют изменённые пары.")
    keys = before.keys() | after.keys()
    occupied = {number for number, numbered, _, _ in keys if numbered}
    keys.update((number, True, "", 0) for number in range(1, SLOT_COUNT + 1)
                if number not in occupied)
    if len(keys) > _MAX_DAY_ROWS:
        raise CardNotSupported("Слишком много строк для одной карточки.")

    typeface = _Typography()
    rows = []
    top = _DAY_TOP
    for key in sorted(keys):
        old, new = before.get(key), after.get(key)
        old_kind = before_kinds.get(_lesson_key(old)) if old is not None else None
        new_kind = after_kinds.get(_lesson_key(new)) if new is not None else None
        old_lines, old_height = _day_cell(typeface, old, role=role, kind=old_kind)
        new_lines, new_height = _day_cell(typeface, new, role=role, kind=new_kind)
        label = f"{key[0]} пара" if key[1] else _field((old or new).lesson_label) or "Занятие"
        height = max(old_height, new_height)
        rows.append((top, height, label, (old, old_kind, old_lines), (new, new_kind, new_lines)))
        top += height + _ROW_GAP
    size = (1080, top + 40)
    if size[1] > _MAX_IMAGE_HEIGHT:
        raise CardNotSupported("Карточка расписания слишком высокая.")
    c = _Canvas(size)
    c.typeface = typeface
    _day_header(c, _field(target) or "", lesson_date)
    for left, label in zip(_COLUMN_LEFTS, ("БЫЛО", "СТАЛО"), strict=True):
        c.text(left + _CELL_PADDING, 312, label, 30, ACCENT, bold=True)
    for top, height, label, *cells in rows:
        for left, (lesson, kind, lines) in zip(_COLUMN_LEFTS, cells, strict=True):
            _draw_day_cell(c, left, top, height, lesson, label=label, kind=kind, lines=lines)
    return _png(c, size)


def render_changes(changes: Sequence[ScheduleChange], *, role: str, target: str,
                   lesson_date: date, before_lessons: Sequence[Lesson] | None = None,
                   after_lessons: Sequence[Lesson] | None = None) -> bytes:
    if role not in {"student", "teacher"} or not changes:
        raise CardNotSupported("Нет изменений для карточки.")
    _validate_changes(changes, role=role, target=target, lesson_date=lesson_date)
    if before_lessons is not None and after_lessons is not None:
        return _render_day_changes(
            changes, before_lessons, after_lessons, role=role, target=target, lesson_date=lesson_date,
        )
    if before_lessons is not None or after_lessons is not None or len(changes) > MAX_CHANGES:
        raise CardNotSupported("Снимок изменений неполный или слишком большой.")

    size = (1080, 336 + 604 * len(changes))
    c = _Canvas(size)
    _day_header(c, _field(target) or "", lesson_date)
    for index, change in enumerate(changes):
        top = 324 + 604 * index
        title, color, tint = STYLES[change.kind]
        group = _field(change.group_name) or ""
        c.box((56, top, 1024, top + 72), 22, tint)
        c.fitted_text(88, top + 22, f"{title} · {group}", 904,
                      sizes=range(34, 23, -1), color=color, bold=True)
        show_position = (change.before is not None and change.after is not None
                         and change.before.position != change.after.position
                         and change.before.lesson_label == change.after.lesson_label)
        _panel(c, 56, top + 88, change.before, label="БЫЛО", color=MUTED,
               tint="#14272D", show_position=show_position)
        _panel(c, 552, top + 88, change.after, label="СТАЛО", color=color,
               tint=tint, show_position=show_position)
    return _png(c, size)
