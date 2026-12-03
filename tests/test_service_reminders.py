from datetime import datetime
from unittest.mock import Mock

import pytest

from sadoc import service
from sadoc.config import ConfigError, load
from sadoc.state import State


def stamp(local):
    return datetime.fromisoformat(local).timestamp()


def configure(tmp_path, reminder=None):
    path = tmp_path / "config.toml"
    content = '[service]\nwindow = "22:00-03:00"\ntimezone = "Europe/Warsaw"\n'
    if reminder:
        content += f'reminder_time = "{reminder}"\n'
    path.write_text(content + "[notify]\nreview_reminder_hours=7\nmerge_reminder_hours=10\n")
    return load(path)


def test_reminders_are_opt_in(tmp_path):
    assert configure(tmp_path).service.reminder_time is None
    with pytest.raises(ConfigError, match="reminder_time"):
        configure(tmp_path, "25:04")


def test_daily_reminder_outside_work_window_and_across_restarts(tmp_path, monkeypatch):
    cfg = configure(tmp_path, "09:00")
    clock = [stamp("2026-03-28T08:59:58+01:00")]
    monkeypatch.setattr(service.time, "time", lambda: clock[0])
    state = State(tmp_path / "state.db")
    worker = Mock(cfg=cfg, state=state)
    daemon = service.Service(worker, Mock(manual_pending=Mock(return_value=False)))
    daemon.tick()
    worker.sweep_reminders.assert_not_called()
    clock[0] += 30
    daemon.tick()
    daemon.tick()
    worker.sweep_reminders.assert_called_once_with(review_after_h=7, merge_after_h=10)
    daemon.queue.claim.assert_not_called()
    state.close()

    state = State(tmp_path / "state.db")
    worker.state = state
    # A clock correction and restart cannot dispatch a second sweep on the same day.
    clock[0] -= 50
    daemon = service.Service(worker, Mock(manual_pending=Mock(return_value=False)))
    clock[0] += 100
    daemon.tick()
    worker.sweep_reminders.assert_called_once()
    clock[0] = stamp("2026-03-29T09:00:15+02:00")
    daemon.tick()
    assert worker.sweep_reminders.call_count == 2
    state.close()


def test_service_skips_missed_reminder_during_downtime(tmp_path, monkeypatch):
    state = State(tmp_path / "state.db")
    worker = Mock(cfg=configure(tmp_path, "09:00"), state=state)
    clock = [stamp("2026-12-01T10:00:00+01:00")]
    monkeypatch.setattr(service.time, "time", lambda: clock[0])
    daemon = service.Service(worker, Mock(manual_pending=Mock(return_value=False)))
    daemon.tick()
    worker.sweep_reminders.assert_not_called()
    # While the service is running, a job spanning the deadline defers the sweep.
    clock[0] = stamp("2026-12-02T09:16:00+01:00")
    daemon.tick()
    worker.sweep_reminders.assert_called_once()
    state.close()


def test_notifications_disabled_skips_sweep(tmp_path, monkeypatch):
    state = State(tmp_path / "state.db")
    worker = Mock(cfg=configure(tmp_path, "09:00"), state=state, notifier=None)
    clock = [stamp("2026-12-01T08:00:00+01:00")]
    monkeypatch.setattr(service.time, "time", lambda: clock[0])
    daemon = service.Service(worker, Mock(manual_pending=Mock(return_value=False)))
    clock[0] += 3600
    daemon.tick()
    worker.sweep_reminders.assert_not_called()
    state.close()


def test_running_job_can_defer_a_reminder_past_midnight(tmp_path, monkeypatch):
    state = State(tmp_path / "state.db")
    worker = Mock(cfg=configure(tmp_path, "21:45"), state=state)
    clock = [stamp("2026-12-01T21:40:00+01:00")]
    monkeypatch.setattr(service.time, "time", lambda: clock[0])
    daemon = service.Service(worker, Mock(manual_pending=Mock(return_value=False)))
    clock[0] = stamp("2026-12-02T04:05:00+01:00")
    daemon.tick()
    worker.sweep_reminders.assert_called_once()
    clock[0] = stamp("2026-12-02T21:45:00+01:00")
    daemon.tick()
    assert worker.sweep_reminders.call_count == 2
    state.close()
