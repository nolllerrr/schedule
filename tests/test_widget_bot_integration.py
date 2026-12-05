from datetime import UTC, date, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, EditMessageText, SendMessage, SetMyCommands
from aiogram.types import BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats, Message, Update

from schedule_bot.bot import app
from schedule_bot.domain import Lesson, ParsedSchedule
from schedule_bot.repository import ScheduleRepository
from schedule_bot.widget_reminders import widget_keyboard


USER = 101
DELIVERY_MESSAGE = 42
GUIDE_URL = "https://schedule.example.test/widget.html"
NOW = datetime(2026, 12, 3, 10, tzinfo=UTC)


@pytest.fixture
def interface(tmp_path):
    repository = ScheduleRepository(tmp_path / "widget.sqlite")
    session = AsyncMock()
    bot = Bot("123456:synthetic-test-token", session=session)

    async def send(_bot, method, **kwargs):
        if isinstance(method, SendMessage):
            return Message.model_validate({
                "message_id": 77, "date": NOW, "chat": {"id": method.chat_id, "type": "private"},
            })
        return True

    session.side_effect = send
    dispatcher = Dispatcher()
    clone = Router()
    for name in ("message", "callback_query"):
        source = app.router.observers[name]
        target = clone.observers[name]
        target.handlers.extend(source.handlers)
        target.filter(*(entry.callback for entry in source._handler.filters or ()))
    dispatcher.include_router(clone)
    update_ids = count(1)
    track = AsyncMock()

    async def feed(
        *,
        text: str | None = None,
        data: str | None = None,
        user_id: int = USER,
        chat_id: int | None = None,
        message_id: int = DELIVERY_MESSAGE,
        from_id: int | None = None,
        message_date: datetime | int = NOW,
        guide_url: str | None = GUIDE_URL,
    ):
        chat_id = user_id if chat_id is None else chat_id
        sender = {"id": user_id, "first_name": "Student", "is_bot": False}
        message = {
            "message_id": message_id, "date": message_date,
            "chat": {"id": chat_id, "type": "private" if chat_id > 0 else "supergroup"},
        }
        if data is None:
            event = {"message": {**message, "from": sender, "text": text}}
        else:
            author = bot.id if from_id is None else from_id
            message["from"] = {"id": author, "first_name": "Bot", "is_bot": True}
            event = {"callback_query": {
                "id": "widget-test", "from": sender, "chat_instance": "test",
                "data": data, "message": message,
            }}
        update = Update.model_validate({"update_id": next(update_ids), **event})
        await dispatcher.feed_update(
            bot, update, repository=repository, analytics=SimpleNamespace(track=track),
            settings=SimpleNamespace(widget_guide_url=guide_url, admin_telegram_ids=()),
        )

    def calls(method_type):
        return [
            call.args[1] for call in session.await_args_list
            if isinstance(call.args[1], method_type)
        ]

    return SimpleNamespace(feed=feed, calls=calls, repository=repository, session=session)


def record_delivery(repository: ScheduleRepository, *, confirmed: bool = True) -> str:
    repository.save_profile(USER, role="student", target="ИС-22")
    assert repository.queue_widget_campaign() == 1
    attempt, token = repository.begin_widget_delivery(USER, now=NOW)
    assert attempt == 1
    if confirmed:
        assert repository.finish_widget_delivery(USER, status="sent", now=NOW, message_id=DELIVERY_MESSAGE)
    return token


def callbacks(markup) -> set[str]:
    return {button.callback_data for row in markup.inline_keyboard for button in row}


def callback_data(token: str, revision: int, action: str) -> str:
    return f"widget:{USER}:{revision}:{action}:{token}"


@pytest.mark.asyncio
@pytest.mark.parametrize("guide_url, widget_commands", [(None, []), (GUIDE_URL, ["widget"])])
async def test_widget_is_registered_only_in_private_command_menu_with_guide(guide_url, widget_commands):
    session = AsyncMock(return_value=True)
    bot = Bot("123456:synthetic-test-token", session=session)

    await app.configure_commands(bot, widget_guide_url=guide_url)

    private_menu, group_menu = [call.args[1] for call in session.await_args_list]
    assert isinstance(private_menu, SetMyCommands)
    assert isinstance(private_menu.scope, BotCommandScopeAllPrivateChats)
    assert [command.command for command in private_menu.commands] == [
        "start", "menu", *widget_commands, "help", "privacy", "delete_me",
    ]
    assert isinstance(group_menu, SetMyCommands)
    assert isinstance(group_menu.scope, BotCommandScopeAllGroupChats)
    assert [command.command for command in group_menu.commands] == ["menu", "setup", "help"]


@pytest.mark.asyncio
async def test_widget_command_is_available_without_a_profile_and_in_private_only(interface):
    await interface.feed(text="/widget")
    sent, = interface.calls(SendMessage)
    assert sent.text == (
        "Смотрите пары, время и аудитории вашей группы прямо на домашнем экране "
        "или экране блокировки.\n\n"
        f'<a href="{GUIDE_URL}">Как установить виджет</a>'
    )
    assert sent.parse_mode == ParseMode.HTML
    assert sent.link_preview_options.is_disabled is True
    assert sent.reply_markup is None
    assert interface.repository.get_profile(USER) is None
    await interface.feed(text="/widget", chat_id=-100)
    assert interface.calls(SendMessage) == [sent]


@pytest.mark.asyncio
async def test_widget_command_handles_missing_guide_and_help_only_lists_configured_link(interface):
    await interface.feed(text="/widget", guide_url=None)
    await interface.feed(text="/help", guide_url=None)
    await interface.feed(text="/help")
    unavailable, disabled_help, enabled_help = interface.calls(SendMessage)
    assert "пока недоступна" in unavailable.text
    assert "/widget" not in disabled_help.text and "/widget" in enabled_help.text


@pytest.mark.asyncio
async def test_widget_choice_and_undo_edit_only_keyboard_with_stale_taps_kept_safe(interface):
    token = record_delivery(interface.repository)
    await interface.feed(data=callback_data(token, 0, "installed"))
    await interface.feed(text="/widget")
    await interface.feed(data=callback_data(token, 0, "dismissed"))
    await interface.feed(data=callback_data(token, 1, "undo"))
    await interface.feed(data=callback_data(token, 1, "undo"))
    edits = interface.calls(EditMessageReplyMarkup)
    undo = {callback_data(token, 1, "undo")}
    restored = {callback_data(token, 2, action) for action in ("installed", "dismissed")}
    assert [callbacks(edit.reply_markup) for edit in edits] == [
        undo, undo, restored, restored,
    ]
    assert all(edit.chat_id == USER and edit.message_id == DELIVERY_MESSAGE for edit in edits)
    instruction, = interface.calls(SendMessage)
    assert GUIDE_URL in instruction.text
    assert interface.repository.get_profile(USER)["notifications"] is True
    assert interface.repository.pending_widget_deliveries(limit=10, now=NOW) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [
    {"user_id": 202},
    {"chat_id": 202},
    {"message_id": DELIVERY_MESSAGE + 1},
    {"message_id": 0},
    {"from_id": 202},
    {"message_date": 0},
    {"action": "unknown"},
    {"token": "!" * 16},
    {"token": "short"},
])
async def test_invalid_widget_callback_cannot_mutate_or_edit_delivered_message(interface, override):
    token = record_delivery(interface.repository)
    args = override.copy()
    await interface.feed(
        data=callback_data(args.pop("token", token), 0, args.pop("action", "installed")),
        **args,
    )
    result, = interface.calls(AnswerCallbackQuery)
    assert result.show_alert is True
    assert not interface.calls(EditMessageReplyMarkup)
    await interface.feed(data=callback_data(token, 0, "dismissed"))
    edit, = interface.calls(EditMessageReplyMarkup)
    assert callbacks(edit.reply_markup) == {callback_data(token, 1, "undo")}


@pytest.mark.asyncio
async def test_visible_uncertain_delivery_can_bind_only_an_authenticated_choice(interface):
    token = record_delivery(interface.repository, confirmed=False)
    original_callback = widget_keyboard(USER, token).inline_keyboard[0][0].callback_data
    wrong_token = ("B" if token[0] == "A" else "A") + token[1:]
    await interface.feed(data=callback_data(wrong_token, 0, "installed"))
    await interface.feed(data=original_callback, chat_id=202)
    await interface.feed(data=original_callback, from_id=202)
    assert all(response.show_alert is True for response in interface.calls(AnswerCallbackQuery))
    assert not interface.calls(EditMessageReplyMarkup)
    assert not interface.repository.pending_widget_deliveries(limit=10, now=NOW)

    await interface.feed(data=original_callback)
    edit, = interface.calls(EditMessageReplyMarkup)
    assert callbacks(edit.reply_markup) == {callback_data(token, 1, "undo")}
    await interface.feed(data=callback_data(token, 1, "undo"), message_id=DELIVERY_MESSAGE + 1)
    assert interface.calls(AnswerCallbackQuery)[-1].show_alert is True
    await interface.feed(data=callback_data(token, 1, "undo"))
    assert callbacks(interface.calls(EditMessageReplyMarkup)[-1].reply_markup) == {
        callback_data(token, 2, "installed"), callback_data(token, 2, "dismissed"),
    }
    assert interface.repository.queue_widget_campaign() == 0


@pytest.mark.asyncio
async def test_widget_choice_stays_saved_when_editing_keyboard_fails(interface):
    token = record_delivery(interface.repository)
    send = interface.session.side_effect

    async def fail_edit(bot, method, **kwargs):
        if isinstance(method, EditMessageReplyMarkup):
            raise TelegramNetworkError(method=method, message="temporary failure")
        return await send(bot, method, **kwargs)

    interface.session.side_effect = fail_edit
    await interface.feed(data=callback_data(token, 0, "dismissed"))
    response, = interface.calls(AnswerCallbackQuery)
    assert "Выбор сохранён" in response.text
    interface.session.side_effect = send
    await interface.feed(data=callback_data(token, 0, "dismissed"))
    await interface.feed(data=callback_data(token, 1, "undo"))
    assert [callbacks(edit.reply_markup) for edit in interface.calls(EditMessageReplyMarkup)] == [
        {callback_data(token, 1, "undo")},
        {callback_data(token, 1, "undo")},
        {callback_data(token, 2, "installed"), callback_data(token, 2, "dismissed")},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("activated,guide_url,registration_minutes,expected", [
    (False, GUIDE_URL, 2, []),
    (True, None, 2, []),
    (True, GUIDE_URL, 2, [USER]),
    (True, GUIDE_URL, 12, [USER]),
])
async def test_widget_onboarding_uses_first_start_and_waits_for_registration(
    interface, activated, guide_url, registration_minutes, expected,
):
    repository = interface.repository
    day = date(2026, 12, 3)
    lessons = tuple(
        Lesson(day, group, 1, "1 пара", 1, "09:00", "10:00", "Математика", "Иванов И.И.", "1")
        for group in ("ИС-22", "ИС-23")
    )
    repository.import_schedule(ParsedSchedule("03.12.2026.xlsx", day, day, (day,), lessons), sha256="widget")
    if activated:
        assert repository.queue_widget_campaign() == 0
    await interface.feed(text="/start", message_date=NOW, guide_url=guide_url)
    await interface.feed(text="/start", message_date=NOW + timedelta(minutes=1), guide_url=guide_url)
    deadline = NOW + timedelta(minutes=10)
    registered_at = NOW + timedelta(minutes=registration_minutes)
    send_at = max(deadline, registered_at)
    assert repository.pending_widget_deliveries(limit=10, now=send_at) == []
    await interface.feed(data="group:ИС-22", message_date=registered_at, guide_url=guide_url)
    await interface.feed(data="group:ИС-23", message_date=registered_at, guide_url=guide_url)
    assert repository.get_profile(USER)["target"] == "ИС-23"
    restarted = ScheduleRepository(repository.database_path)
    if registered_at < deadline:
        assert restarted.pending_widget_deliveries(limit=10, now=deadline - timedelta(seconds=1)) == []
    assert restarted.pending_widget_deliveries(limit=10, now=send_at) == expected
    menus = interface.calls(EditMessageText)
    assert len(menus) == 2
    assert all(
        "widget" not in value
        for edit in menus
        for value in callbacks(edit.reply_markup)
    )
