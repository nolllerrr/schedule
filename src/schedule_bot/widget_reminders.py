from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


WIDGET_CALLBACK_PREFIX = "widget"
_single_widget_send = ContextVar("single_widget_send", default=False)


def widget_guide_message(url: str) -> str:
    return (
        "Смотрите пары, время и аудитории вашей группы прямо на домашнем экране "
        "или экране блокировки.\n\n"
        f'<a href="{escape(url, quote=True)}">Как установить виджет</a>'
    )


def widget_message(url: str) -> str:
    return (
        "<b>📱 А вы знали, что расписание можно добавить на экран iPhone?</b>\n\n"
        + widget_guide_message(url)
    )


def widget_keyboard(
    user_id: int, callback_token: str, choice: str | None = None, revision: int = 0,
) -> InlineKeyboardMarkup:
    prefix = f"{WIDGET_CALLBACK_PREFIX}:{user_id}:{revision}"
    actions = (
        (("Отменить выбор", "undo"),)
        if choice is not None
        else (("У меня уже есть виджет", "installed"), ("Не интересно", "dismissed"))
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"{prefix}:{action}:{callback_token}")]
            for label, action in actions
        ],
    )


@contextmanager
def widget_send_once() -> Iterator[None]:
    """Keep ambiguous transport failures out of the session's retry loop."""
    token = _single_widget_send.set(True)
    try:
        yield
    finally:
        _single_widget_send.reset(token)


def is_single_widget_send() -> bool:
    return _single_widget_send.get()
