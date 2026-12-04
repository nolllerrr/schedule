import sys
from datetime import datetime, timezone

import pytest

from schedule_bot import cli, config
from schedule_bot.repository import ScheduleRepository


@pytest.fixture
def widget_cli(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "_load_dotenv", lambda: None)
    monkeypatch.setattr(cli, "configure_console_logging", lambda: None)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "schedule.db"))
    monkeypatch.setenv("BACKUPS_PATH", str(tmp_path / "backups"))
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.setenv("WIDGET_GUIDE_URL", "https://schedule.example.test/widget")

    def run(*arguments: str) -> None:
        monkeypatch.setattr(sys, "argv", ["schedule-bot", "widget-campaign", *arguments])
        cli.main()

    return ScheduleRepository(tmp_path / "schedule.db"), run


def test_widget_campaign_preview_apply_and_repeat(widget_cli, capsys):
    repository, run = widget_cli
    repository.save_profile(1, role="student", target="ИС-22")
    repository.save_profile(2, role="student", target="ИС-22", notifications=False)
    repository.save_profile(3, role="teacher", target="Иванов")

    run()
    assert "eligible for the widget announcement: 1" in capsys.readouterr().out
    repository.save_profile(4, role="student", target="ИС-22", enqueue_widget=True)
    assert repository.pending_widget_deliveries(limit=10, now=datetime.now(timezone.utc)) == []

    run("--apply")
    assert "reminders queued: 2" in capsys.readouterr().out
    repository.save_profile(5, role="student", target="ИС-22", enqueue_widget=True)
    assert set(repository.pending_widget_deliveries(limit=10, now=datetime.now(timezone.utc))) == {1, 4, 5}

    run("--apply")
    assert "reminders queued: 0" in capsys.readouterr().out


def test_widget_campaign_cannot_activate_without_configured_guide(widget_cli, monkeypatch):
    repository, run = widget_cli
    monkeypatch.delenv("WIDGET_GUIDE_URL")

    with pytest.raises(SystemExit, match="WIDGET_GUIDE_URL"):
        run("--apply")

    assert not repository.database_path.exists()
