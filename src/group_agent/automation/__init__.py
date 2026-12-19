"""Automation host and versioned plugin SDK."""

from .host import AutomationHost
from .models import (
    AutomationConfigError,
    DeliveryContent,
    DeliveryRecord,
    ExecutionRecord,
    PluginManifest,
    TaskSpec,
    TriggerSpec,
)
from .registry import PluginRegistry
from .store import AutomationStore

__all__ = [
    "AutomationConfigError",
    "AutomationHost",
    "AutomationStore",
    "DeliveryContent",
    "DeliveryRecord",
    "ExecutionRecord",
    "PluginManifest",
    "PluginRegistry",
    "TaskSpec",
    "TriggerSpec",
]
