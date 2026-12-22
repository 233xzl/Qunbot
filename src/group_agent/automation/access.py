"""Task-specific grants. Never changes the trusted package, credentials or price table."""

from ..config import ConfigError
from ..group_snapshot import SnapshotScope

SCHEMA = """CREATE TABLE IF NOT EXISTS task_access (
    bot TEXT NOT NULL, plugin TEXT NOT NULL, task TEXT NOT NULL, target TEXT NOT NULL,
    summary INTEGER NOT NULL, model INTEGER NOT NULL, role TEXT NOT NULL, alias TEXT NOT NULL,
    revision INTEGER NOT NULL, updated_at REAL NOT NULL,
    PRIMARY KEY(bot,plugin,task,target)
)"""


class Access:
    def __init__(self, extensions, local, config):
        self.ext = extensions
        self.host = extensions.host
        self.bot = extensions.settings().bot_id
        self.con = self.host.store.con
        self.con.execute(SCHEMA)
        self.summaries = {
            SnapshotScope(r["bot"], r["group"], r["purpose"]) for r in local.get("summary_only", [])
        }
        self.saved = {
            (r["plugin"], r["task"], r["target"]): dict(r)
            for r in self.con.execute("SELECT * FROM task_access WHERE bot=?", (self.bot,))
        }
        for (plugin, task, target), row in self.saved.items():
            spec = config.tasks.get(task)
            form = self.ext.forms.get(plugin)
            if not row["summary"] or (
                form
                and form.summary_only
                and spec
                and spec.plugin_id == plugin
                and target in spec.context_groups
                and form.applies(spec.options, spec.groups)
            ):
                self._set_summary(plugin, task, target, row["summary"])
        self._refresh()

    def _scope(self, plugin, task, target):
        return SnapshotScope(self.bot, target, f"{plugin}:{task}")

    def _set_summary(self, plugin, task, target, allowed):
        scope = self._scope(plugin, task, target)
        if allowed:
            self.summaries.add(scope)
        else:
            self.summaries.discard(scope)

    def _refresh(self):
        source = self.host.group_source
        if hasattr(source, "allow_summaries"):
            source.allow_summaries(
                [dict(bot=s.bot_id, group=s.group_id, purpose=s.purpose) for s in self.summaries]
            )

    def state(self, task, target):
        plugin = task.plugin_id
        form = self.ext.forms[plugin]
        roles, limit, _, defaults = self.ext.bindings[plugin]
        row = self.saved.get((plugin, task.task_id, target))
        alias = roles.get(form.model_role, "")
        model = (
            (bool(row["model"]) and row["role"] == form.model_role and row["alias"] == alias)
            if row
            else target in defaults
        )
        summary = self._scope(plugin, task.task_id, target) in self.summaries
        context = target in self.host.context_groups(task.task_id)
        return dict(
            revision=row["revision"] if row else 0,
            summary=summary,
            model=model,
            context=context,
            alias=alias,
            role=form.model_role,
            limit=min(limit, self.ext.pool.total),
            model_ready=bool(self.ext.models_allowed and alias and limit and self.ext.pool.total),
        )

    def allowed(self, task, target):
        form = self.ext.forms.get(task.plugin_id)
        if not form or not form.applies(task.options, task.groups):
            return True
        if not form.group_enabled(task.options, target):
            return False
        if not (form.summary_only or form.model_role):
            return True
        state = self.state(task, target)
        return (
            state["context"]
            and task.task_id not in self.host.restricted
            and (not form.summary_only or state["summary"])
            and (not form.model_role or state["model"] and state["model_ready"])
        )

    async def change(self, task, target, *, revision, summary, model, alias):
        plugin, key = task.plugin_id, task.task_id
        form = self.ext.forms[plugin]
        if (
            target not in task.groups
            or not form.applies(task.options, task.groups)
            or not (form.summary_only or form.model_role)
        ):
            raise ConfigError("任务不支持此授权")
        before = self.state(task, target)
        if alias != before["alias"] or revision != before["revision"]:
            raise ConfigError("模型或权限已变化，请重新打开")
        granting = (summary and not before["summary"]) or (model and not before["model"])
        if (summary and not form.summary_only) or (
            model and (not form.model_role or (form.summary_only and not summary))
        ):
            raise ConfigError("请求的权限与插件声明不一致")
        if granting and (
            not before["context"]
            or key in self.host.restricted
            or not task.enabled
            or (model and not before["model_ready"])
        ):
            raise ConfigError("请先检查运行任务、群背景、模型绑定和预算")
        if granting:
            source = self.host.group_source
            try:
                await source.check_policy(self._scope(plugin, key, target))
            except (PermissionError, AttributeError):
                raise ConfigError("请先检查在群状态、归档与记忆权限") from None
        now = self.host.clock()
        values = (
            self.bot,
            plugin,
            key,
            target,
            int(summary),
            int(model),
            form.model_role,
            alias,
            revision + 1,
            now,
        )
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            current = self.con.execute(
                "SELECT revision FROM task_access WHERE bot=? AND plugin=? AND task=? AND target=?",
                values[:4],
            ).fetchone()
            if (current[0] if current else 0) != revision:
                raise ConfigError("授权已变化，请重新打开")
            self.con.execute(
                "INSERT OR REPLACE INTO task_access VALUES(?,?,?,?,?,?,?,?,?,?)", values
            )
        self.saved[plugin, key, target] = dict(
            summary=summary,
            model=model,
            alias=alias,
            role=form.model_role,
            revision=revision + 1,
            updated_at=now,
        )
        self._set_summary(plugin, key, target, summary)
        self._refresh()
        return self.state(task, target)

    def model_allowed(self, task, target, role, defaults):
        row = self.saved.get((task.plugin_id, task.task_id, target))
        form = self.ext.forms.get(task.plugin_id)
        if not row:
            if form and form.applies(task.options, task.groups) and form.model_role:
                return role == form.model_role and target in defaults
            return target in defaults
        if not form or role != form.model_role or not form.applies(task.options, task.groups):
            return False
        alias = self.ext.bindings[task.plugin_id][0].get(role)
        return bool(row["model"] and row["role"] == role and row["alias"] == alias)

    def stamp(self, task, target):
        if not self.allowed(task, target):
            return None
        row = self.saved.get((task.plugin_id, task.task_id, target))
        return (row["revision"], row["updated_at"]) if row else (0, 0)
