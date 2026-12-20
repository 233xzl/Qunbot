from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from group_agent.automation import (
    AutomationConfigError,
    AutomationHost,
    DeliveryContent,
    AutomationStore,
    PluginManifest,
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
    assert [(r["task_id"], r["group_id"], r["text"]) for r in store.preview_rows()] == [
        ("a", "g1", "A")
    ]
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


def test_task_rejects_invalid_mode_and_empty_targets():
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
            mode="unknown",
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
async def test_start_failure_cleans_up_only_the_failed_plugin(tmp_path: Path):
    class TrackingPlugin(ScheduledMessagePlugin):
        manifest = PluginManifest("tracking_plugin")

        def __init__(self):
            self.started_count = 0
            self.stopped_count = 0

        async def start(self, ctx):
            self.started_count += 1

        async def stop(self):
            self.stopped_count += 1

    class BrokenPlugin(ScheduledMessagePlugin):
        manifest = PluginManifest("broken_plugin")

        async def start(self, ctx):
            raise RuntimeError("boom")

        async def stop(self):
            self.stopped = True

    store = AutomationStore(tmp_path / "automation.sqlite3")
    host = AutomationHost(store)
    tracking = TrackingPlugin()
    host.register_plugin(tracking)
    broken = BrokenPlugin()
    host.register_plugin(broken)
    await host.start()
    await host.start()
    assert host.plugin_errors == {"broken_plugin": "RuntimeError"}
    assert broken.stopped
    assert tracking.started_count == 1
    assert tracking.stopped_count == 0
    await host.stop()
    assert tracking.stopped_count == 1
    store.close()


async def test_beijing_midnight_and_missed_days_without_tzdata(tmp_path, monkeypatch):
    def unavailable(name):
        pytest.fail("the Beijing clock must not require zoneinfo")

    monkeypatch.setattr("group_agent.automation.models.ZoneInfo", unavailable)
    midnight = datetime(2026, 12, 18, 16, tzinfo=UTC).timestamp()
    clock = Clock(midnight - 1)
    store = AutomationStore(tmp_path / "automation.sqlite3", clock=clock)
    host = AutomationHost(store, clock=clock)
    host.register_plugin(ScheduledMessagePlugin())
    host.add_task(replace(task(), trigger=TriggerSpec(kind="daily", at="00:00")))
    await host.start()
    assert store.task_rows()[0]["next_run_at"] == midnight
    assert await host.run_due() == 0
    clock.advance(1)
    assert await host.run_due() == 1
    assert store.executions()[0]["trigger_key"] == "2026-12-19@00:00"
    clock.advance(4 * 86400 + 3600)
    assert await host.run_due() == 0
    assert await host.run_due() == 0
    assert store.task_rows()[0]["next_run_at"] == midnight + 5 * 86400
    assert [row["status"] for row in store.executions()] == ["succeeded", "skipped"]
    assert len(store.preview_rows()) == 2
    await host.stop()
    store.close()


async def test_restart_interrupt_and_skip_without_losing_interval_phase(tmp_path):
    clock = Clock()
    db = tmp_path / "automation.sqlite3"
    store = AutomationStore(db, clock=clock)
    host = AutomationHost(store, clock=clock)
    host.register_plugin(ScheduledMessagePlugin())
    host.add_task(task())
    clock.advance(10)
    claimed = store.claim_execution("notice", "10.000000", 10, 70)
    assert claimed is not None
    assert store.claim_execution("notice", "10.000000", 10, 999) is None
    assert store.task_rows()[0]["next_run_at"] == 70
    store.close()
    clock.advance(61)
    store = AutomationStore(db, clock=clock)
    host = AutomationHost(store, clock=clock)
    host.register_plugin(ScheduledMessagePlugin())
    await host.start()
    assert store.executions()[0]["error"] == "Interrupted"
    assert await host.run_due() == 0
    assert store.task_rows()[0]["next_run_at"] == 130
    assert store.preview_rows() == []
    clock.advance(59)
    assert await host.run_due() == 1
    await host.stop()
    store.close()


async def test_non_overlapping_tasks_and_cancellation(tmp_path):
    entered = asyncio.Event()
    fast = asyncio.Event()

    class SlowPlugin(ScheduledMessagePlugin):
        async def execute(self, ctx):
            if ctx.task.task_id == "slow":
                entered.set()
                await asyncio.Event().wait()
            else:
                fast.set()

    clock = Clock()
    store = AutomationStore(tmp_path / "automation.sqlite3", clock=clock)
    host = AutomationHost(store, clock=clock)
    host.register_plugin(SlowPlugin())
    host.add_task(task(task_id="slow"))
    host.add_task(task(task_id="fast"))
    await host.start()
    clock.advance(10)
    running = asyncio.create_task(host.run_due())
    await asyncio.wait_for(entered.wait(), timeout=2)
    await asyncio.wait_for(fast.wait(), timeout=2)
    clock.advance(60)
    assert await host.run_due() == 1
    assert len(store.executions("slow")) == 1
    assert len(store.executions("fast")) == 2
    await host.stop()
    await running
    assert store.executions("slow")[0]["error"] == "Cancelled"
    assert store.preview_rows() == []
    store.close()


async def test_resume_skips_recently_missed_trigger_and_keeps_schedule(tmp_path):
    clock = Clock()
    store = AutomationStore(tmp_path / "automation.sqlite3", clock=clock)
    paused = False
    host = AutomationHost(store, clock=clock, allowed=lambda: not paused)
    host.register_plugin(ScheduledMessagePlugin())
    host.add_task(task())
    await host.start()
    paused = True
    clock.advance(11)
    assert await host.run_due() == 0
    assert not store.executions()
    paused = False
    assert await host.run_due(not_before=clock()) == 0
    assert not store.preview_rows()
    assert store.task_row("notice")["next_run_at"] == 70
    clock.advance(59)
    assert await host.run_due() == 1
    await host.stop()
    store.close()


async def test_scoped_delivery_no_database_access_or_reuse(tmp_path):
    class ProbePlugin(ScheduledMessagePlugin):
        async def start(self, ctx):
            self.shared = ctx

        async def execute(self, ctx):
            self.ctx = ctx
            await super().execute(ctx)
            await super().execute(ctx)

    clock = Clock()
    store = AutomationStore(tmp_path / "automation.sqlite3", clock=clock)
    host = AutomationHost(store, clock=clock)
    plugin = ProbePlugin()
    host.register_plugin(plugin)
    host.add_task(task())
    await host.start()
    clock.advance(10)
    assert await host.run_due() == 1
    assert len(store.preview_rows()) == 2
    for ctx in (plugin.shared, plugin.ctx, plugin.ctx.delivery):
        for key in ("store", "gateway", "settings", "_host"):
            assert not hasattr(ctx, key)
    with pytest.raises(AutomationConfigError):
        await plugin.ctx.delivery.submit(
            target="g1", content=DeliveryContent("text", "late"), dedup_key="late"
        )
    await host.stop()
    store.close()
