"""Session-owned scheduler with optional trusted extensions and dispatch."""

import asyncio
from pathlib import Path
import time

from .config import AutomationSettings
from .delivery import Dispatch
from .extensions import Extensions
from .host import AutomationHost
from .plugins import ScheduledMessagePlugin
from .store import AutomationStore


def database_path(config_store: Path | None, chat_db: Path, offline: bool) -> Path:
    root = config_store.parent if config_store else chat_db.parent
    if offline:
        root = root / "demo"
    return root / "automation" / "automation.sqlite3"


class AutomationService:
    def __init__(
        self,
        settings: AutomationSettings,
        path,
        pause,
        stop,
        log,
        *,
        group_source=None,
        sender=None,
        rate=None,
        busy=lambda: False,
        runtime_settings=None,
        models_allowed=False,
        account=None,
    ):
        self.account = account
        self.settings = settings
        self.path = path
        self.pause = pause
        self.stop = stop
        self.log = log
        self.group_source = group_source
        self.sender, self.rate, self.busy = sender, rate, busy
        self.runtime_settings, self.models_allowed = runtime_settings, models_allowed
        self.dispatch = self.extensions = self.writer = None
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
            if self.settings.live_send and self.sender and self.rate:
                self.dispatch = Dispatch(self.store, self.sender, self.rate, self.busy)
            self.host = AutomationHost(
                self.store,
                allowed=self.allowed,
                group_source=self.group_source,
                dispatch=self.dispatch,
            )
            self.host.register_plugin(ScheduledMessagePlugin())
            errors = {}
            if self.runtime_settings:
                self.extensions = Extensions(
                    self.host, self.runtime_settings, self.models_allowed, self.account
                )
                self.host.resources = self.extensions.resources
                try:
                    errors = self.extensions.load(self.settings)
                except Exception as exc:
                    self.log(f"automation extensions unavailable: {type(exc).__name__}")
            await self.host.start(self.settings)
            self.host.plugin_errors.update(errors)
            if self.dispatch:
                self.writer = asyncio.create_task(self._send(), name="automation:dispatch")
            self.worker = asyncio.create_task(self._run(), name="automation:scheduler")
        except Exception as exc:
            self._failed(exc)
            await self.aclose()

    async def _send(self):
        try:
            while not self.stop.is_set():
                if self.allowed():
                    self.host.skip_before(max(self.resumed_at, self.pause.since))
                    await self.dispatch.drain()
                else:
                    self.dispatch.cancel_waiting()
                await asyncio.sleep(0.25)
        except Exception as exc:
            self._failed(exc)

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

    def owner_command(self, action, message):
        value = {"automation_pause": True, "automation_resume": False, "automation_status": None}[
            action
        ]
        with self.store.con:
            self.store.con.execute("BEGIN IMMEDIATE")
            if not self.store.con.execute(
                "INSERT OR IGNORE INTO owner_commands VALUES (?,?,?,?,?)",
                (message.bot_id, message.group_id, message.message_id, action, self.store.clock()),
            ).rowcount:
                return None
            if value is not None:
                self.store.set_paused(value)
        if value is not None:
            self._apply_pause(value)
        if self.paused:
            return "automation_paused"
        return "automation_global_pause" if self.pause.is_paused() else "automation_running"

    def set_paused(self, value: bool):
        if self.paused != value:
            self.store.set_paused(value)
            self._apply_pause(value)

    def _apply_pause(self, value):
        if self.paused != value:
            self.paused = value
            if value and self.dispatch:
                self.dispatch.cancel_waiting()
            if not value:
                self.resumed_at = time.time()
                if self.host:
                    self.host.skip_before(self.resumed_at)

    async def aclose(self):
        if self.writer:
            self.writer.cancel()
            await asyncio.gather(self.writer, return_exceptions=True)
            self.writer = None
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            self.worker = None
        try:
            if self.host:
                await self.host.stop()
        finally:
            if self.extensions:
                self.extensions.close()
            if self.dispatch and self.store:
                self.dispatch.cancel_waiting()
            self.host = None
            if self.store:
                self.store.close()
                self.store = None
