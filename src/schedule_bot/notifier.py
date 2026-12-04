from __future__ import annotations

import asyncio
import html
import heapq
import logging
import os
from datetime import date, datetime, timedelta, timezone
from dataclasses import dataclass
from collections.abc import Iterable
from contextlib import AsyncExitStack
from time import monotonic
from typing import Callable, Literal, cast
from weakref import WeakKeyDictionary, WeakValueDictionary

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramRetryAfter,
)
from aiogram.types import LinkPreviewOptions
from schedule_bot.analytics import UsageAnalytics
from schedule_bot.domain import ImportResult
from schedule_bot.delivery_audit import begin_attempt, record_attempt
from schedule_bot.message_utils import split_message
from schedule_bot.repository import ScheduleRepository
from schedule_bot.async_repository import repository_async
from schedule_bot.security import redact_secrets, safe_exception_text
from schedule_bot.schedule_media import change_photo, schedule_photo, snapshot_changes, snapshot_lessons
from schedule_bot.schedule_controls import schedule_view_keyboard
from schedule_bot.reports.service import notification_report_button, bind_report_message
from schedule_bot.reports.delivery import ReportDelivery
from schedule_bot.widget_reminders import widget_keyboard, widget_message, widget_send_once


logger = logging.getLogger(__name__)
_split_message = split_message  # Compatibility for callers of the former helper.
_WIDGET_BATCH_SIZE = 10
_WIDGET_MAX_ATTEMPTS = 5
_WIDGET_REQUEST_TIMEOUT = 60
_destination_locks: WeakKeyDictionary[
    asyncio.AbstractEventLoop, WeakValueDictionary[tuple[str, str, int], asyncio.Lock]
] = WeakKeyDictionary()


def _destination_lock(
    repository: ScheduleRepository, destination_kind: str, destination_id: int
) -> asyncio.Lock:
    locks = _destination_locks.setdefault(asyncio.get_running_loop(), WeakValueDictionary())
    key = (os.path.normcase(str(repository.database_path.resolve())), destination_kind, destination_id)
    return locks.setdefault(key, asyncio.Lock())


async def migrate_group_chat(
    repository: ScheduleRepository, old_chat_id: int, new_chat_id: int,
    *, now: datetime | None = None,
) -> bool:
    """Serialize migration with sends, settings changes and pin synchronization."""
    from schedule_bot.pinning import _chat_pin_lock

    async with AsyncExitStack() as stack:
        for chat_id in sorted({old_chat_id, new_chat_id}):
            await stack.enter_async_context(_chat_pin_lock(repository, chat_id))
        for chat_id in sorted({old_chat_id, new_chat_id}):
            await stack.enter_async_context(_destination_lock(repository, "chat", chat_id))
        changed = await repository_async(repository).migrate_chat(old_chat_id, new_chat_id, now=now)
    if changed:
        logger.info("Telegram group migration applied")
    return changed


@dataclass(slots=True)
class _DeliveryBudget:
    remaining: int


class ScheduleNotifier:
    def __init__(
        self,
        bot: Bot,
        repository: ScheduleRepository,
        admin_ids: tuple[int, ...],
        *,
        analytics: UsageAnalytics | None = None,
        broadcast_interval: float = 0.05,
        private_interval: float = 1.1,
        group_interval: float = 3.1,
        clock: Callable[[], datetime] | None = None,
        widget_guide_url: str | None = None,
    ) -> None:
        self.bot = bot
        self.repository = repository
        self.admin_ids = admin_ids
        self.analytics = analytics
        self.broadcast_interval = broadcast_interval
        self.private_interval = private_interval
        self.group_interval = group_interval
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._delivery_lock = asyncio.Lock()
        self._pending_event = asyncio.Event()
        self._worker_running = False
        self._next_broadcast_at = 0.0
        self._next_destination_at: dict[tuple[str, int], float] = {}
        self._destination_expirations: list[tuple[float, tuple[str, int]]] = []
        self._pause_until = 0.0
        self._widget_text = widget_message(widget_guide_url) if widget_guide_url else None
        self.report_delivery = ReportDelivery(
            bot, repository, admin_ids, wait_send_slot=self._wait_send_slot, clock=self._clock, pause=self._pause_delivery,
        )

    def wake_reports(self) -> None:
        self._pending_event.set()

    def _pause_delivery(self, seconds: float) -> None:
        self._pause_until = max(self._pause_until, monotonic() + max(1, seconds))

    async def notify_import(self, result: ImportResult) -> None:
        # Deliveries already committed atomically with the schedule.
        self._pending_event.set()
        if not self._worker_running:
            await self.deliver_pending()

    async def delete_user_data(self, user_id: int, actor_key: str | Iterable[str]) -> bool:
        # Wait for an in-flight API request and its analytics, then purge both.
        # Rate-limit sleeps happen outside this lock, so they cannot delay deletion.
        async with _destination_lock(self.repository, "report_user", user_id), _destination_lock(self.repository, "user", user_id):
            deleted = await repository_async(self.repository).delete_user_data(
                user_id, actor_key
            )
            self._next_destination_at.pop(("user", user_id), None)
            self._destination_expirations = [
                entry for entry in self._destination_expirations
                if entry[1] != ("user", user_id)
            ]
            heapq.heapify(self._destination_expirations)
            return deleted

    async def notify_admins_error(
        self,
        error: Exception,
        *,
        context: str = "автоматического обновления расписания",
    ) -> None:
        text = html.escape(
            (
                f"Ошибка {redact_secrets(context)[:200]}: {type(error).__name__}: "
                f"{safe_exception_text(error)}"
            )[:650]
        )
        try:
            await asyncio.to_thread(
                self.repository.enqueue_admin_error,
                text,
                self.admin_ids,
                now=self._clock(),
                dedupe_seconds=6 * 60 * 60,
            )
        except Exception:
            # A broken SQLite database must still produce a critical alert.
            # Persistence cannot help until the database becomes writable again.
            logger.exception("Could not persist critical administrator alert")
            for admin_id in self.admin_ids:
                await self._wait_send_slot("user", admin_id)
                async with _destination_lock(self.repository, "user", admin_id):
                    try:
                        await self.bot.send_message(admin_id, text)
                    except Exception:
                        logger.exception("Could not notify administrator %s", admin_id)
            return
        await self.notify_admin_pending()

    async def notify_admin_pending(self) -> None:
        self._pending_event.set()
        if not self._worker_running:
            await self.deliver_admin_pending()

    async def run_delivery_worker(self, *, idle_seconds: float = 5.0) -> None:
        self._worker_running = True
        logger.info("Notification delivery worker started")
        try:
            while True:
                self._prune_send_slots()
                self._pending_event.clear()
                try:
                    sent_count = await self.deliver_pending()
                except Exception:
                    logger.exception("Notification worker failed; retrying")
                    sent_count = 0
                try:
                    await self.report_delivery.deliver_pending()
                except Exception as error:
                    logger.warning("Report worker failed; retrying (%s)", type(error).__name__)
                if sent_count:
                    logger.info("Notification worker delivered %s messages", sent_count)
                if sent_count == 100:
                    await asyncio.sleep(0)
                    continue
                try:
                    await self.deliver_widget_pending()
                except Exception as error:
                    logger.warning("Widget reminder worker failed; retrying (%s)", type(error).__name__)
                try:
                    await asyncio.wait_for(
                        self._pending_event.wait(), timeout=idle_seconds
                    )
                except TimeoutError:
                    pass
        finally:
            self._worker_running = False

    async def deliver_widget_pending(self, *, limit: int = _WIDGET_BATCH_SIZE) -> int:
        text = self._widget_text
        if text is None:
            return 0
        async with self._delivery_lock:
            if monotonic() < self._pause_until:
                return 0
            recipients = await repository_async(self.repository).pending_widget_deliveries(
                limit=limit, now=self._clock(),
            )
            sent = 0
            for user_id in recipients:
                if self._pending_event.is_set() or monotonic() < self._pause_until:
                    break
                outcome = await self._deliver_widget(user_id, text)
                if outcome == "stop":
                    break
                if outcome == "sent":
                    sent += 1
            else:
                if len(recipients) == limit:
                    self._pending_event.set()
            return sent

    async def _deliver_widget(self, user_id: int, text: str) -> Literal["sent", "skip", "stop"]:
        await self._wait_send_slot("user", user_id)
        async with _destination_lock(self.repository, "user", user_id):
            if self._pending_event.is_set():
                return "stop"
            repo = repository_async(self.repository)
            reservation = await repo.begin_widget_delivery(user_id, now=self._clock())
            if reservation is None:
                return "skip"
            attempt, callback_token = reservation
            markup = widget_keyboard(user_id, callback_token)

            try:
                async with asyncio.timeout(_WIDGET_REQUEST_TIMEOUT):
                    with widget_send_once():
                        message = await self.bot.send_message(
                            user_id, text, parse_mode="HTML", reply_markup=markup,
                            link_preview_options=LinkPreviewOptions(is_disabled=True),
                        )
            except TelegramRetryAfter as error:
                retry_after = max(1, error.retry_after)
                self._pause_delivery(retry_after)
                now = self._clock()
                if attempt < _WIDGET_MAX_ATTEMPTS:
                    await repo.finish_widget_delivery(
                        user_id, status="pending", now=now,
                        retry_at=now + timedelta(seconds=retry_after),
                    )
                else:
                    await repo.finish_widget_delivery(user_id, status="failed", now=now)
                return "stop"
            except (TelegramForbiddenError, TelegramBadRequest):
                await repo.finish_widget_delivery(user_id, status="failed", now=self._clock())
                return "skip"
            except Exception as error:
                # The reservation is already uncertain. Telegram might have
                # accepted the message before the response was lost.
                logger.warning("Widget reminder delivery uncertain (%s)", type(error).__name__)
                return "stop"

            message_id = getattr(message, "message_id", None)
            if type(message_id) is not int or message_id <= 0:
                logger.warning("Widget reminder delivery returned no usable message ID")
                return "stop"
            acknowledged = await repo.finish_widget_delivery(
                user_id, status="sent", now=self._clock(), message_id=message_id,
            )
            return "sent" if acknowledged else "stop"

    async def deliver_pending(self, *, limit: int = 100) -> int:
        if not isinstance(limit, int) or limit < 1:
            raise ValueError("Delivery limit must be positive")
        async with self._delivery_lock:
            budget = _DeliveryBudget(limit)
            sent_count = await self._deliver_admin_pending(limit=limit, budget=budget)
            blocked_destinations: set[tuple[str, int]] = set()
            attempted_ids: set[int] = set()
            while budget.remaining:
                batch = await asyncio.to_thread(
                    self.repository.pending_notifications,
                    limit=budget.remaining,
                    now=self._clock(),
                )
                candidates = [
                    delivery
                    for delivery in batch
                    if int(delivery["id"]) not in attempted_ids
                    and (
                        str(delivery["destination_kind"]),
                        int(delivery["destination_id"]),
                    )
                    not in blocked_destinations
                ]
                if not candidates:
                    break
                for delivery in candidates:
                    if not budget.remaining:
                        break
                    budget.remaining -= 1
                    attempted_ids.add(int(delivery["id"]))
                    destination_id = int(delivery["destination_id"])
                    destination_kind = cast(
                        Literal["user", "chat"], delivery["destination_kind"]
                    )
                    delivered = await self._deliver(delivery)
                    if delivered:
                        sent_count += 1
                    else:
                        blocked_destinations.add((destination_kind, destination_id))
            if not budget.remaining:
                self._pending_event.set()
            return sent_count

    async def deliver_admin_pending(self, *, limit: int = 100) -> int:
        """Retry persisted administrator messages, even without a new source check."""
        async with self._delivery_lock:
            return await self._deliver_admin_pending(limit=limit)

    async def _deliver_admin_pending(
        self, *, limit: int, budget: _DeliveryBudget | None = None
    ) -> int:
        if not isinstance(limit, int) or limit < 1:
            raise ValueError("Delivery limit must be positive")
        budget = budget if budget is not None else _DeliveryBudget(limit)
        sent_count = 0
        attempted_ids: set[int] = set()
        while budget.remaining:
            batch = await asyncio.to_thread(
                self.repository.pending_admin_notifications,
                limit=budget.remaining,
                now=self._clock(),
            )
            candidates = [row for row in batch if int(row["id"]) not in attempted_ids]
            if not candidates:
                break
            for delivery in candidates:
                if not budget.remaining:
                    break
                budget.remaining -= 1
                attempted_ids.add(int(delivery["id"]))
                if await self._deliver_admin(delivery):
                    sent_count += 1
        if not budget.remaining:
            self._pending_event.set()
        return sent_count

    async def _deliver_admin(self, delivery: dict[str, object]) -> bool:
        delivery_id = int(delivery["id"])
        admin_id = int(delivery["destination_id"])
        await self._wait_send_slot("user", admin_id)
        async with _destination_lock(self.repository, "user", admin_id):
            # Another notifier or a recovery may have completed/canceled it while waiting.
            if not await asyncio.to_thread(
                self.repository.admin_notification_is_sendable,
                delivery_id,
                now=self._clock(),
            ):
                return False
            permanent = False
            retry_after: float | None = None
            attempt_id = await asyncio.to_thread(
                begin_attempt, self.repository, admin_notification_id=delivery_id,
                now=self._clock(),
            )
            error_category = "send_error"
            try:
                message = await self.bot.send_message(admin_id, str(delivery["text"]))
            except asyncio.CancelledError:
                await self._record_attempt_failure(attempt_id, "interrupted")
                raise
            except TelegramRetryAfter as error:
                error_category = type(error).__name__
                retry_after = max(1, error.retry_after)
                self._pause_until = max(
                    self._pause_until, monotonic() + min(retry_after, 3600)
                )
                error_text = f"{type(error).__name__}: {safe_exception_text(error)}"
                logger.warning("Delivery attempt %s rate limited", attempt_id)
            except (TelegramForbiddenError, TelegramBadRequest) as error:
                error_category = type(error).__name__
                permanent = True
                error_text = f"{type(error).__name__}: {safe_exception_text(error)}"
                logger.warning(
                    "Delivery attempt %s rejected (%s)",
                    attempt_id,
                    type(error).__name__,
                )
            except Exception as error:
                error_category = type(error).__name__
                error_text = f"{type(error).__name__}: {safe_exception_text(error)}"
                logger.warning(
                    "Delivery attempt %s uncertain (%s)",
                    attempt_id,
                    type(error).__name__,
                )
            else:
                await self._acknowledge_delivery(
                    delivery_id, admin=True, attempt_id=attempt_id,
                    message_id=getattr(message, "message_id", None),
                )
                return True
            await self._record_attempt_failure(
                attempt_id, error_category, rejected=permanent or retry_after is not None,
            )
            await asyncio.to_thread(
                self.repository.mark_admin_notification_failed,
                delivery_id,
                error_text,
                permanent=permanent,
                retry_after=retry_after,
                now=self._clock(),
            )
            return False

    async def _acknowledge_delivery(
        self, delivery_id: int, *, admin: bool = False,
        attempt_id: int | None = None, message_id: int | None = None, following_chunks: int = 0,
    ) -> None:
        # Telegram has already accepted this message. Finish the SQLite commit
        # before releasing its destination lock, including on graceful shutdown.
        async def acknowledge() -> None:
            known_message_id = (
                message_id if isinstance(message_id, int) and not isinstance(message_id, bool)
                else None
            )
            if attempt_id is not None:
                try:
                    await asyncio.to_thread(
                        record_attempt, self.repository, attempt_id, "accepted",
                        telegram_message_id=known_message_id, now=self._clock(),
                    )
                except Exception as error:
                    logger.error(
                        "Delivery attempt %s accepted response could not be recorded (%s)",
                        attempt_id, type(error).__name__,
                    )
                    raise
            try:
                if admin:
                    await asyncio.to_thread(
                        self.repository.mark_admin_notification_sent,
                        delivery_id, now=self._clock(),
                    )
                else:
                    if following_chunks:
                        await asyncio.to_thread(self.repository.mark_notification_sent, delivery_id, following_chunks=following_chunks)
                    else:
                        await asyncio.to_thread(self.repository.mark_notification_sent, delivery_id)
            except Exception as error:
                if attempt_id is not None:
                    logger.error(
                        "Delivery attempt %s acknowledgment failed (%s)",
                        attempt_id, type(error).__name__,
                    )
                    await self._record_attempt_failure(
                        attempt_id, "acknowledgment_failed", accepted=True,
                    )
                raise
            if attempt_id is not None:
                try:
                    await asyncio.to_thread(
                        record_attempt, self.repository, attempt_id, "sent",
                        telegram_message_id=known_message_id, now=self._clock(),
                    )
                except Exception as error:
                    logger.error(
                        "Delivery attempt %s final journal update failed (%s)",
                        attempt_id, type(error).__name__,
                    )
                    raise

        acknowledgment = asyncio.create_task(acknowledge())
        try:
            await asyncio.shield(acknowledgment)
        except asyncio.CancelledError:
            await acknowledgment
            raise

    async def _record_attempt_failure(
        self, attempt_id: int, category: str, *, rejected: bool = False,
        accepted: bool = False,
    ) -> None:
        outcome = "accepted" if accepted else "rejected" if rejected else "uncertain"
        operation = asyncio.create_task(asyncio.to_thread(
            record_attempt, self.repository, attempt_id, outcome,
            error_category=category, now=self._clock(),
        ))
        try:
            await asyncio.shield(operation)
        except asyncio.CancelledError:
            await operation
            raise
        except Exception as error:
            # The initial uncertain row is already durable. Do not log request data.
            logger.error(
                "Could not update delivery attempt %s (%s)", attempt_id, type(error).__name__,
            )

    async def _wait_send_slot(self, destination_kind: str, destination_id: int) -> None:
        self._prune_send_slots()
        destination_key = (destination_kind, destination_id)
        ready_at = max(
            self._next_broadcast_at,
            self._next_destination_at.get(destination_key, 0.0),
            self._pause_until,
        )
        delay = ready_at - monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        now = monotonic()
        self._next_broadcast_at = now + self.broadcast_interval
        destination_interval = (
            self.private_interval if destination_kind == "user" else self.group_interval
        )
        self._prune_send_slots()
        if destination_interval > 0:
            expires = now + destination_interval
            self._next_destination_at[destination_key] = expires
            heapq.heappush(self._destination_expirations, (expires, destination_key))

    def _prune_send_slots(self) -> None:
        now = monotonic()
        while self._destination_expirations and self._destination_expirations[0][0] <= now:
            expires, key = heapq.heappop(self._destination_expirations)
            if self._next_destination_at.get(key) == expires:
                self._next_destination_at.pop(key, None)

    async def _track_delivery(
        self,
        event_type: str,
        destination_id: int,
        destination_kind: Literal["user", "chat"],
        chat_type: str,
    ) -> None:
        if self.analytics is None:
            return
        try:
            await self.analytics.track(
                event_type,
                actor_id=destination_id,
                actor_kind=destination_kind,
                chat_type=chat_type,
            )
        except Exception:
            # A statistics failure must not put an already sent message back
            # into pending or interrupt durable retry bookkeeping.
            logger.exception("Could not record notification delivery statistics")

    async def _deliver(self, delivery: dict[str, object]) -> bool:
        delivery = dict(delivery)
        # One redirect is sufficient for group -> supergroup conversion. Keep
        # pathological repeated redirects bounded and durably retryable.
        for migration_attempt in range(2):
            destination = await asyncio.to_thread(
                self.repository.notification_destination, int(delivery["id"]),
            )
            if destination is None:
                return False
            delivery.update(destination)
            try:
                return await self._deliver_to_destination(delivery)
            except TelegramMigrateToChat as error:
                if delivery["destination_kind"] != "chat" or migration_attempt:
                    await asyncio.to_thread(
                        self.repository.mark_notification_failed, int(delivery["id"]),
                        "TelegramMigrateToChat: repeated or invalid migration", now=self._clock(),
                    )
                    return False
                await migrate_group_chat(
                    self.repository, int(delivery["destination_id"]), error.migrate_to_chat_id,
                    now=self._clock(),
                )
        return False

    async def _deliver_to_destination(self, delivery: dict[str, object]) -> bool:
        delivery_id = int(delivery["id"])
        destination_id = int(delivery["destination_id"])
        destination_kind = cast(Literal["user", "chat"], delivery["destination_kind"])
        chat_type = str(delivery["chat_type"])
        for attempt in range(2):
            await self._wait_send_slot(destination_kind, destination_id)
            async with _destination_lock(
                self.repository, destination_kind, destination_id
            ):
                # The profile or row may have disappeared during the wait or
                # while another notifier was sending an earlier chunk.
                if not await asyncio.to_thread(
                    self.repository.notification_is_sendable,
                    delivery_id,
                    now=self._clock(),
                    expected_destination_id=destination_id,
                ):
                    return False
                error_text = ""
                permanent = False
                retry_after: float | None = None
                attempt_id = await asyncio.to_thread(
                    begin_attempt, self.repository, notification_id=delivery_id,
                    now=self._clock(),
                )
                error_category = "send_error"
                try:
                    payload = delivery.get("card_payload")
                    photo = None
                    markup = None
                    report = None
                    if payload:
                        day = date.fromisoformat(payload["date"])
                    if payload and payload.get("kind") == "changes":
                        if payload.get("render", True):
                            day_snapshots = {
                                key: snapshot_lessons(payload, key=key)
                                for key in ("before_lessons", "after_lessons") if key in payload
                            }
                            photo = await change_photo(
                                snapshot_changes(payload), role=payload["role"], target=payload["target"],
                                lesson_date=day, **day_snapshots,
                            )
                    elif payload:
                        report = await notification_report_button(self.repository, self.admin_ids, self.bot, delivery)
                        markup = schedule_view_keyboard(
                            destination_id if destination_kind == "user" else 0, day, as_card=True,
                            prefix="pnav" if destination_kind == "user" else "gnav",
                            report_button=report,
                        )
                        if payload.get("render", True):
                            photo = await schedule_photo(
                                snapshot_lessons(payload), role=payload["role"], target=payload["target"],
                                lesson_date=day, caption="Опубликовано новое расписание",
                            )
                    if photo is not None:
                        message = await self.bot.send_photo(
                            destination_id, photo.media, caption=photo.caption, parse_mode=None,
                            reply_markup=markup,
                        )
                    elif payload and payload.get("kind") != "changes":
                        message = await self.bot.send_message(
                            destination_id, str(delivery["text"]),
                            reply_markup=schedule_view_keyboard(
                                destination_id if destination_kind == "user" else 0, day, as_card=False,
                                prefix="pnav" if destination_kind == "user" else "gnav",
                                report_button=report,
                            ) if payload.get("last", True) else None,
                        )
                    else:
                        message = await self.bot.send_message(destination_id, str(delivery["text"]))
                    await bind_report_message(self.repository, report, message)
                except asyncio.CancelledError:
                    await self._record_attempt_failure(attempt_id, "interrupted")
                    raise
                except TelegramMigrateToChat:
                    await self._record_attempt_failure(attempt_id, "TelegramMigrateToChat", rejected=True)
                    # Release the old destination lock before acquiring both
                    # migration locks in their deterministic order.
                    raise
                except TelegramRetryAfter as error:
                    error_category = type(error).__name__
                    error_text = f"{type(error).__name__}: {safe_exception_text(error)}"
                    retry_after = max(1, error.retry_after)
                    self._pause_until = max(
                        self._pause_until, monotonic() + retry_after
                    )
                    logger.warning(
                        "Delivery attempt %s rate limited", attempt_id
                    )
                except TelegramForbiddenError as error:
                    error_category = type(error).__name__
                    error_text = f"{type(error).__name__}: {safe_exception_text(error)}"
                    permanent = True
                    logger.info("Delivery attempt %s rejected (%s)", attempt_id, error_category)
                except TelegramBadRequest as error:
                    error_category = type(error).__name__
                    error_text = f"{type(error).__name__}: {safe_exception_text(error)}"
                    permanent = True
                    logger.warning("Delivery attempt %s rejected (%s)", attempt_id, error_category)
                except Exception as error:
                    error_category = type(error).__name__
                    error_text = f"{type(error).__name__}: {safe_exception_text(error)}"
                    logger.warning("Delivery attempt %s uncertain (%s)", attempt_id, error_category)
                else:
                    # A database failure here remains an uncertain API outcome;
                    # it must not be classified as a permanent Telegram error.
                    await self._acknowledge_delivery(
                        delivery_id, attempt_id=attempt_id,
                        message_id=getattr(message, "message_id", None),
                        following_chunks=payload.get("following_chunks", 0) if photo is not None else 0,
                    )
                    await self._track_delivery(
                        "notification_sent", destination_id, destination_kind, chat_type
                    )
                    return True

                await self._record_attempt_failure(
                    attempt_id, error_category, rejected=permanent or retry_after is not None,
                )
                if permanent and destination_kind == "chat" and error_category == "TelegramForbiddenError":
                    await asyncio.to_thread(self.repository.deactivate_chat, destination_id)
                await asyncio.to_thread(
                    self.repository.mark_notification_failed,
                    delivery_id,
                    error_text,
                    permanent=permanent,
                    retry_after=retry_after,
                    now=self._clock(),
                )
                if retry_after is not None:
                    # Backoff starts when SQLite records the failure, which is
                    # later than the API response and its journal write. Do not
                    # revalidate the immediate retry a few milliseconds early.
                    self._pause_until = max(self._pause_until, monotonic() + retry_after)
                await self._track_delivery(
                    "notification_failed", destination_id, destination_kind, chat_type
                )
                # Keep one immediate, rate-limited retry; its wait is outside
                # the destination lock so /delete_me can finish in the meantime.
                if retry_after is None or attempt == 1:
                    return False
        return False
