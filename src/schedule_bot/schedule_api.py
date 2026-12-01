"""Standalone HTTP process for the public schedule API."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, datetime
from hashlib import sha256
from time import monotonic
from typing import Annotated

import uvicorn
from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from schedule_bot.config import ScheduleApiSettings
from schedule_bot.schedule_api_contract import (
    DayResponse,
    DayView,
    ErrorResponse,
    FreshnessView,
    GroupsResponse,
    GroupView,
    HealthResponse,
    LessonView,
    NextResponse,
    WeekResponse,
)
from schedule_bot.schedule_api_data import DayData, Freshness, GroupNotFound, ScheduleApiData, ScheduleDataUnavailable

_PREFIX = "/api/v1"
_CACHE_CONTROL = "public, no-cache"
_ENTITY_TAG = re.compile(r'(?:^|,)[ \t]*((?:W/)?"[!#-~\x80-\xff]*")[ \t]*(?=,|$)')
_ERRORS = {
    404: ("not_found", "The requested endpoint does not exist."),
    405: ("method_not_allowed", "This endpoint only supports reading."),
    413: ("request_body_not_allowed", "This API accepts requests without a body."),
    414: ("request_target_too_long", "The request path or query is too long."),
    422: ("invalid_request", "Check the query parameters and their formats."),
    429: ("rate_limit_exceeded", "Too many requests. Retry later."),
    431: ("request_headers_too_large", "The request headers are too large."),
    500: ("internal_error", "The API could not complete this request."),
    503: ("schedule_unavailable", "The schedule database is temporarily unavailable."),
}


def _error(
    status: int,
    *,
    headers: dict[str, str] | None = None,
    detail: tuple[str, str] | None = None,
) -> JSONResponse:
    code, message = detail or _ERRORS[status]
    return JSONResponse(
        {"error": {"code": code, "message": message}},
        status_code=status,
        headers={"Cache-Control": "no-store", **(headers or {})},
    )


class _RequestLimits:
    def __init__(self, app: ASGIApp, rate_limit: int) -> None:
        self.app = app
        self.rate_limit = rate_limit
        self.minute = -1
        self.requests: dict[str, int] = {}

    def _retry_after(self, client: str) -> int | None:
        minute, seconds = divmod(int(monotonic()), 60)
        if minute != self.minute:
            self.requests.clear()
            self.minute = minute
        count = self.requests.get(client, 0)
        if count >= self.rate_limit or (count == 0 and len(self.requests) >= 4096):
            return 60 - seconds
        self.requests[client] = count + 1
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = scope["headers"]
        query_length = len(scope["query_string"])
        uri_path = scope.get("raw_path") or scope["path"].encode("utf-8")
        if query_length > 1024 or len(uri_path) + query_length + bool(query_length) > 2048:
            response = _error(414)
        elif sum(len(name) + len(value) + 4 for name, value in headers) > 8192:
            response = _error(431)
        elif any(
            name == b"transfer-encoding" or (name == b"content-length" and value.strip() != b"0")
            for name, value in headers
        ):
            response = _error(413)
        else:
            retry_after = None
            if scope["path"].startswith(_PREFIX + "/"):
                client = scope.get("client")
                retry_after = self._retry_after(client[0] if client else "")
            if retry_after is None:
                await self.app(scope, receive, send)
                return
            response = _error(429, headers={"Retry-After": str(retry_after)})
        await response(scope, receive, send)


class _GroupQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    group: str = Field(
        min_length=1,
        max_length=128,
        pattern=r"^[^\x00-\x1f\x7f]+$",
        description="Exact group id from GET /api/v1/groups",
    )


def _parse_date(value: object) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Expected YYYY-MM-DD")
    return date.fromisoformat(value)


class _DayQuery(_GroupQuery):
    date: Annotated[date, BeforeValidator(_parse_date)]


async def _unique_parameters(request: Request) -> None:
    if len(request.query_params.multi_items()) != len(request.query_params):
        raise RequestValidationError([])


def _conditional_response(request: Request, payload: BaseModel) -> Response:
    response = JSONResponse(payload.model_dump(mode="json"))
    tag = '"' + sha256(response.body).hexdigest() + '"'
    headers = {"ETag": "W/" + tag, "Cache-Control": _CACHE_CONTROL}
    condition = ",".join(request.headers.getlist("if-none-match"))
    if condition.strip() == "*" or any(
        match[1].removeprefix("W/") == tag for match in _ENTITY_TAG.finditer(condition)
    ):
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return response


_CACHE_HEADERS = {
    "ETag": {"schema": {"type": "string"}, "description": "Weak validator for this representation"},
    "Cache-Control": {"schema": {"type": "string", "example": _CACHE_CONTROL}},
}
_RETRY_HEADER = {
    "Retry-After": {"schema": {"type": "integer", "minimum": 1}, "description": "Retry delay in seconds"},
}
_CACHE_RESPONSES = {
    200: {"headers": _CACHE_HEADERS},
    304: {"description": "Representation unchanged", "headers": _CACHE_HEADERS},
    **{status: {"model": ErrorResponse, "description": _ERRORS[status][1]}
       for status in (413, 414, 422, 431, 500)},
    **{status: {"model": ErrorResponse, "description": _ERRORS[status][1], "headers": _RETRY_HEADER}
       for status in (429, 503)},
}
_GROUP_RESPONSES = {404: {"model": ErrorResponse, "description": "Group not found"}}
_IF_NONE_MATCH = {
    "parameters": [
        {"name": "If-None-Match", "in": "header", "schema": {"type": "string"},
         "description": "Returns 304 if a supplied ETag matches the current representation"},
    ],
}


def create_app(
    settings: ScheduleApiSettings, *, clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    data = ScheduleApiData(
        settings.database_path,
        timezone_name=settings.timezone,
        stale_after_minutes=settings.stale_after_minutes,
        clock=clock,
    )
    app = FastAPI(
        title="Schedule API",
        version="1.0.0",
        description="Read-only access to the accepted PTGH schedule.",
        openapi_url=_PREFIX + "/openapi.json",
        docs_url=None,
        redoc_url=None,
        redirect_slashes=False,
    )
    app.add_middleware(_RequestLimits, rate_limit=settings.rate_limit)

    @app.exception_handler(RequestValidationError)
    async def invalid_query(request: Request, error: RequestValidationError) -> Response:
        return _error(422)

    @app.exception_handler(GroupNotFound)
    async def missing_group(request: Request, error: GroupNotFound) -> Response:
        return _error(404, detail=("group_not_found", "The requested group does not exist."))

    @app.exception_handler(ScheduleDataUnavailable)
    async def unavailable(request: Request, error: ScheduleDataUnavailable) -> Response:
        return _error(503, headers={"Retry-After": "5"})

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException) -> Response:
        return _error(error.status_code, headers=error.headers)

    @app.exception_handler(Exception)
    async def internal_error(request: Request, error: Exception) -> Response:
        return _error(500)

    @app.get("/healthz", response_model=HealthResponse)
    def liveness(response: Response) -> HealthResponse:
        response.headers["Cache-Control"] = "no-store"
        return HealthResponse(status="ok")

    @app.get("/readyz", response_model=HealthResponse, responses={503: _CACHE_RESPONSES[503]})
    def readiness(response: Response) -> HealthResponse:
        data.ready()
        response.headers["Cache-Control"] = "no-store"
        return HealthResponse(status="ready")

    def group_view(name: str) -> GroupView:
        return GroupView(id=name, name=name)

    def freshness_view(freshness: Freshness) -> FreshnessView:
        return FreshnessView(
            status=freshness.status,
            source_status=freshness.source_status,
            last_updated_at=freshness.last_updated_at,
        )

    def day_view(day: DayData) -> DayView:
        return DayView(
            date=day.date,
            status=day.status,
            lessons=[LessonView.from_lesson(lesson, data.timezone) for lesson in day.lessons],
        )

    def day_response(day: DayData, request: Request) -> Response:
        return _conditional_response(request, DayResponse(
            **day_view(day).model_dump(),
            group=group_view(day.group),
            timezone=settings.timezone,
            freshness=freshness_view(day.freshness),
        ))

    router = APIRouter(
        prefix=_PREFIX,
        dependencies=[Depends(_unique_parameters)],
        responses=_CACHE_RESPONSES,
        tags=["schedule"],
    )

    @router.get("/groups", response_model=GroupsResponse, openapi_extra=_IF_NONE_MATCH)
    def groups(request: Request) -> Response:
        if request.query_params:
            raise RequestValidationError([])
        result = data.groups()
        return _conditional_response(request, GroupsResponse(
            groups=[group_view(name) for name in result.groups],
            timezone=settings.timezone,
            freshness=freshness_view(result.freshness),
        ))

    @router.get("/schedule/today", response_model=DayResponse, responses=_GROUP_RESPONSES, openapi_extra=_IF_NONE_MATCH)
    def today(request: Request, query: Annotated[_GroupQuery, Query()]) -> Response:
        return day_response(data.day(query.group, "today"), request)

    @router.get("/schedule/tomorrow", response_model=DayResponse, responses=_GROUP_RESPONSES, openapi_extra=_IF_NONE_MATCH)
    def tomorrow(request: Request, query: Annotated[_GroupQuery, Query()]) -> Response:
        return day_response(data.day(query.group, "tomorrow"), request)

    @router.get("/schedule", response_model=DayResponse, responses=_GROUP_RESPONSES, openapi_extra=_IF_NONE_MATCH)
    def selected_day(request: Request, query: Annotated[_DayQuery, Query()]) -> Response:
        return day_response(data.day(query.group, query.date), request)

    @router.get("/schedule/week", response_model=WeekResponse, responses=_GROUP_RESPONSES, openapi_extra=_IF_NONE_MATCH)
    def week(request: Request, query: Annotated[_GroupQuery, Query()]) -> Response:
        result = data.week(query.group)
        days = [day_view(day) for day in result.days]
        return _conditional_response(request, WeekResponse(
            group=group_view(result.group),
            timezone=settings.timezone,
            week_start=days[0].date,
            week_end=days[-1].date,
            days=days,
            freshness=freshness_view(result.freshness),
        ))

    @router.get("/schedule/next", response_model=NextResponse, responses=_GROUP_RESPONSES, openapi_extra=_IF_NONE_MATCH)
    def next_lesson(request: Request, query: Annotated[_GroupQuery, Query()]) -> Response:
        result = data.next(query.group)
        return _conditional_response(request, NextResponse(
            group=group_view(result.group),
            date=result.day.date,
            timezone=settings.timezone,
            status=result.day.status,
            current=LessonView.from_lesson(result.current, data.timezone) if result.current else None,
            next=LessonView.from_lesson(result.next, data.timezone) if result.next else None,
            searched_through=result.searched_through,
            freshness=freshness_view(result.day.freshness),
        ))

    app.include_router(router)
    return app


def main() -> None:
    settings = ScheduleApiSettings.from_env()
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        workers=1,
        http="h11",
        ws="none",
        proxy_headers=False,
        server_header=False,
        access_log=False,
        limit_concurrency=64,
        backlog=64,
        h11_max_incomplete_event_size=16384,
        timeout_keep_alive=5,
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
