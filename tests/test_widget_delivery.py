from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import SendMessage

from schedule_bot.notifier import ScheduleNotifier
from schedule_bot.repository import ScheduleRepository


USER_ID = 42
MESSAGE_ID = 91
GUIDE_URL = "https://schedule.example.test/widget"
NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)


@pytest.fixture
def queued(tmp_path):
    repository = ScheduleRepository(tmp_path / "widgets.db")
    repository.save_profile(USER_ID, role="student", target="ИС-22")
    assert repository.queue_widget_campaign() == 1
    return repository


def notifier(repository, bot=None, *, now=NOW, guide_url=GUIDE_URL):
    if bot is None:
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=MESSAGE_ID)))
    return ScheduleNotifier(
        bot, repository, (), widget_guide_url=guide_url, clock=lambda: now,
        broadcast_interval=0, private_interval=0, group_interval=0,
    )


def callback_token(send_call) -> str:
    button = send_call.kwargs["reply_markup"].inline_keyboard[0][0]
    return button.callback_data.rsplit(":", 1)[1]


@pytest.mark.asyncio
async def test_widget_delivery_stays_pending_without_guide_then_binds_message(queued) -> None:
    disabled = notifier(queued, guide_url=None)
    assert await disabled.deliver_widget_pending() == 0
    disabled.bot.send_message.assert_not_awaited()
    assert queued.pending_widget_deliveries(limit=10, now=NOW) == [USER_ID]

    worker = notifier(queued)
    assert await worker.deliver_widget_pending() == 1
    call = worker.bot.send_message.await_args
    assert call.args[0] == USER_ID
    assert call.args[1] == (
        "<b>📱 А вы знали, что расписание можно добавить на экран iPhone?</b>\n\n"
        "Смотрите пары, время и аудитории вашей группы прямо на домашнем экране "
        "или экране блокировки.\n\n"
        f'<a href="{GUIDE_URL}">Как установить виджет</a>'
    )
    assert call.kwargs["parse_mode"] == "HTML"
    assert call.kwargs["link_preview_options"].is_disabled
    buttons = [button for row in call.kwargs["reply_markup"].inline_keyboard for button in row]
    assert len(buttons) == 2
    callbacks = [button.callback_data.split(":") for button in buttons]
    assert {fields[3] for fields in callbacks} == {"installed", "dismissed"}
    token = callback_token(call)
    assert len(token) == 16 and {fields[4] for fields in callbacks} == {token}
    assert queued.apply_widget_choice(
        USER_ID, message_id=MESSAGE_ID, callback_token=token, revision=0, action="installed",
    ) == ("installed", 1)

    restarted = notifier(ScheduleRepository(queued.database_path), worker.bot)
    assert restarted.repository.queue_widget_campaign() == 0
    assert await restarted.deliver_widget_pending() == 0
    worker.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_widget_worker_sends_at_first_start_deadline(tmp_path) -> None:
    repository = ScheduleRepository(tmp_path / "widgets.db")
    repository.queue_widget_campaign()
    repository.record_widget_start(USER_ID, started_at=NOW)
    repository.save_profile(USER_ID, role="student", target="ИС-22", enqueue_widget=True)

    early = notifier(repository, now=NOW + timedelta(minutes=9, seconds=59))
    assert await early.deliver_widget_pending() == 0
    early.bot.send_message.assert_not_awaited()

    restarted = ScheduleRepository(repository.database_path)
    due = notifier(restarted, early.bot, now=NOW + timedelta(minutes=10))
    assert await due.deliver_widget_pending() == 1
    assert await due.deliver_widget_pending() == 0
    due.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_widget_rate_limit_stops_batch_and_retries_only_until_bound(queued) -> None:
    method = SendMessage(chat_id=USER_ID, text=GUIDE_URL)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=TelegramRetryAfter(
        method=method, message="flood", retry_after=15,
    )))
    worker = notifier(queued, bot)
    assert await worker.deliver_widget_pending() == 0
    bot.send_message.assert_awaited_once()
    assert worker._pause_until > 0
    assert await worker.deliver_widget_pending() == 0
    assert queued.pending_widget_deliveries(limit=10, now=NOW + timedelta(seconds=14)) == []

    including_after_restarts = ScheduleRepository(queued.database_path)
    for elapsed in (15, 30, 45, 60):
        due_at = NOW + timedelta(seconds=elapsed)
        assert including_after_restarts.pending_widget_deliveries(limit=10, now=due_at) == [USER_ID]
        restarted = notifier(including_after_restarts, bot, now=due_at)
        assert await restarted.deliver_widget_pending() == 0
    assert bot.send_message.await_count == 5
    assert len({callback_token(call) for call in bot.send_message.await_args_list}) == 5
    final = notifier(including_after_restarts, bot, now=NOW + timedelta(hours=1))
    assert await final.deliver_widget_pending() == 0
    assert bot.send_message.await_count == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError])
async def test_widget_terminal_or_uncertain_errors_do_not_send_again(queued, caplog, error_type) -> None:
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=error_type(
        method=SendMessage(chat_id=USER_ID, text=GUIDE_URL), message=GUIDE_URL,
    )))
    assert await notifier(queued, bot).deliver_widget_pending() == 0
    restarted = notifier(ScheduleRepository(queued.database_path), bot, now=NOW + timedelta(days=1))
    assert await restarted.deliver_widget_pending() == 0
    bot.send_message.assert_awaited_once()
    assert GUIDE_URL not in caplog.text


@pytest.mark.asyncio
async def test_widget_failed_database_ack_is_not_retried(queued, monkeypatch) -> None:
    def broken_ack(*args, **kwargs):
        raise RuntimeError("SQLite write interrupted")

    monkeypatch.setattr(queued, "finish_widget_delivery", broken_ack)
    worker = notifier(queued)
    with pytest.raises(RuntimeError, match="SQLite write interrupted"):
        await worker.deliver_widget_pending()
    restarted = notifier(ScheduleRepository(queued.database_path), worker.bot)
    assert await restarted.deliver_widget_pending() == 0
    worker.bot.send_message.assert_awaited_once()
    assert restarted.repository.apply_widget_choice(
        USER_ID, message_id=MESSAGE_ID, callback_token=callback_token(worker.bot.send_message.await_args),
        revision=0, action="dismissed",
    ) == ("dismissed", 1)


@pytest.mark.asyncio
async def test_widget_cancelled_network_call_is_not_retried(queued) -> None:
    entered = asyncio.Event()

    async def send(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=send))
    task = asyncio.create_task(notifier(queued, bot).deliver_widget_pending())
    try:
        await asyncio.wait_for(entered.wait(), 3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    restarted = notifier(ScheduleRepository(queued.database_path), bot, now=NOW + timedelta(days=1))
    assert await restarted.deliver_widget_pending() == 0
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_widget_delete_while_waiting_for_rate_slot_prevents_send(queued, monkeypatch) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    worker = notifier(queued)

    async def wait_slot(*args):
        started.set()
        await release.wait()

    monkeypatch.setattr(worker, "_wait_send_slot", wait_slot)
    delivery = asyncio.create_task(worker.deliver_widget_pending())
    try:
        await asyncio.wait_for(started.wait(), 3)
        assert await asyncio.wait_for(worker.delete_user_data(USER_ID, "widget-actor"), 3)
    finally:
        release.set()
        assert await delivery == 0
    worker.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_widget_cancellation_finishes_sqlite_ack_before_releasing_lock(queued, monkeypatch) -> None:
    worker = notifier(queued)
    entered, release = threading.Event(), threading.Event()
    original = queued.finish_widget_delivery

    def delayed_ack(*args, **kwargs):
        entered.set()
        assert release.wait(3), "Test did not release the widget acknowledgment"
        return original(*args, **kwargs)

    monkeypatch.setattr(queued, "finish_widget_delivery", delayed_ack)
    task = asyncio.create_task(worker.deliver_widget_pending())
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        if not task.done():
            if not task.cancelling():
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    assert queued.apply_widget_choice(
        USER_ID, message_id=MESSAGE_ID, callback_token=callback_token(worker.bot.send_message.await_args),
        revision=0, action="dismissed",
    ) == ("dismissed", 1)
    worker.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_widget_worker_runs_after_schedule_and_report_delivery(queued, monkeypatch) -> None:
    order: list[str] = []
    widget_sent = asyncio.Event()

    async def send_schedule():
        order.append("schedule")
        return 0

    async def send_reports():
        order.append("report")
        return 0

    async def send_widget(*args, **kwargs):
        order.append("widget")
        widget_sent.set()
        return SimpleNamespace(message_id=MESSAGE_ID)

    worker = notifier(queued, SimpleNamespace(send_message=AsyncMock(side_effect=send_widget)))
    monkeypatch.setattr(worker, "deliver_pending", send_schedule)
    monkeypatch.setattr(worker.report_delivery, "deliver_pending", send_reports)
    run = asyncio.create_task(worker.run_delivery_worker(idle_seconds=15))
    try:
        await asyncio.wait_for(widget_sent.wait(), 3)
    finally:
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    assert order == ["schedule", "report", "widget"]


@pytest.mark.asyncio
async def test_widget_batch_yields_after_a_regular_delivery_wakeup(queued) -> None:
    other_user = USER_ID + 1
    queued.save_profile(other_user, role="student", target="ИС-22")
    assert queued.queue_widget_campaign() == 1
    worker = notifier(queued)

    async def wake_reports(*args, **kwargs):
        worker.wake_reports()
        return SimpleNamespace(message_id=MESSAGE_ID)

    worker.bot.send_message.side_effect = wake_reports
    assert await worker.deliver_widget_pending() == 1
    worker.bot.send_message.assert_awaited_once()
    assert queued.pending_widget_deliveries(limit=10, now=NOW) == [other_user]


@pytest.mark.asyncio
async def test_widget_uncertain_attempt_leaves_rest_of_batch_pending(queued) -> None:
    other_user = USER_ID + 1
    queued.save_profile(other_user, role="student", target="ИС-22")
    assert queued.queue_widget_campaign() == 1
    worker = notifier(queued)
    worker.bot.send_message.side_effect = [
        TelegramNetworkError(
            method=SendMessage(chat_id=USER_ID, text=GUIDE_URL), message="Connection lost",
        ),
        SimpleNamespace(message_id=MESSAGE_ID),
    ]

    assert await worker.deliver_widget_pending() == 0
    worker.bot.send_message.assert_awaited_once()
    assert queued.pending_widget_deliveries(limit=10, now=NOW) == [other_user]
    assert not worker._pending_event.is_set()
    assert await worker.deliver_widget_pending() == 1
    assert [call.args[0] for call in worker.bot.send_message.await_args_list] == [USER_ID, other_user]
