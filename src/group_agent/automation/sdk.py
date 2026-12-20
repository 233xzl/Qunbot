"""Public, versioned import surface for trusted automation plugins."""

from ..group_snapshot import GroupSnapshotV2, Snapshot, TopicSignal
from .host import GroupContext, PluginContext, TaskContext
from .models import (
    AutomationConfigError,
    DeliveryContent,
    DeliveryRecord,
    ExecutionRecord,
    PluginManifest,
    TaskSpec,
    TriggerSpec,
)

__all__ = [
    "AutomationConfigError",
    "DeliveryContent",
    "DeliveryRecord",
    "ExecutionRecord",
    "GroupContext",
    "GroupSnapshotV2",
    "PluginContext",
    "PluginManifest",
    "Snapshot",
    "TaskContext",
    "TaskSpec",
    "TopicSignal",
    "TriggerSpec",
]
