import sqlite3
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import pytest

from schedule_bot.maintenance import backup_before_migration
from schedule_bot.repository import ScheduleRepository


NOW = datetime(2026, 12, 3, 8, tzinfo=timezone.utc)


@pytest.fixture
def repo(tmp_path: Path) -> ScheduleRepository:
    return ScheduleRepository(tmp_path / "schedule.db")


def test_widget_migration_preserves_profiles_and_requires_launch(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    legacy = ScheduleRepository(path)
    legacy.SCHEMA_VERSION = 12
    legacy.save_profile(100, role="student", target="ИС-22")
    legacy.save_profile(101, role="teacher", target="Учитель")
    legacy.save_profile(102, role="student", target="ИС-21", notifications=False)

    repo = ScheduleRepository(path)
    assert repo.widget_campaign_count() == 1
    assert repo.current_schema_version() == ScheduleRepository.SCHEMA_VERSION
    assert repo.get_profile(102)["notifications"] is False
    assert repo.pending_widget_deliveries(limit=10, now=NOW) == []
    repo.save_profile(103, role="student", target="ИС-22", enqueue_widget=True)
    assert repo.pending_widget_deliveries(limit=10, now=NOW) == []

    assert repo.widget_campaign_count() == 2
    assert repo.queue_widget_campaign(limit=1) == 1
    assert repo.widget_campaign_count() == 1
    assert repo.queue_widget_campaign(limit=1) == 1
    assert repo.queue_widget_campaign(limit=1) == 0
    assert repo.pending_widget_deliveries(limit=10, now=NOW) == [100, 103]


def test_empty_launch_enables_persistent_onboarding_without_duplicates(repo: ScheduleRepository) -> None:
    assert repo.queue_widget_campaign() == 0
    restarted = ScheduleRepository(repo.database_path)
    restarted.save_profile(100, role="student", target="ИС-22", enqueue_widget=True)
    restarted.save_profile(100, role="student", target="ИС-21", enqueue_widget=True)
    restarted.save_profile(101, role="teacher", target="Учитель", enqueue_widget=True)
    restarted.save_profile(101, role="student", target="ИС-21", enqueue_widget=True)
    restarted.save_profile(102, role="teacher", target="Учитель", notifications=False)
    restarted.save_profile(102, role="student", target="ИС-21", enqueue_widget=True)

    assert restarted.get_profile(102)["notifications"] is False
    assert restarted.queue_widget_campaign() == 0
    assert restarted.pending_widget_deliveries(limit=10, now=NOW) == [100, 101]


def test_campaign_activation_honors_an_existing_start_deadline(repo: ScheduleRepository) -> None:
    repo.record_widget_start(100, started_at=NOW)
    repo.save_profile(100, role="student", target="ИС-22", enqueue_widget=True)
    assert repo.queue_widget_campaign() == 1
    assert repo.begin_widget_delivery(100, now=NOW + timedelta(minutes=9)) is None
    assert repo.pending_widget_deliveries(limit=10, now=NOW + timedelta(minutes=10)) == [100]


def test_delete_user_data_removes_start_deadline_before_registration(repo: ScheduleRepository) -> None:
    repo.record_widget_start(100, started_at=NOW)
    assert repo.delete_user_data(100, "actor-key")
    assert not repo.delete_user_data(100, "actor-key")
    repo.queue_widget_campaign()
    new_start = NOW + timedelta(minutes=30)
    repo.record_widget_start(100, started_at=new_start)
    repo.save_profile(100, role="student", target="ИС-22", enqueue_widget=True)
    assert repo.pending_widget_deliveries(limit=10, now=new_start) == []
    assert repo.pending_widget_deliveries(limit=10, now=new_start + timedelta(minutes=10)) == [100]


def test_start_deadline_migration_preserves_existing_reminders_and_backup(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    legacy = ScheduleRepository(path)
    legacy.SCHEMA_VERSION = 13
    legacy.save_profile(100, role="student", target="ИС-22")
    legacy.save_profile(101, role="student", target="ИС-22")
    retry_at = NOW + timedelta(minutes=30)
    with legacy._connect() as connection:
        connection.executemany(
            "INSERT INTO widget_reminders(user_id, next_attempt_at, updated_at) VALUES (?, ?, ?)",
            [(100, "", NOW.isoformat()), (101, retry_at.isoformat(), NOW.isoformat())],
        )
        connection.commit()
    _, token = legacy.begin_widget_delivery(100, now=NOW)
    assert legacy.finish_widget_delivery(100, status="sent", now=NOW, message_id=900)

    repo = ScheduleRepository(path)
    backup = backup_before_migration(repo, tmp_path / "backups", now=NOW)
    assert backup is not None
    repo.initialize()
    assert repo.current_schema_version() == ScheduleRepository.SCHEMA_VERSION
    assert ScheduleRepository(backup).current_schema_version() == 13
    assert repo.pending_widget_deliveries(limit=10, now=NOW) == []
    assert repo.pending_widget_deliveries(limit=10, now=retry_at) == [101]
    assert repo.apply_widget_choice(
        100, message_id=900, callback_token=token, revision=0, action="installed",
    ) == ("installed", 1)


def test_widget_onboarding_rolls_back_profile_if_queue_write_fails(repo: ScheduleRepository) -> None:
    repo.queue_widget_campaign()
    with repo._connect() as connection:
        connection.execute("""
            CREATE TRIGGER reject_widget_reminder BEFORE INSERT ON widget_reminders
            BEGIN SELECT RAISE(ABORT, 'test queue write failure'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="test queue write failure"):
        repo.save_profile(100, role="student", target="ИС-22", enqueue_widget=True)

    assert repo.get_profile(100) is None
    assert repo.pending_widget_deliveries(limit=10, now=NOW) == []


def test_delivery_rechecks_eligibility_and_removes_ineligible_rows_from_pending(
    repo: ScheduleRepository,
) -> None:
    repo.save_profile(100, role="student", target="ИС-22")
    repo.save_profile(101, role="student", target="ИС-22")
    assert repo.queue_widget_campaign() == 2
    repo.set_notifications(100, False)
    repo.save_profile(101, role="teacher", target="Учитель")
    assert repo.pending_widget_deliveries(limit=2, now=NOW) == [100, 101]
    assert repo.begin_widget_delivery(100, now=NOW) is None
    assert repo.begin_widget_delivery(101, now=NOW) is None
    assert repo.pending_widget_deliveries(limit=2, now=NOW) == []


def test_uncertain_delivery_stays_out_of_queue_and_explicit_retry_is_due_later(
    repo: ScheduleRepository,
) -> None:
    repo.save_profile(100, role="student", target="ИС-22")
    assert repo.queue_widget_campaign() == 1
    first_attempt = repo.begin_widget_delivery(100, now=NOW)
    assert first_attempt is not None
    assert first_attempt[0] == 1
    restarted = ScheduleRepository(repo.database_path)
    assert restarted.queue_widget_campaign() == 0
    assert restarted.pending_widget_deliveries(limit=10, now=NOW) == []
    assert restarted.begin_widget_delivery(100, now=NOW) is None

    due = NOW + timedelta(seconds=30)
    assert restarted.finish_widget_delivery(100, status="pending", now=NOW, retry_at=due)
    assert restarted.pending_widget_deliveries(limit=10, now=due - timedelta(seconds=1)) == []
    assert restarted.begin_widget_delivery(100, now=NOW) is None
    assert restarted.pending_widget_deliveries(limit=10, now=due) == [100]
    second_attempt = restarted.begin_widget_delivery(100, now=due)
    assert second_attempt is not None
    assert second_attempt[0] == 2
    assert second_attempt[1] != first_attempt[1]
    assert restarted.apply_widget_choice(
        100, message_id=900, callback_token=first_attempt[1], revision=0, action="installed",
    ) is None
    assert restarted.finish_widget_delivery(100, status="sent", now=due, message_id=900)
    assert not restarted.finish_widget_delivery(100, status="failed", now=due)
    assert restarted.pending_widget_deliveries(limit=10, now=due) == []


def test_widget_choice_is_message_bound_revision_checked_and_removed_with_profile(
    repo: ScheduleRepository,
) -> None:
    repo.save_profile(100, role="student", target="ИС-22")
    repo.save_profile(101, role="student", target="ИС-21")
    repo.queue_widget_campaign()
    attempt = repo.begin_widget_delivery(100, now=NOW)
    assert attempt is not None
    assert attempt[0] == 1
    callback_token = attempt[1]
    assert repo.finish_widget_delivery(100, status="sent", now=NOW, message_id=900)

    assert repo.apply_widget_choice(
        101, message_id=900, callback_token=callback_token, revision=0, action="dismissed",
    ) is None
    assert repo.apply_widget_choice(
        100, message_id=901, callback_token=callback_token, revision=0, action="dismissed",
    ) is None
    choice = partial(repo.apply_widget_choice, 100, message_id=900, callback_token=callback_token)
    assert choice(revision=0, action="installed") == ("installed", 1)
    assert choice(revision=0, action="dismissed") == ("installed", 1)
    assert choice(revision=1, action="undo") == (None, 2)
    assert choice(revision=1, action="undo") == (None, 2)
    assert choice(revision=2, action="dismissed") == ("dismissed", 3)
    assert repo.get_profile(100)["notifications"] is True
    assert repo.queue_widget_campaign() == 0
    assert repo.pending_widget_deliveries(limit=10, now=NOW) == [101]

    assert repo.delete_user_data(100, "actor-key")
    assert choice(revision=3, action="undo") is None
    repo.save_profile(100, role="student", target="ИС-22", enqueue_widget=True)
    assert repo.pending_widget_deliveries(limit=10, now=NOW) == [100, 101]


def test_widget_callback_recovers_unacknowledged_send_across_restart(repo: ScheduleRepository) -> None:
    repo.save_profile(100, role="student", target="ИС-22")
    repo.queue_widget_campaign()
    attempt = repo.begin_widget_delivery(100, now=NOW)
    assert attempt is not None
    callback_token = attempt[1]

    restarted = ScheduleRepository(repo.database_path)
    choice = partial(restarted.apply_widget_choice, 100, message_id=900, callback_token=callback_token)
    assert choice(callback_token="different-token", revision=0, action="installed") is None
    assert choice(message_id=0, revision=0, action="installed") is None
    assert choice(revision=1, action="installed") is None
    assert choice(revision=0, action="undo") is None
    assert restarted.pending_widget_deliveries(limit=10, now=NOW) == []

    assert choice(revision=0, action="installed") == ("installed", 1)
    assert choice(message_id=901, revision=1, action="undo") is None
    assert choice(revision=1, action="undo") == (None, 2)
    assert not restarted.finish_widget_delivery(100, status="failed", now=NOW)
    assert restarted.queue_widget_campaign() == 0
    assert restarted.pending_widget_deliveries(limit=10, now=NOW) == []
