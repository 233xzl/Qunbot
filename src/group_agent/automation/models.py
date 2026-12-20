"""Stable data types for the first automation SDK."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, timedelta, timezone, tzinfo
import json
import math
import re
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class AutomationConfigError(ValueError):
    """A plugin, task, trigger, or delivery violates the automation contract."""


DeliveryKind = Literal["text", "image"]
TaskMode = Literal["preview", "live"]
TriggerKind = Literal["interval", "daily"]
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


def _validate_identifier(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise AutomationConfigError(f"{field_name} must match [a-z][a-z0-9_-]{{0,63}}")


def task_timezone(value: str) -> tzinfo:
    # Match the chat clock and usage ledger even on systems without IANA data.
    if value == "Asia/Shanghai":
        return timezone(timedelta(hours=8))
    if value == "UTC":
        return UTC
    if not isinstance(value, str) or not value:
        raise AutomationConfigError("timezone must be a valid IANA timezone")
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise AutomationConfigError("unknown timezone") from None


@dataclass(frozen=True)
class PluginManifest:
    plugin_id: str
    version: str = "0.1.0"
    sdk_major: int = 1
    capabilities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_identifier(self.plugin_id, "plugin_id")
        if not isinstance(self.version, str) or not self.version.strip():
            raise AutomationConfigError("plugin version must be nonempty")
        if self.sdk_major != 1:
            raise AutomationConfigError("unsupported automation SDK major version")
        if any(
            not isinstance(capability, str) or not capability for capability in self.capabilities
        ):
            raise AutomationConfigError("plugin capabilities must be nonempty strings")


@dataclass(frozen=True)
class TriggerSpec:
    kind: TriggerKind
    every_seconds: int | None = None
    at: str | None = None
    timezone: str = "Asia/Shanghai"
    start_at: float | None = None

    def __post_init__(self) -> None:
        task_timezone(self.timezone)
        if self.start_at is not None and (
            type(self.start_at) not in (int, float) or not math.isfinite(self.start_at)
        ):
            raise AutomationConfigError("start_at must be a finite timestamp")
        if self.kind == "interval":
            if self.at is not None:
                raise AutomationConfigError("interval trigger does not accept at")
            if (
                isinstance(self.every_seconds, bool)
                or not isinstance(self.every_seconds, int)
                or self.every_seconds <= 0
            ):
                raise AutomationConfigError("interval trigger needs every_seconds > 0")
        elif self.kind == "daily":
            if self.every_seconds is not None or self.start_at is not None:
                raise AutomationConfigError("daily trigger does not accept interval fields")
            if (
                not isinstance(self.at, str)
                or len(self.at) != 5
                or self.at[2] != ":"
                or not self.at[:2].isdecimal()
                or not self.at[3:].isdecimal()
            ):
                raise AutomationConfigError("daily trigger needs at='HH:MM'")
            hour, minute = int(self.at[:2]), int(self.at[3:])
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise AutomationConfigError("daily trigger needs a valid time")
        else:
            raise AutomationConfigError("unsupported trigger kind")

    def as_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    plugin_id: str
    groups: tuple[str, ...]
    trigger: TriggerSpec
    options: Mapping[str, Any] = field(default_factory=dict)
    enabled: bool = True
    mode: TaskMode = "preview"
    context_groups: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_identifier(self.task_id, "task_id")
        _validate_identifier(self.plugin_id, "plugin_id")
        if not isinstance(self.enabled, bool) or not isinstance(self.trigger, TriggerSpec):
            raise AutomationConfigError("invalid task enabled flag or trigger")
        if not isinstance(self.groups, tuple) or not self.groups:
            raise AutomationConfigError("a task needs at least one explicit target group")
        if any(
            not isinstance(group, str) or not group or group.strip() != group
            for group in self.groups
        ):
            raise AutomationConfigError("task groups must be nonempty strings")
        if len(set(self.groups)) != len(self.groups):
            raise AutomationConfigError("task groups must not contain duplicates")
        if (
            not isinstance(self.context_groups, tuple)
            or any(g not in self.groups for g in self.context_groups)
            or len(set(self.context_groups)) != len(self.context_groups)
        ):
            raise AutomationConfigError("context_groups must be a unique subset of task groups")
        if not isinstance(self.options, Mapping):
            raise AutomationConfigError("task options must be an object")
        if self.mode not in ("preview", "live"):
            raise AutomationConfigError("task mode must be preview or live")

    def options_json(self) -> str:
        return json.dumps(
            self.options, ensure_ascii=False, sort_keys=True, default=dict, allow_nan=False
        )


@dataclass(frozen=True)
class DeliveryContent:
    kind: DeliveryKind
    text: str

    png: bytes | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.kind == "image":
            from .render import validate_png

            validate_png(self.png)
        elif self.kind != "text" or self.png is not None:
            raise AutomationConfigError("invalid delivery content")
        if not isinstance(self.text, str) or not self.text.strip():
            raise AutomationConfigError("delivery text must be nonempty")
        if len(self.text) > 12000:
            raise AutomationConfigError("delivery text is too long")


@dataclass(frozen=True)
class ExecutionRecord:
    execution_id: str
    task_id: str
    trigger_key: str
    scheduled_at: float
    status: str


@dataclass(frozen=True)
class DeliveryRecord:
    delivery_id: str
    execution_id: str
    task_id: str
    group_id: str
    dedup_key: str
    kind: str
    text: str
    state: str
    reason: str | None
