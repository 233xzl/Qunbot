"""Opt-in model roles using Qunbot protocol adapters and an independent SQLite ledger."""

import asyncio
import json
import math
from datetime import datetime
from uuid import uuid4

from ..config import load_model_credentials
from ..models import BudgetExceeded, LiveModel, ModelCallError
from ..provider_adapters import build_pai_model
from .decisions import MODEL, VertexDecisions
from .models import task_timezone

SCHEMA = """CREATE TABLE IF NOT EXISTS model_usage (
 id TEXT PRIMARY KEY, day TEXT NOT NULL, plugin TEXT NOT NULL, execution_id TEXT NOT NULL,
 role TEXT NOT NULL, alias TEXT NOT NULL, amount INTEGER NOT NULL, status TEXT NOT NULL,
 input_tokens INTEGER, output_tokens INTEGER);
 CREATE INDEX IF NOT EXISTS model_day ON model_usage(day,plugin);"""


class Budget:
    """One request per bound ledger. Unknown outcomes keep their full reservation."""

    def __init__(self, store, plugin, execution, role, alias, total, limit, account=None):
        self.account = account
        self.store = store
        self.plugin, self.execution, self.role, self.alias = plugin, execution, role, alias
        self.total, self.limit = total, limit
        self.key = None

    def reserve(self, estimate):
        if self.key or not 0 <= estimate or not math.isfinite(estimate):
            raise BudgetExceeded()
        day = (
            datetime.fromtimestamp(self.store.clock(), task_timezone("Asia/Shanghai"))
            .date()
            .isoformat()
        )
        amount = math.ceil(estimate * 1e9)
        con = self.store.con
        with con:
            con.execute("BEGIN IMMEDIATE")
            total, plugin = con.execute(
                "SELECT coalesce(sum(amount),0),coalesce(sum(CASE WHEN plugin=? THEN amount END),0) "
                "FROM model_usage WHERE day=?",
                (self.plugin, day),
            ).fetchone()
            if (
                total + amount > self.total * 1e9
                or plugin + amount > self.limit * 1e9
                or min(self.total, self.limit) <= 0
            ):
                raise BudgetExceeded()
            self.key = uuid4().hex
            con.execute(
                "INSERT INTO model_usage VALUES(?,?,?,?,?,?,?,'reserved',NULL,NULL)",
                (self.key, day, self.plugin, self.execution, self.role, self.alias, amount),
            )

    def settle(self, estimate, record):
        known = record.status == "ok" and (record.usage.input or record.usage.output)
        self.store.con.execute(
            "UPDATE model_usage SET amount=?,status=?,input_tokens=?,output_tokens=? WHERE id=?",
            (
                math.ceil((record.cost_cny if known else estimate) * 1e9),
                record.status if known else "uncertain",
                record.usage.input,
                record.usage.output,
                self.key,
            ),
        )

        if self.account is not None:
            # The account book is shared. UsageLedger's answer caps stay independent.
            record.task = f"automation:{self.plugin}:{self.role}:{self.execution}"
            try:
                self.account.append(record, source="serve", model_id=record.model_id)
            except Exception:
                self.store.con.execute(
                    "UPDATE model_usage SET status='book_failed' WHERE id=?", (self.key,)
                )


class BackgroundModel(LiveModel):
    def settings(self, *args, **kwargs):
        settings = super().settings(*args, **kwargs)
        if self.spec.protocol == "openai-compatible" and self.spec.model.lower().startswith(
            "deepseek-"
        ):
            settings.pop("openai_reasoning_effort", None)
            settings["extra_body"] = {"thinking": {"type": "disabled"}}
        return settings


class Roles:
    def __init__(self, pool, task, execution, check, bindings, limit, *, authorize=None):
        self.authorize = authorize
        self.pool, self.task, self.execution, self.check = pool, task, execution, check
        self.bindings, self.limit = bindings, limit

    async def structured(self, target, role, prompt, content, schema):
        raw = await self.generate(
            target,
            role,
            prompt + "\nReturn only JSON matching " + json.dumps(schema, ensure_ascii=False),
            content,
        )
        json.loads(raw)
        return raw

    async def decide(self, target, role, prompt, content):
        return await self._invoke(target, role, prompt, content, decision=True)

    async def generate(self, target, role, prompt, content):
        return await self._invoke(target, role, prompt, content, decision=False)

    async def _invoke(self, target, role, prompt, content, *, decision):
        if role not in self.bindings:
            raise PermissionError("unbound role")

        async def authorize():
            await self.check(target)
            if self.authorize:
                await self.authorize(target, role)

        async with self.pool.slot:
            await authorize()
            cfg = self.pool.settings()
            alias = self.bindings[role]
            spec = cfg.models[alias]
            budget = Budget(
                self.pool.store,
                self.task.plugin_id,
                self.execution.execution_id,
                role,
                alias,
                self.pool.total,
                self.limit,
                self.pool.account,
            )
            try:
                if decision:
                    return await self.pool.decisions.decide(
                        cfg, spec, prompt, content, budget, authorize
                    )
                if spec.model == MODEL:
                    raise ValueError("decision-only alias")
                credentials = load_model_credentials(cfg.credentials, spec)
                model = BackgroundModel(
                    spec,
                    lambda: build_pai_model(spec, credentials),
                    budget,
                    expected_output_tokens=512,
                )
                try:
                    result, _ = await model.generate("automation", prompt, [content], 8)
                    return result
                finally:
                    await model.aclose()
            except PermissionError:
                raise
            except (ModelCallError, BudgetExceeded, ValueError, OSError):
                raise ConnectionError("automation model unavailable") from None


class Pool:
    def __init__(self, store, settings, total, account=None, *, decision_adc=None):
        self.decisions = VertexDecisions(decision_adc or {})
        self.account = account
        self.store, self.settings, self.total = store, settings, total
        store.con.executescript(SCHEMA)
        store.con.execute("UPDATE model_usage SET status='uncertain' WHERE status='reserved'")
        self.slot = asyncio.Semaphore(1)

    def today(self):
        day = (
            datetime.fromtimestamp(self.store.clock(), task_timezone("Asia/Shanghai"))
            .date()
            .isoformat()
        )
        requests, amount, held = self.store.con.execute(
            "SELECT count(*),coalesce(sum(amount),0),"
            "coalesce(sum(CASE WHEN status != 'ok' THEN amount END),0) "
            "FROM model_usage WHERE day=?",
            (day,),
        ).fetchone()
        return {
            "requests": requests,
            "used_cny": amount / 1e9,
            "held_cny": held / 1e9,
            "cap_cny": self.total,
        }
