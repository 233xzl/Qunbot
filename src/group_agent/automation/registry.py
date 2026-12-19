"""Plugin registry and the in-process plugin protocol."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .models import AutomationConfigError, PluginManifest


class PluginProtocol(Protocol):
    manifest: PluginManifest

    async def start(self, ctx: object) -> None: ...

    async def stop(self) -> None: ...

    async def execute(self, ctx: object) -> None: ...


@dataclass
class PluginRegistry:
    _plugins: dict[str, PluginProtocol]

    def __init__(self) -> None:
        self._plugins = {}

    def register(self, plugin: PluginProtocol) -> None:
        manifest = plugin.manifest
        if manifest.plugin_id in self._plugins:
            raise AutomationConfigError(f"duplicate plugin: {manifest.plugin_id}")
        self._plugins[manifest.plugin_id] = plugin

    def get(self, plugin_id: str) -> PluginProtocol:
        try:
            return self._plugins[plugin_id]
        except KeyError:
            raise AutomationConfigError(f"plugin is not registered: {plugin_id}") from None

    def manifests(self) -> tuple[PluginManifest, ...]:
        return tuple(plugin.manifest for plugin in self._plugins.values())
