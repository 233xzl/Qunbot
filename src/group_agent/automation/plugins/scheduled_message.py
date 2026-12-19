"""Built-in scheduled text message plugin used to validate the automation host."""

from __future__ import annotations

from ..models import DeliveryContent, PluginManifest


class ScheduledMessagePlugin:
    manifest = PluginManifest("scheduled_message", version="0.1.0")

    async def start(self, ctx) -> None:
        self.started = True

    async def stop(self) -> None:
        self.started = False

    async def execute(self, ctx) -> None:
        text = ctx.options.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("scheduled_message.options.text is required")
        for group_id in ctx.targets:
            await ctx.delivery.submit(
                target=group_id,
                content=DeliveryContent("text", text),
                dedup_key=ctx.execution.trigger_key,
                reason="scheduled_message",
            )
