"""Generate a full-day change notification preview from synthetic lessons."""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from schedule_bot.change_card_renderer import render_changes  # noqa: E402
from schedule_bot.domain import Lesson  # noqa: E402
from schedule_bot.matching import compare_lessons  # noqa: E402


DAY = date(2026, 11, 30)
GROUP = "ИС-22"


def demo_days() -> tuple[tuple[Lesson, ...], tuple[Lesson, ...]]:
    rows = (
        ("09:00", "10:30", "Математика", "Иванов И. И.", "24"),
        ("10:40", "12:10", "Инженерная графика", "Смирнова Е. А.", "18"),
        ("12:20", "13:50", "Охрана труда", "Сидоров А. А.", "21"),
        ("14:10", "15:40", "Физическая культура", "Кузнецов Д. В.", "спортзал"),
        ("15:50", "17:20", "Информатика", "Петров П. П.", "31"),
    )
    math, graphics, safety, sports, computing = (
        Lesson(DAY, GROUP, number, f"{number} пара", number, *row)
        for number, row in enumerate(rows, start=1)
    )
    moved = replace(
        math, position=2, lesson_label="2 пара", lesson_number=2,
        start_time=graphics.start_time, end_time=graphics.end_time,
    )
    before = (math, graphics, safety, computing)
    after = (moved, safety, sports, replace(computing, room="45"))
    return before, after


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(".cache/previews/schedule-changes"))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    destination = args.output / "comparison.png"
    if destination.exists():
        raise FileExistsError(f"Refusing to overwrite existing example: {destination}")

    before, after = demo_days()
    png = render_changes(
        compare_lessons(before, after),
        role="student", target=GROUP, lesson_date=DAY,
        before_lessons=before, after_lessons=after,
    )
    with destination.open("xb") as file:
        file.write(png)
    print(destination)


if __name__ == "__main__":
    main()
