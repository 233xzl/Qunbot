"""Authenticated automation views and preview controls for the current instance."""

from contextlib import closing
from dataclasses import asdict
import sqlite3

from fastapi import APIRouter, HTTPException, Query

from ..automation.models import AutomationConfigError
from ..automation.service import database_path
from ..config import ConfigError
from .automation_panels import GrantChange, panel, permission_overview, task_form


def automation_path(controller):
    settings = controller.settings
    return database_path(
        settings.config_store, settings.serve_db, controller.options.get("offline", False)
    )


def automation_router(controller):
    router = APIRouter(prefix="/api/automation")

    def runtime():
        if controller.state == "running" and controller.session:
            return controller.session.automation
        return None

    def require_runtime():
        service = runtime()
        if not service or service.error or not service.host:
            raise ConfigError("请先启动已启用自动化的 Agent 并检查运行状态")
        return service

    @router.get("/status")
    async def status():
        config = controller.settings.automation
        service = runtime()
        if not config.enabled:
            state = "disabled"
        elif not service:
            state = "stopped"
        elif service.error:
            state = "failed"
        elif not service.allowed():
            state = "paused"
        else:
            state = "running"
        return {
            "state": state,
            "enabled": config.enabled,
            "live_send": bool(
                service
                and service.dispatch
                and service.dispatch.enabled
                and controller.session.settings.live_send
            ),
            "paused": bool(service and service.paused),
            "agent_paused": bool(controller.session and controller.session.pause.paused),
            "error": service.error if service else None,
            "task_count": len(config.tasks),
            "model_usage": service.extensions.pool.today()
            if (service and service.store and service.extensions and service.extensions.pool)
            else None,
        }

    @router.get("/plugins")
    async def plugins():
        service = runtime()
        host = service.host if service else None
        versions = {m.plugin_id: m.version for m in host.registry.manifests()} if host else {}
        capabilities = (
            {m.plugin_id: m.capabilities for m in host.registry.manifests()} if host else {}
        )
        configured = controller.settings.automation.plugins
        return [
            {
                "plugin_id": name,
                "version": versions.get(name),
                "capabilities": capabilities.get(name, ()),
                "enabled": name in configured and configured[name].enabled,
                "error": host.plugin_errors.get(name) if host else None,
            }
            for name in sorted(versions.keys() | configured.keys())
        ]

    @router.get("/tasks")
    async def tasks():
        service = runtime()
        rows = {}
        if service and service.store and not service.error:
            rows = {r["task_id"]: r for r in service.store.task_rows()}
        result = []
        for key, task in controller.settings.automation.tasks.items():
            row = rows.get(key)
            error = (
                service.host.plugin_errors.get(task.plugin_id) if service and service.host else None
            )
            result.append(
                {
                    "task_id": key,
                    "access_issues": permission_overview(service, task)
                    if service and service.host and not service.error
                    else {},
                    "plugin_id": task.plugin_id,
                    "enabled": task.enabled,
                    "mode": task.mode,
                    "groups": task.groups,
                    "context_groups": service.host.context_groups(key)
                    if service and service.host
                    else (),
                    "trigger": asdict(task.trigger),
                    "next_run_at": row["next_run_at"] if row and not error else None,
                    "error": error,
                }
            )
        return result

    def history(table, task_id, limit, offset, execution_id=None):
        # Only the two fixed routes below choose the table. Never create a DB on read.
        path = automation_path(controller)
        if not path.is_file():
            return []
        sql = f"SELECT * FROM {table}"
        params = []
        if execution_id is not None:
            sql += " WHERE execution_id=?"
            params.append(execution_id)
        elif task_id is not None:
            sql += " WHERE task_id=?"
            params.append(task_id)
        sql += " ORDER BY rowid DESC LIMIT ? OFFSET ?"
        try:
            with closing(
                sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
            ) as con:
                con.row_factory = sqlite3.Row
                rows = [dict(row) for row in con.execute(sql, (*params, limit, offset))]
                if (
                    table == "deliveries"
                    and con.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatch'"
                    ).fetchone()
                ):
                    for row in rows:
                        receipt = con.execute(
                            "SELECT message_id,claimed_at,finished_at FROM dispatch WHERE delivery_id=?",
                            (row["delivery_id"],),
                        ).fetchone()
                        if receipt:
                            row.update(dict(receipt))
                            if row["state"] == "pending" and row["claimed_at"] is not None:
                                row["state"] = "sending"
                return rows
        except sqlite3.Error:
            raise HTTPException(503, "自动化历史记录暂不可用") from None

    @router.get("/executions")
    def executions(
        task_id: str | None = None,
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
    ):
        return history("executions", task_id, limit, offset)

    @router.get("/deliveries")
    def deliveries(
        task_id: str | None = None,
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
    ):
        return history("deliveries", task_id, limit, offset)

    @router.post("/tasks/{task_id}/preview")
    async def preview(task_id: str):
        service = require_runtime()
        task = service.settings.tasks.get(task_id)
        if not task:
            raise HTTPException(404, "任务不存在")
        try:
            execution_id = await service.host.preview(task_id)
        except AutomationConfigError as exc:
            raise ConfigError(str(exc)) from None
        records = history("executions", None, 1, 0, execution_id)
        if not records:
            raise HTTPException(503, "预览记录暂不可用")
        return {
            "execution": records[0],
            "deliveries": history("deliveries", None, len(task.groups), 0, execution_id),
        }

    @router.get("/tasks/{task_id}/panel")
    async def task_panel(task_id: str, group: str):
        async with controller.lock:
            return await panel(require_runtime(), task_id, group)

    @router.post("/tasks/{task_id}/access")
    async def set_access(task_id: str, change: GrantChange):
        async with controller.lock:
            service = require_runtime()
            task, _ = task_form(service, task_id)
            if change.plugin != task.plugin_id or controller.options.get("offline", False):
                raise ConfigError("插件不匹配或模拟实例不可授权")
            return await service.extensions.access.change(
                task, change.group, **change.model_dump(exclude={"plugin", "group"})
            )

    @router.post("/pause")
    async def pause():
        require_runtime().set_paused(True)
        return await status()

    @router.post("/resume")
    async def resume():
        require_runtime().set_paused(False)
        return await status()

    return router
