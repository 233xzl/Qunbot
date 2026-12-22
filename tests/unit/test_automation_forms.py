"""Synthetic plugins exercise the manifest, admin and runtime contract together."""

import asyncio
from contextlib import closing
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
import pytest

from group_agent.admin.automation import automation_router
from group_agent.admin.cli import initialize
from group_agent.admin.server import create_app
from group_agent.automation.config import parse_automation
from group_agent.automation.delivery import Dispatch
from group_agent.automation.extensions import Extensions
from group_agent.automation.forms import Form, catalog
from group_agent.automation.host import AutomationHost
from group_agent.automation.models import DeliveryContent
from group_agent.automation.store import AutomationStore
from group_agent.config import ConfigError

BASE = """
version = "1"
entrypoint = "create"
config_version = 1
sdk_major = 1
"""

SIMPLE = """
[ui]
version = 1
title = "公告"
[ui.task.message]
title = "内容"
type = "string"
widget = "textarea"
required = true
maxLength = 40
[ui.task.color]
title = "颜色"
type = "string"
enum = ["红", "蓝"]
default = "蓝"
"""

GROUPED = """
capabilities = ["groups.read","models"]
roles = ["score"]
[ui]
version = 1
title = "分群示例"
summary_only = true
model_role = "score"
discriminator = "weight"
enabled_field = "active"
[ui.group.active]
type = "boolean"
title = "启用此群"
default = true
[ui.group.weight]
title = "权重"
type = "number"
exclusiveMinimum = 0
maximum = 1
default = 0.55
required = true
summary = true
[ui.group.tags]
type = "array"
title = "标签"
widget = "tags"
[ui.metrics]
total = "检查数"
[ui.columns]
title = "条目"
"""

TRUST = """
daily_cny=2
[[summary_only]]
bot="bot"
group="a"
purpose="sample:work"
[plugins.simple]
version="1"
[plugins.sample]
version="1"
capabilities=["groups.read","models"]
roles={score="alias"}
model_groups=["a"]
daily_cny=1
"""

RUNTIME = """
from group_agent.automation.models import PluginManifest

class Sample:
    manifest=PluginManifest("sample","1",1,("groups.read","models"))
    async def start(self,ctx): pass
    async def stop(self): pass
    async def execute(self,ctx):
        self.last = ctx
    def dashboard(self,task,target,since,limit):
        assert task == "work" and target in ("a","b") and limit==20
        return dict(metrics=dict(total=30,hidden="private"),
                    rows=[dict(title=target,extra="private")]*30)

def create(install):
    return Sample()
"""


def install(root):
    for key, spec in (("simple", SIMPLE), ("sample", GROUPED)):
        package = root / "extensions" / key
        entry = package / "src" / key
        entry.mkdir(parents=True)
        (package / "plugin.toml").write_text(f'id="{key}"\n' + BASE + spec, encoding="utf8")
        (entry / "__init__.py").write_text(
            RUNTIME if key == "sample" else "raise RuntimeError('static only')", encoding="utf8"
        )
    (root / "trusted.toml").write_text(TRUST, encoding="utf8")


def test_catalog_and_validation(tmp_path):
    install(tmp_path)
    forms = catalog(tmp_path)
    assert forms["simple"].task["color"].default == "蓝"
    form = forms["sample"]
    task = dict(groups=["a", "b"], context_groups=["a"], options={"groups": {"a": {"weight": 0.9}}})
    with pytest.raises(ConfigError, match="权重"):
        form.validate_task("work", task)
    task["options"]["groups"]["b"] = dict(weight=True)
    with pytest.raises(ConfigError, match="权重"):
        form.validate_task("work", task)
    task["options"]["groups"]["b"] = dict(weight=0.6)
    with pytest.raises(ConfigError, match="背景授权"):
        form.validate_task("work", task)
    task["options"]["groups"]["b"]["active"] = False
    form.validate_task("work", task)
    task["options"] = {}
    form.validate_task("work", task)
    for change in (
        dict(script="<script>"),
        dict(version=2),
        dict(group=dict(a=dict(type="integer", title="个数", maximum=5, default=7))),
    ):
        with pytest.raises(ValueError):
            Form.model_validate({"title": "Test", "version": 1, **change})
    path = tmp_path / "extensions/sample/plugin.toml"
    data = path.read_text(encoding="utf8")
    for bad in (
        data.replace('version = "1"', 'version = "2"'),
        data.replace('model_role = "score"', 'model_role = "other"'),
    ):
        path.write_text(bad, encoding="utf8")
        assert catalog(tmp_path)["sample"] is None
    path.write_text(data.split("[ui]")[0], encoding="utf8")
    assert "sample" not in catalog(tmp_path)


def test_static_admin_forms_and_publication(tmp_path):
    key = initialize(tmp_path)
    root = tmp_path / "demo/automation"
    install(root)
    app = create_app(tmp_path, demo=True, allowed_hosts={"testserver"})
    with TestClient(app, headers={"X-Qunbot-Request": "1"}) as client:
        client.post("/api/login", json={"key": key}).raise_for_status()
        cfg = client.get("/api/config").json()
        assert set(cfg["automation_forms"]) == {"simple", "sample"}
        assert "alias" not in str(cfg["automation_forms"])
        task = dict(
            plugin="simple",
            groups=["DEMO"],
            enabled=True,
            trigger=dict(kind="daily", at="08:00"),
            options=dict(message="x" * 41),
        )
        cfg["data"]["automation"] = dict(
            enabled=True, plugins={"simple": dict(enabled=True)}, tasks={"work": task}
        )
        draft = dict(data=cfg["data"], prompts=cfg["prompts"], expected=cfg["draft_revision"])
        assert client.post("/api/config/draft", json=draft).status_code == 400
        task["options"] = dict(message="示例", extra=42)
        saved = client.post("/api/config/draft", json=draft)
        saved.raise_for_status()
        apply = dict(
            draft_revision=saved.json()["draft_revision"], expected=cfg["published_revision"]
        )
        path = root / "extensions/simple/plugin.toml"
        old = path.read_text(encoding="utf8")
        path.write_text(old.replace("maxLength = 40", "maxLength = 1"), encoding="utf8")
        assert client.post("/api/config/apply", json=apply).status_code == 400
        path.write_text(old, encoding="utf8")
        client.post("/api/config/apply", json=apply).raise_for_status()
        assert (
            client.get("/api/config").json()["data"]["automation"]["tasks"]["work"]["options"][
                "extra"
            ]
            == 42
        )
        assert client.get("/api/automation/tasks/work/panel?group=DEMO").status_code == 400
        assert not (root / "automation.sqlite3").exists()


class Source:
    bot_id = "bot"
    blocked = False

    def allow_summaries(self, rows):
        self.rows = rows

    async def check_policy(self, scope):
        if self.blocked:
            raise PermissionError

    async def read(self, scope, now):
        await self.check_policy(scope)
        return None


async def test_group_grants_survive_restart_and_revocation(tmp_path):
    install(tmp_path)
    task = dict(
        plugin="sample",
        groups=["a", "b"],
        context_groups=["a", "b"],
        enabled=True,
        trigger=dict(kind="interval", every_seconds=60),
        options=dict(groups={g: dict(active=True, weight=0.5) for g in "ab"}),
    )
    settings = parse_automation(
        dict(enabled=True, plugins={"sample": dict(enabled=True)}, tasks={"work": task})
    )
    cfg = SimpleNamespace(
        bot_id="bot", models={"alias": SimpleNamespace(protocol="openai-compatible")}
    )
    work = settings.tasks["work"]
    now = 1000
    for restart in (False, True):
        with closing(AutomationStore(tmp_path / "auto.db", clock=lambda: now)) as store:
            source = Source()
            host = AutomationHost(store, group_source=source, clock=lambda: now)
            ext = Extensions(host, lambda: cfg, True)
            assert ext.load(settings) == {}
            await host.start(settings)
            try:
                plugin = host.registry.get("sample")
                access = ext.access
                await host.preview("work")
                if restart:
                    assert plugin.last.targets == ("b",)
                    assert {s["group"] for s in source.rows} == {"b"}
                    ext.bindings["sample"][0]["score"] = "changed"
                    assert access.stamp(work, "b") is None
                    continue
                assert plugin.last.targets == ("a",)
                service = SimpleNamespace(
                    host=host,
                    settings=settings,
                    extensions=ext,
                    store=store,
                    error=None,
                    allowed=lambda: True,
                )
                ctl = SimpleNamespace(
                    lock=asyncio.Lock(),
                    state="running",
                    options={},
                    settings=SimpleNamespace(automation=settings),
                    session=SimpleNamespace(automation=service),
                )
                app = FastAPI()
                app.include_router(automation_router(ctl))
                data = dict(revision=0, summary=True, model=True, alias="alias")
                source.blocked = True
                with pytest.raises(ConfigError):
                    await access.change(work, "b", **data)
                source.blocked = False
                now += 10
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test/api/automation/"
                ) as client:
                    issues = (await client.get("tasks")).json()[0]["access_issues"]
                    assert not issues["a"] and len(issues["b"]) == 2
                    url = "tasks/work/"
                    result = await client.post(
                        url + "access", json=dict(plugin="sample", group="b", **data)
                    )
                    assert result.json()["revision"] == 1
                    report = (await client.get(url + "panel?group=b")).json()
                    assert "没有可用的群简介" in report["problems"]
                    assert report["report"]["metrics"] == {"检查数": 30}
                    assert report["report"]["rows"] == [["b"]] * 20 and "private" not in str(report)
                    with pytest.raises(ConfigError):
                        await client.get(url + "panel?group=c")
                for target in ("b", "c"):
                    with pytest.raises(ConfigError):
                        await access.change(work, target, **data)
                assert access.model_allowed(work, "b", "score", ())
                assert not access.model_allowed(work, "b", "other", ())
                await host.preview("work")
                assert plugin.last.targets == ("a", "b")
                assert plugin.last.target_since == {"a": 1000, "b": 1010}
                stamp = access.stamp(work, "a")
                source.blocked = True
                await access.change(
                    work, "a", revision=0, summary=False, model=False, alias="alias"
                )
                assert stamp and access.stamp(work, "a") is None
                assert not access.model_allowed(work, "a", "score", ("a",))
                await host.preview("work")
                assert plugin.last.targets == ("b",)
            finally:
                await host.stop()
                ext.close()


async def test_regrant_does_not_revive_waiting_delivery(tmp_path):
    install(tmp_path)
    task = dict(
        plugin="sample",
        groups=["a"],
        context_groups=["a"],
        enabled=True,
        mode="live",
        trigger=dict(kind="interval", every_seconds=60),
        options=dict(groups=dict(a=dict(active=True, weight=0.5))),
    )
    settings = parse_automation(
        dict(
            enabled=True,
            live_send=True,
            plugins={"sample": dict(enabled=True)},
            tasks={"work": task},
        )
    )
    cfg = SimpleNamespace(
        bot_id="bot", models={"alias": SimpleNamespace(protocol="openai-compatible")}
    )
    now = 1000
    with closing(AutomationStore(tmp_path / "auto.db", clock=lambda: now)) as store:
        dispatch = Dispatch(
            store,
            SimpleNamespace(permits_automation=lambda *_: True),
            SimpleNamespace(reserve=lambda *a, **k: 0),
            lambda: False,
        )
        host = AutomationHost(store, group_source=Source(), clock=lambda: now, dispatch=dispatch)
        ext = Extensions(host, lambda: cfg, True)
        assert not ext.load(settings)
        await host.start(settings)
        try:

            async def execute(ctx):
                await ctx.delivery.submit(
                    target="a", content=DeliveryContent("text", "sample"), dedup_key="one"
                )

            host.registry.get("sample").execute = execute
            now += 60
            await host.run_due()
            assert len(dispatch.pending) == 1
            for rev, allowed in enumerate((False, True)):
                await ext.access.change(
                    settings.tasks["work"],
                    "a",
                    revision=rev,
                    summary=allowed,
                    model=allowed,
                    alias="alias",
                )
            await dispatch.drain()
            assert store.deliveries()[0]["state"] == "cancelled"
        finally:
            await host.stop()
            ext.close()
