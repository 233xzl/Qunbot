"""Built-in automation plugins and offline helpers."""

from .scheduled_message import ScheduledMessagePlugin
from .wire_news import ScoredWireItem, WireFilterContext, WireItem, WireNewsFilter, WireReplay

# Static validators only: reading a draft never loads an external plugin.
OPTION_VALIDATORS = {ScheduledMessagePlugin.manifest.plugin_id: ScheduledMessagePlugin.content}

__all__ = [
    "ScheduledMessagePlugin",
    "ScoredWireItem",
    "WireFilterContext",
    "WireItem",
    "WireNewsFilter",
    "WireReplay",
]
