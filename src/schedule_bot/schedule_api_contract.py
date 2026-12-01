"""Public response models. Only explicitly mapped schedule fields leave SQLite."""

from datetime import date
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, Field

from schedule_bot.domain import Lesson
from schedule_bot.schedule_selection import lesson_times


class GroupView(BaseModel):
    id: str = Field(description="Canonical group name used in the group query parameter")
    name: str


class FreshnessView(BaseModel):
    status: Literal["fresh", "stale", "unknown"]
    source_status: Literal["available", "unavailable", "unknown"]
    last_updated_at: AwareDatetime | None


class SegmentView(BaseModel):
    discipline: str
    teacher: str | None
    room: str | None
    subgroup: str | None


class LessonView(BaseModel):
    date: date
    number: int | None
    position: int
    label: str
    discipline: str
    start_at: AwareDatetime | None
    end_at: AwareDatetime | None
    teacher: str | None
    room: str | None
    segments: list[SegmentView]
    replacement: None = Field(description="The source model does not identify formal substitutions")

    @classmethod
    def from_lesson(cls, lesson: Lesson, timezone: ZoneInfo) -> "LessonView":
        start_at, end_at = lesson_times(lesson, timezone)
        return cls(
            date=lesson.lesson_date,
            number=lesson.lesson_number,
            position=lesson.position,
            label=lesson.lesson_label,
            discipline=lesson.subject,
            start_at=start_at,
            end_at=end_at,
            teacher=lesson.teacher,
            room=lesson.room,
            segments=[
                SegmentView(
                    discipline=segment.subject,
                    teacher=segment.teacher,
                    room=segment.room,
                    subgroup=segment.subgroup,
                )
                for segment in lesson.effective_segments()
            ],
            replacement=None,
        )


DayStatus = Literal["available", "no_lessons", "not_published"]


class GroupsResponse(BaseModel):
    groups: list[GroupView]
    timezone: str
    freshness: FreshnessView


class DayView(BaseModel):
    date: date
    status: DayStatus
    lessons: list[LessonView]


class DayResponse(DayView):
    group: GroupView
    timezone: str
    freshness: FreshnessView


class WeekResponse(BaseModel):
    group: GroupView
    timezone: str
    week_start: date
    week_end: date
    days: list[DayView]
    freshness: FreshnessView


class NextResponse(BaseModel):
    group: GroupView
    date: date
    timezone: str
    status: DayStatus
    current: LessonView | None
    next: LessonView | None
    searched_through: date
    freshness: FreshnessView


class HealthResponse(BaseModel):
    status: Literal["ok", "ready"]


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorDetail
