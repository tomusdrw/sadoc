import io
import json
import math
from datetime import datetime

import pytest

from sadoc import planner
from sadoc.config import Config, ConfigError, ModelSpec, load

DAY = 86400
NOW = datetime.fromisoformat("2026-06-15T12:00:00+00:00").timestamp()
SIGNALS = {
    "pushed_at": "2026-06-14T12:00:00Z",
    "updates": 4,
    "duration": 90,
    "previous_interval": 2 * DAY,
}


def service_config(tmp_path, window, timezone="UTC"):
    path = tmp_path / "config.toml"
    path.write_text(f'[service]\nwindow = "{window}"\ntimezone = "{timezone}"')
    return load(path)


def test_service_defaults():
    assert math.isinf(planner.remaining_window(Config(), NOW))


@pytest.mark.parametrize(
    ("window", "timezone"),
    [("24:01-06:00", "UTC"), ("12:00-12:00", "UTC"), ("all", "UTC"), ("24/7", "Moon/Base")],
)
def test_invalid_service_configuration(tmp_path, window, timezone):
    with pytest.raises(ConfigError, match="service"):
        service_config(tmp_path, window, timezone)


@pytest.mark.parametrize(
    ("instant", "remaining"),
    [
        ("2026-06-15T21:59:59+02:00", 0),
        ("2026-06-15T22:00:00+02:00", 8 * 3600),
        ("2026-06-16T05:59:59+02:00", 1),
        ("2026-06-16T06:00:00+02:00", 0),
        ("2026-03-28T22:00:00+01:00", 7 * 3600),
        ("2026-10-24T22:00:00+02:00", 9 * 3600),
    ],
)
def test_overnight_window_tracks_elapsed_seconds(tmp_path, instant, remaining):
    cfg = service_config(tmp_path, "22:00-06:00", "Europe/Warsaw")
    assert planner.remaining_window(cfg, datetime.fromisoformat(instant).timestamp()) == remaining


def test_window_boundary_in_dst_gap_or_fold(tmp_path):
    cfg = service_config(tmp_path, "00:00-02:30", "Europe/Warsaw")

    def remaining(ts):
        return planner.remaining_window(cfg, datetime.fromisoformat(ts).timestamp())

    assert remaining("2026-03-29T01:59:59+01:00") == 1
    assert remaining("2026-03-29T03:00:00+02:00") == 0
    assert remaining("2026-10-25T02:45:00+02:00") == 45 * 60
    assert remaining("2026-10-25T02:30:00+01:00") == 0


def mock_reply(monkeypatch, content):
    requests = []

    def respond(request, timeout):
        requests.append(request)
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())

    monkeypatch.setattr(planner.urllib.request, "urlopen", respond)
    return requests


def test_model_uses_only_schedule_signals_and_applies_bounded_interval(monkeypatch):
    cfg = Config(
        models={"planner": ModelSpec(model="schedule-model", base_url="http://model:8080/")}
    )
    monkeypatch.setenv("GH_TOKEN", "private-credential")
    requests = mock_reply(monkeypatch, '{"interval_days": 3, "reason": "Recent activity"}')
    outcome = planner.plan(cfg, now=NOW, **SIGNALS)
    assert outcome == (3 * DAY, "Recent activity")
    request = requests[0]
    assert request.full_url == "http://model:8080/v1/chat/completions"
    body = json.loads(request.data)
    assert body["model"] == "schedule-model"
    assert "tools" not in body
    assert b"private-credential" not in request.data
    assert not request.has_header("Authorization")
    inputs = json.loads(body["messages"][-1]["content"])
    assert inputs["days_since_push"] == 1
    assert inputs["updates"] == 4
    assert inputs["duration_seconds"] == 90
    assert inputs["previous_interval_days"] == 2


@pytest.mark.parametrize(("suggestion", "days"), [(0.1, 0.5), (400, 30)])
def test_model_interval_bounds(monkeypatch, suggestion, days):
    mock_reply(monkeypatch, json.dumps({"interval_days": suggestion, "reason": "Activity"}))
    assert planner.plan(Config(), now=NOW, **SIGNALS)[0] == days * DAY


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "null",
        "{}",
        '{"interval_days": true, "reason": "a"}',
        '{"interval_days": NaN, "reason": "a"}',
        '{"interval_days": 2, "reason": []}',
    ],
)
def test_invalid_model_response_uses_fallback(monkeypatch, reply):
    mock_reply(monkeypatch, reply)
    interval, reason = planner.plan(Config(), now=NOW, **SIGNALS)
    assert DAY <= interval <= 30 * DAY
    assert "fallback" in reason.lower()


def test_offline_fallback_adapts_to_activity(monkeypatch):
    def offline(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(planner.urllib.request, "urlopen", offline)
    busy = planner.plan(Config(), now=NOW, **SIGNALS)
    idle = planner.plan(
        Config(),
        now=NOW,
        pushed_at="2025-01-01T00:00:00Z",
        updates=0,
        duration=90,
        previous_interval=10 * DAY,
    )
    assert DAY <= busy[0] < idle[0] <= 30 * DAY
    assert planner.plan(Config(), now=NOW, **SIGNALS) == busy


def test_window_seconds_and_custom_cadence_bounds(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('[service]\nwindow="02:00-04:30"\nmin_interval_hours=3\nmax_interval_hours=6')
    cfg = load(path)
    assert planner.window_seconds(cfg) == 9000
    assert math.isinf(planner.window_seconds(Config()))
    mock_reply(monkeypatch, '{"interval_days": 4, "reason": "Quiet"}')
    assert planner.plan(cfg, now=NOW, **SIGNALS)[0] == 6 * 3600


def test_bad_cadence_bounds(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[service]\nmin_interval_hours=9\nmax_interval_hours=3")
    with pytest.raises(ConfigError, match="interval"):
        load(path)
