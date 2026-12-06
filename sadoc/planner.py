"""Choose repository revisit intervals and evaluate the service's daily work window."""

from __future__ import annotations

import json
import math
import urllib.request
from datetime import date, datetime, time, timedelta
from http.client import HTTPException
from zoneinfo import ZoneInfo

from .config import Config

DAY = 86400


def _boundary(day: date, clock: time, zone: ZoneInfo, *, closing: bool) -> float:
    """Use the whole repeated hour and advance missing wall times to the end of the gap."""
    local = datetime.combine(day, clock)
    while True:
        stamp = local.replace(tzinfo=zone, fold=int(closing)).timestamp()
        if datetime.fromtimestamp(stamp, zone).replace(tzinfo=None) == local:
            return stamp
        local += timedelta(minutes=1)


def custom_cycle(cfg: Config, now: float, *, nightly: bool = False) -> str:
    """Key custom work by the opening date of its scheduler's local work window."""
    zone = cfg.service.timezone
    today = datetime.fromtimestamp(now, zone).date()
    start, end = cfg.service.start, cfg.service.end
    if nightly:
        if cfg.window_start == cfg.window_end:
            return today.isoformat()
        start, end = time.fromisoformat(cfg.window_start), time.fromisoformat(cfg.window_end)
    if start and end and end < start and now < _boundary(today, end, zone, closing=True):
        today -= timedelta(days=1)
    return today.isoformat()


def remaining_window(cfg: Config, now: float) -> float:
    """Seconds until closing, zero while closed and infinity for continuous service."""
    service = cfg.service
    if service.start is None or service.end is None:
        return math.inf
    today = datetime.fromtimestamp(now, service.timezone).date()
    overnight = service.end < service.start
    for start_day in (today - timedelta(days=1), today) if overnight else (today,):
        end_day = start_day + timedelta(days=int(overnight))
        start = _boundary(start_day, service.start, service.timezone, closing=False)
        end = _boundary(end_day, service.end, service.timezone, closing=True)
        if start <= now < end:
            return end - now
    return 0


def window_seconds(cfg: Config) -> float:
    """Nominal length of one service window, independent of clock changes."""
    start, end = cfg.service.start, cfg.service.end
    if start is None or end is None:
        return math.inf
    minutes = (end.hour - start.hour) * 60 + end.minute - start.minute
    return (minutes % (24 * 60)) * 60


def _days_since_push(pushed_at: str, now: float) -> float | None:
    try:
        pushed = datetime.fromisoformat(pushed_at)
        if pushed.tzinfo is None:
            return None
        return round(max(0.0, now - pushed.timestamp()) / DAY, 2)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def plan(
    cfg: Config,
    *,
    pushed_at: str,
    updates: int,
    duration: float,
    previous_interval: float | None,
    now: float,
    previous_updates: int | None = None,
    last_update_seconds: float | None = None,
    last_update_status: str | None = None,
) -> tuple[float, str]:
    """Ask the model for the next interval using aggregate scheduling signals only."""
    minimum = cfg.service.min_interval_hours / 24
    maximum = cfg.service.max_interval_hours / 24
    days_since_push = _days_since_push(pushed_at, now)
    previous_days = previous_interval / DAY if previous_interval is not None else None
    signals = {
        "days_since_push": days_since_push,
        "updates": updates,
        "duration_seconds": duration,
        "previous_interval_days": previous_days,
        "previous_updates": previous_updates,
        "last_update_seconds": last_update_seconds,
        "last_update_status": last_update_status,
    }
    model = cfg.model_for("planner")
    base = model.base_url.rstrip("/")
    if not base.endswith("/v1"):
        base += "/v1"
    instructions = (
        "Schedule the next dependency scan for one repository. Recent pushes and frequent "
        "updates justify shorter intervals. Give quiet repositories and costly scans with "
        "few updates more time. Use earlier observations to adjust the cadence gradually. "
        f"Choose between {minimum:g} and {maximum:g} days. Return only a JSON object with "
        'numeric "interval_days" and a short "reason" string.'
    )
    payload = {
        "model": model.model,
        "messages": [
            {"role": "system", "content": instructions},
            {"role": "user", "content": json.dumps(signals)},
        ],
        "max_tokens": min(1024, model.max_tokens),
    }
    if model.reasoning_effort is not None:
        payload["chat_template_kwargs"] = {"reasoning_effort": model.reasoning_effort}
    try:
        request = urllib.request.Request(
            f"{base}/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError("oversized response")
        content = json.loads(raw)["choices"][0]["message"]["content"]
        recommendation = json.loads(content)
        days = recommendation["interval_days"]
        reason = recommendation["reason"]
        if type(days) not in (int, float) or not math.isfinite(days):
            raise ValueError("invalid interval")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("missing reason")
        reason = " ".join("".join(c if c.isprintable() else " " for c in reason).split())[:240]
    except (
        OSError,
        HTTPException,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        OverflowError,
        RecursionError,
    ):
        if updates:
            days = (previous_days or 2) / 2
            reason = "Fallback: updates found, shorten the interval."
        elif days_since_push is not None and days_since_push <= 7:
            days = 2
            reason = "Fallback: recent push, check again soon."
        else:
            days = max(7, (previous_days or 7) * 1.5)
            reason = "Fallback: no updates or recent push, space out scans."
    return min(max(days, minimum), maximum) * DAY, reason
