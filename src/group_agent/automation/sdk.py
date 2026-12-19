"""Public, versioned import surface for trusted automation plugins."""

from .host import PluginContext, TaskContext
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
    "PluginContext",
    "PluginManifest",
    "TaskContext",
    "TaskSpec",
    "TriggerSpec",
]
