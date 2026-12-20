"""Session-owned preview scheduler. No model or gateway dependency."""

import asyncio
from pathlib import Path
import time

from .config import AutomationSettings
from .host import AutomationHost
from .plugins import ScheduledMessagePlugin
from .store import AutomationStore


def database_path(config_store: Path | None, chat_db: Path, offline: bool) -> Path:
    root = config_store.parent if config_store else chat_db.parent
    if offline:
        root = root / "demo"
    return root / "automation" / "automation.sqlite3"


class AutomationService:
    def __init__(self, settings: AutomationSettings, path, pause, stop, log, *, group_source=None):
        self.settings = settings
        self.path = path
        self.pause = pause
        self.stop = stop
        self.log = log
        self.group_source = group_source
        self.paused = False
        self.resumed_at = 0.0
        self.error: str | None = None
        self.host: AutomationHost | None = None
        self.store: AutomationStore | None = None
        self.worker: asyncio.Task | None = None

    def allowed(self) -> bool:
        return not (self.error or self.stop.is_set() or self.paused or self.pause.is_paused())

    async def start(self):
        try:
            self.store = AutomationStore(self.path)
            self.paused = self.store.paused()
            self.host = AutomationHost(
                self.store, allowed=self.allowed, group_source=self.group_source
            )
            self.host.register_plugin(ScheduledMessagePlugin())
            await self.host.start(self.settings)
            self.worker = asyncio.create_task(self._run(), name="automation:preview")
        except Exception as exc:
            self._failed(exc)
            await self.aclose()

    def _failed(self, exc):
        self.error = type(exc).__name__
        self.log(f"automation unavailable: {self.error}")

    async def _run(self):
        try:
            while not self.stop.is_set():
                if self.allowed():
                    await self.host.run_due(not_before=max(self.resumed_at, self.pause.since))
                await asyncio.sleep(0.5)
        except Exception as exc:
            self._failed(exc)

    def set_paused(self, value: bool):
        if self.paused != value:
            self.store.set_paused(value)
            self.paused = value
            if not value:
                self.resumed_at = time.time()

    async def aclose(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            self.worker = None
        try:
            if self.host:
                await self.host.stop()
        finally:
            self.host = None
            if self.store:
                self.store.close()
                self.store = None
