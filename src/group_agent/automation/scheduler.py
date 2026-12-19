"""Scheduling helpers for fixed interval and daily triggers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import AutomationConfigError, TaskSpec, TriggerSpec


UTC = timezone.utc


def _zone(name: str):
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        raise AutomationConfigError(f"unknown timezone: {name}") from None


def initial_next_run(trigger: TriggerSpec, now: float) -> float:
    if trigger.kind == "interval":
        return trigger.start_at if trigger.start_at is not None else now + trigger.every_seconds
    local_now = datetime.fromtimestamp(now, UTC).astimezone(_zone(trigger.timezone))
    hour, minute = (int(part) for part in trigger.at.split(":"))
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate.timestamp() <= now:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC).timestamp()


def next_after(trigger: TriggerSpec, scheduled_at: float, now: float) -> float:
    if trigger.kind == "interval":
        assert trigger.every_seconds is not None
        candidate = scheduled_at + trigger.every_seconds
        if candidate <= now:
            # Missed intervals are skipped rather than replayed in a burst.
            return now + trigger.every_seconds
        return candidate
    candidate = datetime.fromtimestamp(scheduled_at, UTC).astimezone(_zone(trigger.timezone))
    candidate += timedelta(days=1)
    return candidate.astimezone(UTC).timestamp()


def trigger_key(task: TaskSpec, scheduled_at: float) -> str:
    if task.trigger.kind == "daily":
        local = datetime.fromtimestamp(scheduled_at, UTC).astimezone(_zone(task.trigger.timezone))
        return f"{local.date().isoformat()}@{task.trigger.at}"
    return f"{scheduled_at:.6f}"
