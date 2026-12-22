"""Bounded, authenticated views of one running task, plus explicit group grants."""

from datetime import datetime
import math

from pydantic import BaseModel, ConfigDict, Field

from ..automation.models import task_timezone
from ..config import ConfigError
from ..group_snapshot import SnapshotScope


class GrantChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    plugin: str
    group: str
    alias: str
    revision: int = Field(ge=0)
    summary: bool
    model: bool


def task_form(service, key):
    task = service.settings.tasks.get(key)
    ext = service.extensions
    if not task or not ext or not ext.access or task.plugin_id in service.host.plugin_errors:
        raise ConfigError("请先确认插件已加载")
    form = ext.forms.get(task.plugin_id)
    if not form or not form.applies(task.options, task.groups):
        raise ConfigError("当前任务不支持此面板")
    return task, form


def dashboard(plugin, form, task, target, since):
    def cell(value):
        if isinstance(value, str):
            return value[:256]
        if type(value) in (int, float) and math.isfinite(value):
            return value
        return None

    if not (form.metrics or form.columns):
        return {}
    try:
        result = plugin.dashboard(task.task_id, target, since, 20)
        metrics = result.get("metrics", {})
        rows = result.get("rows", [])
        return {
            "metrics": {label: cell(metrics.get(k)) for k, label in form.metrics.items()},
            "columns": list(form.columns.values()),
            "rows": [[cell(row.get(k)) for k in form.columns] for row in rows[:20]],
        }
    except Exception:
        return {"error": "插件统计暂不可用"}


def issues(service, task, form, target, state):
    if not task.enabled:
        return ["任务已停用"]
    if task.task_id in service.host.restricted:
        return ["配置已变更，待重启"]
    if not form.group_enabled(task.options, target):
        return ["此群已停用"]
    result = []
    if (form.summary_only or form.model_role) and not state["context"]:
        result.append("任务未授权群背景")
    if form.summary_only and not state["summary"]:
        result.append("未授权动态简介")
    if form.model_role:
        if not state["model"]:
            result.append("未授权模型调用")
        if not state["model_ready"]:
            result.append("请检查模型绑定与预算")
        else:
            pool = service.extensions.pool
            day = (
                datetime.fromtimestamp(service.store.clock(), task_timezone("Asia/Shanghai"))
                .date()
                .isoformat()
            )
            spent = service.store.con.execute(
                "SELECT coalesce(sum(amount),0) FROM model_usage WHERE plugin=? AND day=?",
                (task.plugin_id, day),
            ).fetchone()[0]
            if pool.today()["used_cny"] >= pool.total or spent >= state["limit"] * 1e9:
                result.append("今日预算已用完")
    return result


def permission_overview(service, task):
    ext = service.extensions
    if (
        not ext
        or not ext.access
        or task.plugin_id not in ext.forms
        or task.plugin_id in service.host.plugin_errors
    ):
        return {}
    form = ext.forms[task.plugin_id]
    if not form.applies(task.options, task.groups):
        return {}
    return {
        target: issues(service, task, form, target, ext.access.state(task, target))
        for target in task.groups
    }


async def panel(service, key, target):
    task, form = task_form(service, key)
    if target not in task.groups:
        raise ConfigError("请选择当前任务的目标群")
    ext = service.extensions
    state = ext.access.state(task, target)
    now = service.store.clock()
    since = (
        datetime.fromtimestamp(now, task_timezone("Asia/Shanghai"))
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )
    problems = issues(service, task, form, target, state)
    if not service.allowed():
        problems.append("自动化已暂停")
    if task.mode == "live" and (not service.dispatch or not service.dispatch.enabled):
        problems.append("发送通道关闭")
    if (
        form.summary_only
        and state["context"]
        and state["summary"]
        and key not in service.host.restricted
    ):
        source = service.host.group_source
        try:
            if source is None:
                raise PermissionError
            scope = SnapshotScope(source.bot_id, target, f"{task.plugin_id}:{key}")
            snapshot = await source.read(scope, now)
            if not snapshot or not snapshot.value.group_summary.strip():
                problems.append("没有可用的群简介")
        except PermissionError:
            problems.append("群状态或记忆权限不可用")
    sent = service.store.con.execute(
        "SELECT count(*) FROM deliveries JOIN dispatch USING(delivery_id) "
        "WHERE task_id=? AND group_id=? AND state='sent' AND finished_at>=?",
        (key, target, since),
    ).fetchone()[0]
    plugin = service.host.registry.get(task.plugin_id)
    return dict(
        plugin=task.plugin_id,
        group=target,
        access=state,
        problems=problems,
        needs_summary=form.summary_only,
        needs_model=bool(form.model_role),
        sent=sent,
        report=dashboard(plugin, form, task, target, since),
    )
