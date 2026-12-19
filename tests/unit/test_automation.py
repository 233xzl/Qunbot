from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from group_agent.automation import (
    AutomationConfigError,
    AutomationHost,
    DeliveryContent,
    AutomationStore,
    TaskSpec,
    TriggerSpec,
)
from group_agent.automation.plugins import ScheduledMessagePlugin


class Clock:
    def __init__(self, value=0.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def task(*, task_id="notice", groups=("g1", "g2"), start=10.0, text="hello"):
    return TaskSpec(
        task_id=task_id,
        plugin_id="scheduled_message",
        groups=groups,
        trigger=TriggerSpec(kind="interval", every_seconds=60, start_at=start),
        options={"text": text},
    )


@pytest.mark.asyncio
async def test_preview_task_is_idempotent_across_restart(tmp_path: Path):
    clock = Clock()
    path = tmp_path / "automation.sqlite3"

    store = AutomationStore(path, clock=clock)
    host = AutomationHost(store, clock=clock)
    host.register_plugin(ScheduledMessagePlugin())
    host.add_task(task())
    await host.start()
    clock.advance(10)
    assert await host.run_due() == 1
    assert len(store.preview_rows()) == 2
    assert all(row["state"] == "preview" for row in store.preview_rows())
    await host.stop()
    store.close()

    store = AutomationStore(path, clock=clock)
    host = AutomationHost(store, clock=clock)
    host.register_plugin(ScheduledMessagePlugin())
    host.add_task(task())
    await host.start()
    assert await host.run_due() == 0
    assert len(store.executions("notice")) == 1
    assert len(store.deliveries("notice")) == 2
    await host.stop()
    store.close()


@pytest.mark.asyncio
async def test_two_tasks_have_independent_schedule_and_targets(tmp_path: Path):
    clock = Clock()
    store = AutomationStore(tmp_path / "automation.sqlite3", clock=clock)
    host = AutomationHost(store, clock=clock)
    host.register_plugin(ScheduledMessagePlugin())
    host.add_task(task(task_id="a", groups=("g1",), start=5, text="A"))
    host.add_task(task(task_id="b", groups=("g2",), start=10, text="B"))
    await host.start()
    clock.advance(5)
    assert await host.run_due() == 1
    assert [(r["task_id"], r["group_id"], r["text"]) for r in store.preview_rows()] == [("a", "g1", "A")]
    clock.advance(5)
    assert await host.run_due() == 1
    assert [(r["task_id"], r["group_id"], r["text"]) for r in store.preview_rows()] == [
        ("a", "g1", "A"),
        ("b", "g2", "B"),
    ]
    await host.stop()
    store.close()


@pytest.mark.asyncio
async def test_plugin_cannot_submit_unauthorized_target(tmp_path: Path):
    class BadPlugin(ScheduledMessagePlugin):
        async def execute(self, ctx):
            await ctx.delivery.submit(
                target="not-authorized",
                content=DeliveryContent("text", "x"),
                dedup_key="bad",
            )

    clock = Clock()
    store = AutomationStore(tmp_path / "automation.sqlite3", clock=clock)
    host = AutomationHost(store, clock=clock)
    host.register_plugin(BadPlugin())
    host.add_task(task())
    await host.start()
    clock.advance(10)
    assert await host.run_due() == 1
    assert store.executions("notice")[0]["status"] == "failed"
    assert store.deliveries() == []
    await host.stop()
    store.close()


def test_task_rejects_live_mode_and_empty_targets():
    with pytest.raises(AutomationConfigError):
        TaskSpec(
            task_id="x",
            plugin_id="scheduled_message",
            groups=(),
            trigger=TriggerSpec(kind="interval", every_seconds=60),
        )
    with pytest.raises(AutomationConfigError):
        TaskSpec(
            task_id="x",
            plugin_id="scheduled_message",
            groups=("g",),
            trigger=TriggerSpec(kind="interval", every_seconds=60),
            mode="live",
        )







def test_identifiers_and_targets_are_strict():
    with pytest.raises(AutomationConfigError):
        TaskSpec(
            task_id="Bad Task",
            plugin_id="scheduled_message",
            groups=("g",),
            trigger=TriggerSpec(kind="interval", every_seconds=60),
        )
    with pytest.raises(AutomationConfigError):
        TaskSpec(
            task_id="x",
            plugin_id="scheduled.message",
            groups=("g",),
            trigger=TriggerSpec(kind="interval", every_seconds=60),
        )
    with pytest.raises(AutomationConfigError):
        TaskSpec(
            task_id="x",
            plugin_id="scheduled_message",
            groups=("g", "g"),
            trigger=TriggerSpec(kind="interval", every_seconds=60),
        )


def test_daily_trigger_rejects_unknown_timezone():
    with pytest.raises(AutomationConfigError):
        TriggerSpec(kind="daily", at="20:00", timezone="Not/AZone")


@pytest.mark.asyncio
async def test_disabled_task_does_not_accumulate_missed_runs(tmp_path: Path):
    clock = Clock()
    store = AutomationStore(tmp_path / "automation.sqlite3", clock=clock)
    host = AutomationHost(store, clock=clock)
    host.register_plugin(ScheduledMessagePlugin())
    host.add_task(replace(task(), enabled=False))
    await host.start()
    clock.advance(1000)
    assert await host.run_due() == 0
    assert store.executions() == []

    host.add_task(task(start=1010))
    clock.advance(10)
    assert await host.run_due() == 1
    assert len(store.executions("notice")) == 1
    await host.stop()
    store.close()


@pytest.mark.asyncio
async def test_start_failure_rolls_back_started_plugins(tmp_path: Path):
    class TrackingPlugin(ScheduledMessagePlugin):
        manifest = ScheduledMessagePlugin.manifest.__class__("tracking_plugin")

        def __init__(self):
            self.started_count = 0
            self.stopped_count = 0

        async def start(self, ctx):
            self.started_count += 1

        async def stop(self):
            self.stopped_count += 1

    class BrokenPlugin(ScheduledMessagePlugin):
        manifest = ScheduledMessagePlugin.manifest.__class__("broken_plugin")

        async def start(self, ctx):
            raise RuntimeError("boom")

        async def stop(self):
            self.stopped = True

    store = AutomationStore(tmp_path / "automation.sqlite3")
    host = AutomationHost(store)
    tracking = TrackingPlugin()
    host.register_plugin(tracking)
    host.register_plugin(BrokenPlugin())
    with pytest.raises(RuntimeError, match="boom"):
        await host.start()
    assert tracking.started_count == 1
    assert tracking.stopped_count == 1
    await host.stop()
    store.close()
