"""Automation host with isolated previews and opt-in proactive delivery."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
import json
import time
from typing import Awaitable, Callable, Protocol

from ..group_snapshot import ScopedSnapshot, Snapshot, SnapshotScope, select_snapshot

from .config import AutomationSettings
from .models import (
    AutomationConfigError,
    DeliveryContent,
    DeliveryRecord,
    ExecutionRecord,
    TaskSpec,
    TriggerSpec,
)
from .registry import PluginProtocol, PluginRegistry
from .scheduler import initial_next_run, next_after, trigger_key
from .store import AutomationStore


@dataclass(frozen=True)
class PluginContext:
    clock: Callable[[], float]


@dataclass(frozen=True)
class DeliveryContext:
    _submit: Callable[..., Awaitable[DeliveryRecord | None]]

    async def submit(
        self,
        *,
        target: str,
        content: DeliveryContent,
        dedup_key: str,
        reason: str | None = None,
        expires_at: float | None = None,
    ) -> DeliveryRecord | None:
        return await self._submit(target, content, dedup_key, reason, expires_at)


class GroupSource(Protocol):
    bot_id: str

    async def read(self, scope: SnapshotScope, at: float) -> ScopedSnapshot | None: ...


@dataclass(frozen=True)
class GroupContext:
    _read: Callable[[str], Awaitable[Snapshot | None]]

    async def get_context(self, group_id: str) -> Snapshot | None:
        """Read the current target's shareable fields. Missing data returns None."""
        return await self._read(group_id)


@dataclass(frozen=True)
class TaskContext:
    task: TaskSpec
    execution: ExecutionRecord
    delivery: DeliveryContext
    groups: GroupContext
    models: object | None = None
    render: object | None = None
    available_since: float = 0
    preview_of_live: bool = False
    target_since: dict[str, float] = field(default_factory=dict)

    @property
    def options(self):
        return self.task.options

    @property
    def targets(self):
        return self.task.groups


class AutomationHost:
    def __init__(
        self,
        store: AutomationStore,
        registry: PluginRegistry | None = None,
        *,
        clock: Callable[[], float] = time.time,
        allowed: Callable[[], bool] = lambda: True,
        group_source: GroupSource | None = None,
        dispatch=None,
        resources=None,
    ):
        self.dispatch = dispatch
        self.resources = resources
        self.settings = None
        self.restricted = set()
        self.store = store
        self.registry = registry or PluginRegistry()
        self.clock = clock
        self.allowed = allowed
        self.group_source = group_source
        self.access_stamp = None
        # Grants come only from the active configuration, never from persisted job history.
        self._grants: dict[str, tuple[str, tuple[str, ...]]] = {}
        self.plugin_errors: dict[str, str] = {}
        self._started: list[str] = []
        self._running = False
        self._started_at = 0.0
        self._active: dict[str, asyncio.Task] = {}
        self._lock = asyncio.Lock()
        for manifest in self.registry.manifests():
            self.store.register_plugin(manifest)

    def register_plugin(self, plugin: PluginProtocol) -> None:
        self.registry.register(plugin)
        self.store.register_plugin(plugin.manifest)

    def add_task(self, task: TaskSpec) -> None:
        self.registry.get(task.plugin_id)
        if job := self._active.get(task.task_id):
            job.cancel()
        existing = self.store.task_row(task.task_id)
        if not task.enabled:
            next_run = None
        elif (
            existing is None
            or not existing["enabled"]
            or existing["next_run_at"] is None
            or existing["trigger_json"] != task.trigger.as_json()
            or existing["plugin_id"] != task.plugin_id
        ):
            next_run = initial_next_run(task.trigger, self.clock())
        else:
            next_run = existing["next_run_at"]
        self.store.upsert_task(task, next_run_at=next_run)
        self._grants[task.task_id] = (task.plugin_id, task.context_groups)

    def context_groups(self, task_id: str) -> tuple[str, ...]:
        grant = self._grants.get(task_id)
        if not grant or "groups.read" not in self.registry.get(grant[0]).manifest.capabilities:
            return ()
        return grant[1]

    def restrict_context(
        self, settings: AutomationSettings, permitted: Callable[[str], bool]
    ) -> None:
        """Apply revocations while a published configuration awaits maintenance."""
        if self.settings:
            for key, old in self.settings.tasks.items():
                if (
                    not settings.enabled
                    or settings.tasks.get(key) != old
                    or settings.plugins.get(old.plugin_id)
                    != self.settings.plugins.get(old.plugin_id)
                ):
                    self.restricted.add(key)
            if self.dispatch:
                if not settings.enabled or not settings.live_send:
                    self.dispatch.enabled = False
                for key in self.settings.tasks:
                    if not self.dispatch.enabled or key in self.restricted:
                        self.dispatch.revoked.add(key)
                        self.dispatch.cancel_waiting(key)
        for key, (plugin_id, groups) in self._grants.items():
            task = settings.tasks.get(key)
            plugin = settings.plugins.get(plugin_id)
            keep = ()
            if (
                settings.enabled
                and plugin
                and plugin.enabled
                and task
                and task.enabled
                and task.plugin_id == plugin_id
            ):
                keep = tuple(g for g in groups if g in task.context_groups and permitted(g))
            self._grants[key] = (plugin_id, keep)

    def _configure(self, settings: AutomationSettings) -> set[str]:
        """Reconcile a published snapshot, retaining history for removed tasks."""
        self._grants.clear()
        available = {manifest.plugin_id for manifest in self.registry.manifests()}
        enabled = {
            name for name, spec in settings.plugins.items() if settings.enabled and spec.enabled
        }
        for name in enabled - available:
            self.plugin_errors[name] = "MissingPlugin"
        selected = enabled & available
        current = {
            key
            for key, task in settings.tasks.items()
            if task.enabled and task.plugin_id in selected
        }
        for row in self.store.task_rows():
            if row["enabled"] and row["task_id"] not in current:
                self.store.disable_task(row["task_id"])
        for key in sorted(current):
            self.add_task(settings.tasks[key])
        return selected

    async def start(self, settings: AutomationSettings | None = None) -> None:
        async with self._lock:
            if self._running:
                return
            self.settings = settings
            self._started_at = self.clock()
            self.store.recover_interrupted()
            self.plugin_errors.clear()
            selected = self._configure(settings) if settings is not None else None
            try:
                for manifest in self.registry.manifests():
                    name = manifest.plugin_id
                    if selected is not None and name not in selected:
                        continue
                    plugin = self.registry.get(name)
                    self._started.append(name)
                    try:
                        async with asyncio.timeout(30):
                            await plugin.start(PluginContext(self.clock))
                    except Exception as exc:
                        self.plugin_errors[name] = type(exc).__name__
                        self._started.pop()
                        await self._stop_plugin(name)
                self._running = True
            except BaseException:
                await self._stop_plugins()
                raise

    async def _stop_plugin(self, name: str) -> None:
        try:
            async with asyncio.timeout(10):
                await self.registry.get(name).stop()
        except Exception as exc:
            self.plugin_errors.setdefault(name, type(exc).__name__)

    async def _stop_plugins(self) -> None:
        while self._started:
            await self._stop_plugin(self._started.pop())

    async def stop(self) -> None:
        async with self._lock:
            self._running = False
            jobs = list(self._active.values())
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            self._active.clear()
            await self._stop_plugins()

    async def preview(self, task_id: str) -> str:
        """Use the same execution and target checks without advancing the schedule."""
        async with self._lock:
            row = self.store.task_row(task_id)
            if (
                not self._running
                or not self.allowed()
                or row is None
                or not row["enabled"]
                or row["plugin_id"] not in self._started
            ):
                raise AutomationConfigError("任务未启用、已暂停或插件不可用")
            if task_id in self._active and not self._active[task_id].done():
                raise AutomationConfigError("任务正在执行")
            job = asyncio.create_task(self._preview(_task_from_row(row)))
            self._active[task_id] = job
        try:
            return await job
        finally:
            if self._active.get(task_id) is job:
                del self._active[task_id]

    async def _preview(self, task: TaskSpec) -> str:
        was_live = task.mode == "live"
        task = replace(task, mode="preview")
        execution = self.store.begin_manual(task.task_id)
        await self._execute(task, execution, preview_of_live=was_live)
        return execution.execution_id

    def skip_before(self, since):
        self._started_at = max(self._started_at, since)

    async def run_due(self, *, now: float | None = None, not_before: float = 0) -> int:
        async with self._lock:
            if not self._running:
                raise RuntimeError("automation host must be started before run_due")
            if not self.allowed():
                return 0
            self._started_at = max(self._started_at, not_before)
            current = self.clock() if now is None else now
            jobs = {}
            for row in self.store.due_rows(current):
                key = row["task_id"]
                if (key in self._active and not self._active[key].done()) or row[
                    "plugin_id"
                ] not in self._started:
                    continue
                jobs[key] = asyncio.create_task(self._run(row, current))
            self._active.update(jobs)
        try:
            results = await asyncio.gather(*jobs.values(), return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    raise result
            return results.count(True)
        finally:
            for key, job in jobs.items():
                if self._active.get(key) is job:
                    del self._active[key]

    async def _run(self, row, current: float) -> bool:
        task = _task_from_row(row)
        due = row["next_run_at"]
        execution = self.store.claim_execution(
            task.task_id, trigger_key(task, due), due, next_after(task.trigger, due, current)
        )
        if execution is None:
            return False
        # Allow normal polling jitter, never replay a backlog.
        if due < self._started_at or current - due >= min(60, task.trigger.every_seconds or 60):
            self.store.finish_execution(execution.execution_id, "skipped", "Expired")
            return False

        await self._execute(task, execution)
        return True

    async def _execute(
        self, task: TaskSpec, execution: ExecutionRecord, *, preview_of_live=False
    ) -> None:
        if not self.allowed():
            self.store.finish_execution(execution.execution_id, "skipped", "Paused")
            return
        live = task.mode == "live"

        def active():
            return (
                self._running
                and self.allowed()
                and (
                    not live
                    or (
                        execution.scheduled_at >= self._started_at
                        and self.settings
                        and self.settings.live_send
                        and self.dispatch
                        and self.dispatch.enabled
                        and task.task_id not in self.dispatch.revoked
                    )
                )
            )

        if not active():
            self.store.finish_execution(execution.execution_id, "skipped", "LiveDisabled")
            return
        owner = asyncio.current_task()
        original = task
        stamps = {}
        if self.access_stamp:
            stamps = {gid: self.access_stamp(original, gid) for gid in original.groups}
            targets = tuple(gid for gid in original.groups if stamps[gid] is not None)
            if not targets:
                self.store.finish_execution(execution.execution_id, "skipped", "MissingGrant")
                return
            task = replace(
                task,
                groups=targets,
                context_groups=tuple(g for g in task.context_groups if g in targets),
            )

        def unchanged(target):
            return not self.access_stamp or (
                stamps.get(target) is not None
                and self.access_stamp(original, target) == stamps[target]
            )

        def check_execution(target):
            if not active() or asyncio.current_task() is not owner or owner.cancelling():
                raise AutomationConfigError("operation outside the current execution")
            if target not in task.groups or not unchanged(target):
                raise AutomationConfigError("target outside the task authorization")

        plugin = self.registry.get(task.plugin_id)
        grant = self._grants.get(task.task_id)
        if grant and grant[0] == task.plugin_id:
            task = replace(
                task,
                context_groups=tuple(
                    g for g in self.context_groups(task.task_id) if g in task.groups
                ),
            )
        used: dict[str, tuple[float, Snapshot]] = {}

        def authorize(group_id):
            check_execution(group_id)
            row = self.store.task_row(task.task_id)
            if (
                "groups.read" not in plugin.manifest.capabilities
                or group_id not in task.context_groups
                or grant != self._grants.get(task.task_id)
                or not row
                or not row["enabled"]
                or row["plugin_id"] != task.plugin_id
                or group_id not in json.loads(row["groups_json"])
            ):
                raise PermissionError("group context not authorized")

        async def read_at(group_id, at):
            authorize(group_id)
            source = self.group_source
            if source is None:
                return None
            scope = SnapshotScope(source.bot_id, group_id, f"{task.plugin_id}:{task.task_id}")
            current = await source.read(scope, at)
            authorize(group_id)
            return select_snapshot(
                current,
                authorized=scope,
                requested_group=group_id,
                revision=current.value.revision if current else None,
                now=datetime.fromtimestamp(self.clock(), UTC),
            )

        async def read(group_id):
            at = self.clock()
            value = await read_at(group_id, at)
            if value is not None:
                used[group_id] = (at, value)
            return value

        async def submit(target, content, dedup_key, reason, expires_at):
            check_execution(target)
            if target in used:
                at, value = used[target]
                # Rebuild at the same cutoff so natural cooling does not change the comparison.
                if await read_at(target, at) != value:
                    raise PermissionError("group context expired or changed")
            if not isinstance(dedup_key, str) or not dedup_key.strip():
                raise AutomationConfigError("delivery dedup_key must be nonempty")
            if not isinstance(content, DeliveryContent):
                raise AutomationConfigError("invalid delivery content")
            fields = dict(
                group_id=target,
                dedup_key=dedup_key,
                kind=content.kind,
                text=content.text,
                reason=reason,
            )

            if not live:
                return self.store.submit_preview(execution, **fields)
            evidence = used.get(target)

            async def guard():
                if not active() or not unchanged(target):
                    return False
                if evidence:
                    at, value = evidence
                    source = self.group_source
                    scope = SnapshotScope(source.bot_id, target, f"{task.plugin_id}:{task.task_id}")
                    try:
                        current = await source.read(scope, at)
                        if (
                            select_snapshot(
                                current,
                                authorized=scope,
                                requested_group=target,
                                revision=value.revision,
                                now=datetime.fromtimestamp(self.clock(), UTC),
                            )
                            != value
                        ):
                            return False
                    except Exception:
                        return False
                return (
                    active()
                    and unchanged(target)
                    and grant == self._grants.get(task.task_id)
                    and execution.scheduled_at >= self._started_at
                )

            return self.dispatch.enqueue(execution, content, guard, expires_at, **fields)

        async def check_model(target):
            check_execution(target)
            if target in used:
                at, value = used[target]
                if await read_at(target, at) != value:
                    raise PermissionError("group context expired or changed")

        models, render = (
            self.resources(task, execution, check_model) if self.resources else (None, None)
        )
        ctx = TaskContext(
            task,
            execution,
            DeliveryContext(submit),
            GroupContext(read),
            models,
            render,
            self._started_at,
            preview_of_live,
            {g: max(self._started_at, stamps.get(g, (0, 0))[1]) for g in task.groups},
        )
        try:
            async with asyncio.timeout(30):
                await plugin.execute(ctx)
        except asyncio.CancelledError:
            self.store.finish_execution(execution.execution_id, "skipped", "Cancelled")
            raise
        except Exception as exc:
            self.store.finish_execution(execution.execution_id, "failed", type(exc).__name__)
        else:
            self.store.finish_execution(execution.execution_id, "succeeded")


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
