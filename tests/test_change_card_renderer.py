from dataclasses import replace
from datetime import date
from io import BytesIO

import pytest
from PIL import Image

from schedule_bot.card_renderer import CardNotSupported, _Canvas
from schedule_bot.change_card_renderer import MAX_CHANGES, STYLES, render_changes
from schedule_bot.domain import Lesson, LessonSegment, ScheduleChange


DAY = date(2026, 10, 26)
BEFORE = Lesson(DAY, "ИС-22", 2, "2 пара", 2, "10:30", "11:40",
                "Математика", "Иванов И.И.", "24", "1")
AFTER = replace(BEFORE, position=3, lesson_label="3 пара", lesson_number=3,
                start_time="11:50", end_time="13:00", subject="Физика",
                teacher="Петров П.П.", room="45", subgroup="2")


def render(changes, **profile):
    return render_changes(changes, role=profile.get("role", "student"),
                          target=profile.get("target", "ИС-22"), lesson_date=DAY)


def test_before_after_card_preserves_all_assignment_details(monkeypatch):
    drawn = []
    original = _Canvas.text

    def record(canvas, x, y, value, *args, **kwargs):
        drawn.append(value)
        return original(canvas, x, y, value, *args, **kwargs)

    monkeypatch.setattr(_Canvas, "text", record)
    with Image.open(BytesIO(render([ScheduleChange("modified", BEFORE, AFTER)]))) as image:
        assert image.mode == "RGB" and image.size == (1080, 940)
    text = "\n".join(drawn)
    for field in ("БЫЛО", "СТАЛО", "2 пара", "3 пара", "Математика", "Физика",
                  "Иванов И.И.", "Петров П.П.", "24", "45", "10:30–11:40", "11:50–13:00",
                  "Подгруппа: 1", "Подгруппа: 2", "ИС-22", "26 октября"):
        assert field in text


def test_multiple_changes_and_teachers_keep_all_groups(monkeypatch):
    drawn = []
    original = _Canvas.text

    def record(canvas, x, y, value, *args, **kwargs):
        drawn.append(value)
        return original(canvas, x, y, value, *args, **kwargs)

    monkeypatch.setattr(_Canvas, "text", record)
    changes = [ScheduleChange("removed", BEFORE, None),
               ScheduleChange("added", None, replace(AFTER, group_name="ПД-22"))]
    with Image.open(BytesIO(render(changes, role="teacher", target="Иванов И.И."))) as image:
        assert image.size == (1080, 1544)
    assert any("ПД-22" in value for value in drawn)
    assert any("ИС-22" in value for value in drawn)
    assert drawn.count("Нет занятия") == 2


@pytest.mark.parametrize("change", [
    ScheduleChange("modified", BEFORE, replace(AFTER, subject="x" * 400)),
    ScheduleChange("modified", BEFORE, replace(AFTER, segments=(
        LessonSegment("Физика", subgroup="1"), LessonSegment("Химия", subgroup="2")))),
    ScheduleChange("moved", BEFORE, replace(AFTER, lesson_date=date(2026, 10, 27))),
    ScheduleChange("modified", None, AFTER),
])
def test_unsupported_data_falls_back_instead_of_losing_fields(change):
    with pytest.raises(CardNotSupported):
        render([change])


def test_excessive_changes_are_rejected_before_allocating_an_image():
    with pytest.raises(CardNotSupported):
        render([ScheduleChange("modified", BEFORE, AFTER)] * (MAX_CHANGES + 1))


@pytest.fixture
def drawn_card(monkeypatch):
    texts = []
    boxes = []
    text = _Canvas.text
    box = _Canvas.box

    def record_text(canvas, x, y, value, *args, **kwargs):
        texts.append((value, x, y))
        return text(canvas, x, y, value, *args, **kwargs)

    def record_box(canvas, coords, radius, fill):
        boxes.append((coords, fill))
        return box(canvas, coords, radius, fill)

    monkeypatch.setattr(_Canvas, "text", record_text)
    monkeypatch.setattr(_Canvas, "box", record_box)
    return texts, boxes


def test_full_day_card_aligns_slots_and_highlights_only_changed_lessons(drawn_card):
    texts, boxes = drawn_card
    removed = replace(BEFORE, position=1, lesson_number=1, lesson_label="1 пара", subject="Право")
    class_hour = replace(BEFORE, position=3, lesson_number=None, lesson_label="Классный час",
                         subject="Беседа")
    moved = replace(BEFORE, position=5, lesson_number=4, lesson_label="4 пара")
    unchanged = replace(BEFORE, position=6, lesson_number=5, lesson_label="5 пара", subject="История")
    added = replace(BEFORE, position=7, lesson_number=6, lesson_label="6 пара", subject="География")
    changes = (
        ScheduleChange("removed", removed, None),
        ScheduleChange("moved", BEFORE, moved),
        ScheduleChange("added", None, added),
    )
    png = render_changes(
        changes, role="student", target="ИС-22", lesson_date=DAY,
        before_lessons=(removed, BEFORE, class_hour, unchanged),
        after_lessons=(class_hour, moved, unchanged, added),
    )
    with Image.open(BytesIO(png)) as image:
        assert image.mode == "RGB" and image.width == 1080

    for label in ("БЫЛО", "СТАЛО"):
        assert sum(value == label for value, _, _ in texts) == 1
    for number in range(1, 7):
        rows = [(x, y) for value, x, y in texts if value == f"{number} пара"]
        assert len(rows) == 2
        assert rows[0][0] < 540 < rows[1][0] and rows[0][1] == rows[1][1]

    class_hour_y = [y for value, _, y in texts if value == "Классный час"]
    assert len(class_hour_y) == 2 and class_hour_y[0] == class_hour_y[1]
    slot_y = {value: y for value, _, y in texts if value in {"2 пара", "4 пара"}}
    assert slot_y["2 пара"] < class_hour_y[0] < slot_y["4 пара"]
    assert sum(value == "Нет пары" for value, _, _ in texts) >= 2

    for subject, kinds in (("Право", ["removed"]), ("Математика", ["moved", "moved"]),
                           ("История", [None, None]), ("География", ["added"])):
        cells = [(x, y) for value, x, y in texts if value == subject]
        assert len(cells) == len(kinds)
        for (x, y), kind in zip(cells, kinds, strict=True):
            fill = STYLES[kind][2] if kind else "#1A3037"
            assert any(color == fill and left <= x < right and top <= y < bottom
                       for (left, top, right, bottom), color in boxes)


def test_full_teacher_day_keeps_other_group_at_the_same_slot_neutral(drawn_card):
    texts, boxes = drawn_card
    changed = replace(BEFORE, room="45")
    other_group = replace(BEFORE, group_name="ПД-22", subject="История")
    render_changes(
        [ScheduleChange("modified", BEFORE, changed)],
        role="teacher", target="Иванов И.И.", lesson_date=DAY,
        before_lessons=(BEFORE, other_group), after_lessons=(changed, other_group),
    )

    for subject, fill in (("Математика", STYLES["modified"][2]), ("История", "#1A3037")):
        cells = [(x, y) for value, x, y in texts if value == subject]
        assert len(cells) == 2
        for x, y in cells:
            assert any(color == fill and left <= x < right and top <= y < bottom
                       for (left, top, right, bottom), color in boxes)
    assert sum("ПД-22" in value for value, _, _ in texts) >= 2
