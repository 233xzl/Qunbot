"""Parse preview settings without starting plugins or opening any stores."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from .models import AutomationConfigError, TaskSpec, TriggerSpec, _validate_identifier


@dataclass(frozen=True)
class PluginSettings:
    enabled: bool = False


@dataclass(frozen=True)
class AutomationSettings:
    enabled: bool = False
    live_send: bool = False
    plugins: Mapping[str, PluginSettings] = field(default_factory=lambda: MappingProxyType({}))
    tasks: Mapping[str, TaskSpec] = field(default_factory=lambda: MappingProxyType({}))


def _table(value, path, fields=None):
    if not isinstance(value, dict):
        raise AutomationConfigError(f"{path}: expected a table")
    if fields is not None and value.keys() - fields:
        raise AutomationConfigError(f"{path}: unknown field")
    return value


def _flag(table, path, key="enabled"):
    value = table.get(key, False)
    if not isinstance(value, bool):
        raise AutomationConfigError(f"{path}.{key}: expected true or false")
    return value


def parse_automation(data) -> AutomationSettings:
    from ..config_service import freeze

    _table(data, "automation", {"enabled", "live_send", "plugins", "tasks"})
    if _flag(data, "automation", "live_send"):
        raise AutomationConfigError("automation.live_send: only preview is supported")
    plugins = {}
    for name, plugin in _table(data.get("plugins", {}), "automation.plugins").items():
        _validate_identifier(name, "automation.plugins identifier")
        path = f"automation.plugins.{name}"
        _table(plugin, path, {"enabled"})
        plugins[name] = PluginSettings(_flag(plugin, path))

    tasks = {}
    for name, entry in _table(data.get("tasks", {}), "automation.tasks").items():
        _validate_identifier(name, "automation.tasks identifier")
        path = f"automation.tasks.{name}"
        _table(entry, path, {"plugin", "enabled", "mode", "groups", "context_groups", "trigger", "options"})
        plugin_id = entry.get("plugin")
        if not isinstance(plugin_id, str) or plugin_id not in plugins:
            raise AutomationConfigError(f"{path}.plugin: declare plugin in automation.plugins")
        groups = entry.get("groups")
        if not isinstance(groups, list):
            raise AutomationConfigError(f"{path}.groups: expected a list")
        context_groups = entry.get("context_groups", [])
        if not isinstance(context_groups, list):
            raise AutomationConfigError(f"{path}.context_groups: expected a list")
        trigger = _table(entry.get("trigger"), f"{path}.trigger", TriggerSpec.__dataclass_fields__)
        if "kind" not in trigger:
            raise AutomationConfigError(f"{path}.trigger.kind: required")
        options = _table(entry.get("options", {}), f"{path}.options")
        enabled = _flag(entry, path)
        try:
            task = TaskSpec(
                name,
                plugin_id,
                tuple(groups),
                TriggerSpec(**trigger),
                options=freeze(options),
                enabled=enabled,
                mode=entry.get("mode", "preview"),
                context_groups=tuple(context_groups),
            )
            # Keep unavailable plugins' options for rollback.
            from .plugins import OPTION_VALIDATORS

            if validator := OPTION_VALIDATORS.get(plugin_id):
                validator(task.options)
            task.options_json()
        except AutomationConfigError as exc:
            raise AutomationConfigError(f"{path}: {exc}") from None
        except (TypeError, ValueError, OverflowError):
            raise AutomationConfigError(f"{path}: invalid trigger or non-JSON options") from None
        tasks[name] = task
    return AutomationSettings(
        enabled=_flag(data, "automation"), plugins=freeze(plugins), tasks=freeze(tasks)
    )
