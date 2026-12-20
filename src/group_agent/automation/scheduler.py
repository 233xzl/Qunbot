"""Scheduling helpers for fixed interval and daily triggers."""

from __future__ import annotations

from datetime import datetime, timedelta
from math import ceil

from .models import TaskSpec, TriggerSpec, task_timezone


def _daily(trigger: TriggerSpec, now: float, *, inclusive: bool) -> float:
    local_now = datetime.fromtimestamp(now, task_timezone(trigger.timezone))
    assert trigger.at is not None
    hour, minute = map(int, trigger.at.split(":"))
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
    if candidate.timestamp() < now or (not inclusive and candidate.timestamp() == now):
        candidate += timedelta(days=1)
    return candidate.timestamp()


def initial_next_run(trigger: TriggerSpec, now: float) -> float:
    if trigger.kind == "interval":
        step = trigger.every_seconds
        assert step is not None
        if trigger.start_at is None:
            return now + step
        return trigger.start_at + max(0, ceil((now - trigger.start_at) / step)) * step
    return _daily(trigger, now, inclusive=True)


def next_after(trigger: TriggerSpec, scheduled_at: float, now: float) -> float:
    if trigger.kind == "interval":
        assert trigger.every_seconds is not None
        step = trigger.every_seconds
        return scheduled_at + (1 + int((now - scheduled_at) // step)) * step
    return _daily(trigger, now, inclusive=False)


def trigger_key(task: TaskSpec, scheduled_at: float) -> str:
    if task.trigger.kind == "daily":
        local = datetime.fromtimestamp(scheduled_at, task_timezone(task.trigger.timezone))
        return f"{local.date().isoformat()}@{task.trigger.at}"
    return f"{scheduled_at:.6f}"
