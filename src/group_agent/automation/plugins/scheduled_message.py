"""Built-in scheduled text message plugin used to validate the automation host."""

from __future__ import annotations

from ..sdk import AutomationConfigError, DeliveryContent, PluginManifest


class ScheduledMessagePlugin:
    manifest = PluginManifest("scheduled_message", version="0.1.0")

    @staticmethod
    def content(options) -> DeliveryContent:
        if set(options) != {"text"}:
            raise AutomationConfigError("scheduled_message.options requires only text")
        return DeliveryContent("text", options["text"])

    async def start(self, ctx) -> None:
        self.started = True

    async def stop(self) -> None:
        self.started = False

    async def execute(self, ctx) -> None:
        content = self.content(ctx.options)
        for group_id in ctx.targets:
            await ctx.delivery.submit(
                target=group_id,
                content=content,
                dedup_key=ctx.execution.trigger_key,
                reason="scheduled_message",
            )
