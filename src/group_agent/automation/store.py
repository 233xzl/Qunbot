"""SQLite persistence for automation state, separate from chat messages."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import time
from typing import Any
from uuid import uuid4

from .models import DeliveryRecord, ExecutionRecord, PluginManifest, TaskSpec


SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS plugins (
    plugin_id TEXT PRIMARY KEY,
    version TEXT NOT NULL,
    sdk_major INTEGER NOT NULL,
    capabilities TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    registered_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    plugin_id TEXT NOT NULL REFERENCES plugins(plugin_id),
    enabled INTEGER NOT NULL,
    mode TEXT NOT NULL CHECK(mode IN ('preview', 'live')),
    groups_json TEXT NOT NULL,
    trigger_json TEXT NOT NULL,
    options_json TEXT NOT NULL,
    next_run_at REAL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS executions (
    execution_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    trigger_key TEXT NOT NULL,
    scheduled_at REAL NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL,
    status TEXT NOT NULL CHECK(status IN ('running', 'succeeded', 'failed', 'skipped')),
    error TEXT,
    UNIQUE(task_id, trigger_key)
);
CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    execution_id TEXT NOT NULL REFERENCES executions(execution_id),
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    group_id TEXT NOT NULL,
    dedup_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('preview', 'pending', 'sent', 'failed', 'uncertain', 'cancelled')),
    reason TEXT,
    created_at REAL NOT NULL,
    UNIQUE(task_id, group_id, dedup_key)
);
CREATE INDEX IF NOT EXISTS executions_task_schedule ON executions(task_id, scheduled_at);
CREATE INDEX IF NOT EXISTS deliveries_task_created ON deliveries(task_id, created_at);
"""


class AutomationStore:
    def __init__(self, path: Path | str, *, clock=time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.con = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA foreign_keys = ON")
        self.con.execute("PRAGMA journal_mode = WAL")
        self.con.executescript(SCHEMA)

    def close(self) -> None:
        self.con.close()

    def register_plugin(self, manifest: PluginManifest) -> None:
        self.con.execute(
            """INSERT INTO plugins(plugin_id,version,sdk_major,capabilities,registered_at)
               VALUES(?,?,?,?,?)
               ON CONFLICT(plugin_id) DO UPDATE SET version=excluded.version,
                 sdk_major=excluded.sdk_major, capabilities=excluded.capabilities,
                 enabled=1""",
            (
                manifest.plugin_id,
                manifest.version,
                manifest.sdk_major,
                json.dumps(manifest.capabilities, ensure_ascii=False),
                self.clock(),
            ),
        )

    def upsert_task(self, task: TaskSpec, *, next_run_at: float | None) -> None:
        self.con.execute(
            """INSERT INTO tasks(task_id,plugin_id,enabled,mode,groups_json,trigger_json,
                                  options_json,next_run_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(task_id) DO UPDATE SET plugin_id=excluded.plugin_id,
                 enabled=excluded.enabled, mode=excluded.mode, groups_json=excluded.groups_json,
                 trigger_json=excluded.trigger_json, options_json=excluded.options_json,
                 next_run_at=excluded.next_run_at, updated_at=excluded.updated_at""",
            (
                task.task_id,
                task.plugin_id,
                int(task.enabled),
                task.mode,
                json.dumps(task.groups, ensure_ascii=False),
                task.trigger.as_json(),
                task.options_json(),
                next_run_at,
                self.clock(),
            ),
        )

    def set_task_next_run(self, task_id: str, next_run_at: float | None) -> None:
        self.con.execute(
            "UPDATE tasks SET next_run_at=?, updated_at=? WHERE task_id=?",
            (next_run_at, self.clock(), task_id),
        )

    def task_rows(self) -> list[sqlite3.Row]:
        return list(self.con.execute("SELECT * FROM tasks ORDER BY task_id"))

    def claim_execution(self, task_id: str, trigger_key: str, scheduled_at: float) -> ExecutionRecord | None:
        execution_id = uuid4().hex
        now = self.clock()
        try:
            self.con.execute(
                """INSERT INTO executions(execution_id,task_id,trigger_key,scheduled_at,started_at,status)
                   VALUES(?,?,?,?,?,'running')""",
                (execution_id, task_id, trigger_key, scheduled_at, now),
            )
        except sqlite3.IntegrityError:
            return None
        return ExecutionRecord(execution_id, task_id, trigger_key, scheduled_at, "running")

    def finish_execution(self, execution_id: str, status: str, error: str | None = None) -> None:
        if status not in ("succeeded", "failed", "skipped"):
            raise ValueError(status)
        self.con.execute(
            "UPDATE executions SET ended_at=?, status=?, error=? WHERE execution_id=?",
            (self.clock(), status, error, execution_id),
        )

    def submit_preview(
        self,
        execution: ExecutionRecord,
        *,
        group_id: str,
        dedup_key: str,
        kind: str,
        text: str,
        reason: str | None,
    ) -> DeliveryRecord | None:
        delivery_id = uuid4().hex
        try:
            self.con.execute(
                """INSERT INTO deliveries(delivery_id,execution_id,task_id,group_id,dedup_key,
                                           kind,text,state,reason,created_at)
                   VALUES(?,?,?,?,?,?,?,'preview',?,?)""",
                (
                    delivery_id,
                    execution.execution_id,
                    execution.task_id,
                    group_id,
                    dedup_key,
                    kind,
                    text,
                    reason,
                    self.clock(),
                ),
            )
        except sqlite3.IntegrityError:
            return None
        return DeliveryRecord(
            delivery_id,
            execution.execution_id,
            execution.task_id,
            group_id,
            dedup_key,
            kind,
            text,
            "preview",
            reason,
        )

    def executions(self, task_id: str | None = None) -> list[sqlite3.Row]:
        if task_id is None:
            return list(self.con.execute("SELECT * FROM executions ORDER BY scheduled_at"))
        return list(
            self.con.execute("SELECT * FROM executions WHERE task_id=? ORDER BY scheduled_at", (task_id,))
        )

    def deliveries(self, task_id: str | None = None) -> list[sqlite3.Row]:
        if task_id is None:
            return list(self.con.execute("SELECT * FROM deliveries ORDER BY created_at"))
        return list(
            self.con.execute("SELECT * FROM deliveries WHERE task_id=? ORDER BY created_at", (task_id,))
        )

    def preview_rows(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.con.execute("SELECT * FROM deliveries ORDER BY created_at")]


