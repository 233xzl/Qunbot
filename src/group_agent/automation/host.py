"""Automation host with preview-only delivery for A1."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import time
from typing import Callable

from .models import AutomationConfigError, DeliveryContent, ExecutionRecord, TaskSpec, TriggerSpec
from .registry import PluginProtocol, PluginRegistry
from .scheduler import initial_next_run, next_after, trigger_key
from .store import AutomationStore


@dataclass(frozen=True)
class PluginContext:
    store: AutomationStore
    clock: Callable[[], float]


class DeliveryContext:
    def __init__(self, host: "AutomationHost", task: TaskSpec, execution: ExecutionRecord):
        self._host = host
        self.task = task
        self.execution = execution
        self.targets = task.groups

    async def submit(
        self,
        *,
        target: str,
        content: DeliveryContent,
        dedup_key: str,
        reason: str | None = None,
    ):
        if target not in self.targets:
            raise AutomationConfigError("plugin submitted a target outside the task authorization")
        if not isinstance(dedup_key, str) or not dedup_key.strip():
            raise AutomationConfigError("delivery dedup_key must be nonempty")
        return self._host.store.submit_preview(
            self.execution,
            group_id=target,
            dedup_key=dedup_key,
            kind=content.kind,
            text=content.text,
            reason=reason,
        )


class TaskContext:
    def __init__(self, host: "AutomationHost", task: TaskSpec, execution: ExecutionRecord):
        self.task = task
        self.execution = execution
        self.options = task.options
        self.targets = task.groups
        self.delivery = DeliveryContext(host, task, execution)


class AutomationHost:
    def __init__(
        self,
        store: AutomationStore,
        registry: PluginRegistry | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ):
        self.store = store
        self.registry = registry or PluginRegistry()
        self.clock = clock
        self._started: set[str] = set()
        self._lock = asyncio.Lock()

    def register_plugin(self, plugin: PluginProtocol) -> None:
        self.registry.register(plugin)
        self.store.register_plugin(plugin.manifest)

    def add_task(self, task: TaskSpec) -> None:
        self.registry.get(task.plugin_id)
        existing = next((row for row in self.store.task_rows() if row["task_id"] == task.task_id), None)
        trigger_json = task.trigger.as_json()
        if not task.enabled:
            next_run = None
        elif (
            existing is None
            or not bool(existing["enabled"])
            or existing["next_run_at"] is None
            or existing["trigger_json"] != trigger_json
        ):
            next_run = initial_next_run(task.trigger, self.clock())
        else:
            next_run = existing["next_run_at"]
        self.store.upsert_task(task, next_run_at=next_run)

    async def start(self) -> None:
        async with self._lock:
            pending: list[str] = []
            try:
                for manifest in self.registry.manifests():
                    plugin_id = manifest.plugin_id
                    if plugin_id in self._started:
                        continue
                    pending.append(plugin_id)
                    await self.registry.get(plugin_id).start(PluginContext(self.store, self.clock))
                    self._started.add(plugin_id)
                    pending.pop()
            except Exception:
                for plugin_id in reversed((*pending, *self._started)):
                    try:
                        await self.registry.get(plugin_id).stop()
                    except Exception:
                        pass
                self._started.clear()
                raise

    async def stop(self) -> None:
        async with self._lock:
            first_error: Exception | None = None
            for plugin_id in tuple(self._started):
                try:
                    await self.registry.get(plugin_id).stop()
                except Exception as exc:  # noqa: BLE001 - stop all plugins before surfacing failure
                    first_error = first_error or exc
            self._started.clear()
            if first_error is not None:
                raise first_error

    async def run_due(self, *, now: float | None = None) -> int:
        current = self.clock() if now is None else now
        ran = 0
        for row in self.store.task_rows():
            if not row["enabled"]:
                if row["next_run_at"] is not None:
                    self.store.set_task_next_run(row["task_id"], None)
                continue
            if row["next_run_at"] is None or row["next_run_at"] > current:
                continue
            task = _task_from_row(row)
            if task.plugin_id not in self._started:
                raise RuntimeError("automation host must be started before run_due")
            plugin = self.registry.get(task.plugin_id)
            scheduled_at = float(row["next_run_at"])
            key = trigger_key(task, scheduled_at)
            execution = self.store.claim_execution(task.task_id, key, scheduled_at)
            self.store.set_task_next_run(task.task_id, next_after(task.trigger, scheduled_at, current))
            if execution is None:
                continue
            ran += 1
            try:
                await plugin.execute(TaskContext(self, task, execution))
            except Exception as exc:  # noqa: BLE001 - task failure must not stop host
                self.store.finish_execution(execution.execution_id, "failed", type(exc).__name__)
            else:
                self.store.finish_execution(execution.execution_id, "succeeded")
        return ran


def _task_from_row(row) -> TaskSpec:
    trigger = TriggerSpec(**json.loads(row["trigger_json"]))
    return TaskSpec(
        task_id=row["task_id"],
        plugin_id=row["plugin_id"],
        groups=tuple(json.loads(row["groups_json"])),
        trigger=trigger,
        options=json.loads(row["options_json"]),
        enabled=bool(row["enabled"]),
        mode=row["mode"],
    )
