"""Stable data types for the first automation SDK."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import math
import re
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class AutomationConfigError(ValueError):
    """A plugin, task, trigger, or delivery violates the automation contract."""


DeliveryKind = Literal["text"]
TaskMode = Literal["preview", "live"]
TriggerKind = Literal["interval", "daily"]
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


def _validate_identifier(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise AutomationConfigError(
            f"{field_name} must match [a-z][a-z0-9_-]{{0,63}}"
        )


def _validate_timezone(value: str) -> None:
    if not isinstance(value, str) or not value:
        raise AutomationConfigError("timezone must be a valid IANA timezone")
    try:
        ZoneInfo(value)
    except ZoneInfoNotFoundError:
        raise AutomationConfigError(f"unknown timezone: {value}") from None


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
        if any(not isinstance(capability, str) or not capability for capability in self.capabilities):
            raise AutomationConfigError("plugin capabilities must be nonempty strings")


@dataclass(frozen=True)
class TriggerSpec:
    kind: TriggerKind
    every_seconds: int | None = None
    at: str | None = None
    timezone: str = "Asia/Shanghai"
    start_at: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.timezone, str) or not self.timezone:
            raise AutomationConfigError("timezone must be a nonempty IANA timezone name")
        if self.start_at is not None and (not isinstance(self.start_at, (int, float)) or not math.isfinite(self.start_at)):
            raise AutomationConfigError("start_at must be a finite timestamp")
        if self.kind == "interval":
            if isinstance(self.every_seconds, bool) or not isinstance(self.every_seconds, int) or self.every_seconds <= 0:
                raise AutomationConfigError("interval trigger needs every_seconds > 0")
        elif self.kind == "daily":
            _validate_timezone(self.timezone)
            if (
                not isinstance(self.at, str)
                or len(self.at) != 5
                or self.at[2] != ":"
                or not self.at[:2].isdigit()
                or not self.at[3:].isdigit()
            ):
                raise AutomationConfigError("daily trigger needs at='HH:MM'")
            hour, minute = int(self.at[:2]), int(self.at[3:])
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise AutomationConfigError("daily trigger needs a valid time")
        else:
            raise AutomationConfigError(f"unsupported trigger kind: {self.kind}")

    def as_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    plugin_id: str
    groups: tuple[str, ...]
    trigger: TriggerSpec
    options: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    mode: TaskMode = "preview"

    def __post_init__(self) -> None:
        _validate_identifier(self.task_id, "task_id")
        _validate_identifier(self.plugin_id, "plugin_id")
        if not self.groups:
            raise AutomationConfigError("a task needs at least one explicit target group")
        if any(not isinstance(group, str) or not group.strip() for group in self.groups):
            raise AutomationConfigError("task groups must be nonempty strings")
        if len(set(self.groups)) != len(self.groups):
            raise AutomationConfigError("task groups must not contain duplicates")
        if not isinstance(self.options, dict):
            raise AutomationConfigError("task options must be an object")
        if self.mode not in ("preview", "live"):
            raise AutomationConfigError("task mode must be preview or live")
        if self.mode == "live":
            raise AutomationConfigError("live delivery is not implemented in A1")

    def options_json(self) -> str:
        return json.dumps(self.options, ensure_ascii=False, sort_keys=True)


@dataclass(frozen=True)
class DeliveryContent:
    kind: DeliveryKind
    text: str

    def __post_init__(self) -> None:
        if self.kind != "text":
            raise AutomationConfigError("A1 only supports text delivery")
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
