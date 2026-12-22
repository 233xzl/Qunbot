"""Synthetic, local-only tests of the automation write boundary."""

from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
import asyncio
import io

import pytest
from PIL import Image

from group_agent.admission import AccessPolicy, AccessSnapshot
from group_agent.automation import (
    AutomationHost,
    AutomationStore,
    DeliveryContent,
    AutomationConfigError,
)
from group_agent.automation.config import parse_automation
from group_agent.automation.delivery import Dispatch
from group_agent.automation.extensions import Extensions
from group_agent.automation.inference import Budget, Pool, Roles
from group_agent.automation.plugins import ScheduledMessagePlugin
from group_agent.config import ModelSpec
from group_agent.gateway import SendResult
from group_agent.live_send import LiveSender
from group_agent.models import BudgetExceeded, CallRecord, Usage
from group_agent.outbox import SendRateLimiter
from group_agent.received_groups import observe
from group_agent.store import Store


def settings(plugin="scheduled_message"):
    return parse_automation(
        {
            "enabled": True,
            "live_send": True,
            "plugins": {plugin: {"enabled": True}},
            "tasks": {
                "notice": {
                    "enabled": True,
                    "mode": "live",
                    "plugin": plugin,
                    "groups": ["g"],
                    "options": {"text": "hello"},
                    "trigger": {"kind": "interval", "every_seconds": 10},
                }
            },
        }
    )


class Channel:
    def __init__(self):
        self.frames = []
        self.before = lambda: None
        self.result = SendResult("sent", "42")

    async def send_group_msg(self, group, parts, *, before_write, timeout):
        self.before()
        if not await before_write():
            return SendResult("failed", None, "revoked")
        self.frames.append((group, parts))
        return self.result


@pytest.mark.parametrize(
    "case", ["sent", "timeout", "revoke", "stop", "expired", "restart", "gate", "unknown", "paused"]
)
async def test_lifecycle(tmp_path, case):
    now = [100]

    def clock():
        return now[0]

    channel = Channel()
    with (
        closing(Store()) as chat,
        closing(AutomationStore(tmp_path / "auto.db", clock=clock)) as db,
    ):
        observe(chat.con, "bot", "g", 100)
        sender = LiveSender(channel, chat, AccessPolicy(AccessSnapshot("bot", "owner")))
        assert not sender.permits_automation("missing", "hello")
        assert not sender.permits_automation("g", "QQ: 123456")
        busy = [True]
        rate = SendRateLimiter()
        dispatch = Dispatch(db, sender, rate, lambda: busy[0])
        host = AutomationHost(db, clock=clock, dispatch=dispatch)
        host.register_plugin(ScheduledMessagePlugin())
        config = settings()
        await host.start(replace(config, live_send=case != "gate"))
        await host.preview("notice")
        assert not dispatch.pending and db.preview_rows()[0]["state"] == "preview"
        now[0] += 10
        await host.run_due()
        await dispatch.drain()
        assert not channel.frames and not rate.account
        if case == "gate":
            assert not dispatch.pending
            await host.stop()
            return
        assert len(dispatch.pending) == 1
        busy[0] = False
        if case == "stop":
            channel.before = lambda: chat.con.execute(
                "UPDATE received_groups SET membership='left'"
            )
        if case == "revoke":
            host.restrict_context(replace(config, live_send=False), lambda _: True)
        if case == "timeout":
            channel.result = SendResult("uncertain", None, "timeout")
        if case == "expired":
            now[0] += 130
        if case == "paused":
            dispatch.cancel_waiting()
        if case in ("restart", "unknown"):
            if case == "unknown":
                db.con.execute("UPDATE dispatch SET claimed_at=111")
            await host.stop()
            with closing(AutomationStore(db.path, clock=clock)) as reopened:
                reopened.recover_interrupted()
                assert reopened.deliveries()[-1]["state"] == (
                    "uncertain" if case == "unknown" else "cancelled"
                )
            return
        await dispatch.drain()
        await dispatch.drain()
        assert len(channel.frames) == int(case in ("sent", "timeout"))
        assert db.deliveries()[-1]["state"] == {"sent": "sent", "timeout": "uncertain"}.get(
            case, "cancelled"
        )
        if case == "sent":
            assert db.con.execute("SELECT message_id FROM dispatch").fetchone()[0] == "42"
            assert channel.frames == [("g", [{"type": "text", "data": {"text": "hello"}}])]
        await host.stop()


async def test_proactive_send_shares_loop_clock_with_replies_and_owner_commands(tmp_path):
    wall = [1_800_000_000.0]
    loop = asyncio.get_running_loop()
    with closing(AutomationStore(tmp_path / "auto.db", clock=lambda: wall[0])) as db:
        channel = Channel()
        with closing(Store()) as chat:
            observe(chat.con, "bot", "g", wall[0])
            sender = LiveSender(channel, chat, AccessPolicy(AccessSnapshot("bot", "owner")))
            rate = SendRateLimiter()
            dispatch = Dispatch(db, sender, rate, lambda: False)
            host = AutomationHost(db, clock=lambda: wall[0], dispatch=dispatch)
            host.register_plugin(ScheduledMessagePlugin())
            await host.start(settings())
            try:
                wall[0] += 10
                await host.run_due()
                before = loop.time()
                await dispatch.drain()
                after = loop.time()
                assert len(channel.frames) == 1
                assert before <= rate.by_group["g"][0] <= after
                gap = rate.limits.group_min_interval_seconds
                reply = rate.reserve("g", after)
                assert before + gap <= reply <= after + gap
                assert rate.reserve("g", after) == reply + gap
                assert rate.reserve("other", after) == after
                # A wall-clock jump must not let a second push cut in front of a reply.
                wall[0] += 10
                await host.run_due()
                await dispatch.drain()
                assert dispatch.pending and len(channel.frames) == 1
                assert len(rate.by_group["g"]) == 3
            finally:
                await host.stop()


def test_image_contract():
    with pytest.raises(AutomationConfigError):
        DeliveryContent("image", "fallback", b"invalid")
    png = io.BytesIO()
    Image.new("RGB", (8, 8)).save(png, "PNG")
    assert DeliveryContent("image", "fallback", png.getvalue()).png


async def test_trust_and_package_lifecycle(tmp_path):
    root = tmp_path / "extensions" / "demo"
    package = root / "src" / "demo"
    package.mkdir(parents=True)
    (root / "plugin.toml").write_text(
        'id="demo"\nversion="1"\nsdk_major=1\nconfig_version=1\nentrypoint="create"'
    )
    (package / "__init__.py").write_text("""
from group_agent.automation.sdk import PluginManifest
class Plugin:
    manifest = PluginManifest("demo",version="1")
    async def start(self,ctx):
        self.ready=True
    async def stop(self):
        self.ready=False
    async def execute(self,ctx):
        pass
def create(ctx):
    return Plugin()
""")
    trusted = tmp_path / "trusted.toml"
    config = settings("demo")
    with closing(AutomationStore(tmp_path / "auto.db")) as db:
        host = AutomationHost(db)
        extensions = Extensions(host, lambda: SimpleNamespace(bot_id="bot"), False)
        assert not extensions.load(config) and not list(host.registry.manifests())
        trusted.write_text('[plugins.demo]\nversion="2"')
        assert extensions.load(config) == {"demo": "PermissionError"}
        assert not extensions.modules
        trusted.write_text('[plugins.demo]\nversion="1"')
        assert not extensions.load(config)
        await host.start(config)
        assert host.registry.get("demo").ready
        await host.stop()
        extensions.close()
        assert not host.registry.get("demo").ready


def test_reservation_limits_restart_and_midnight(tmp_path):
    now = [0]
    with closing(AutomationStore(tmp_path / "auto.db", clock=lambda: now[0])) as db:
        Pool(db, None, 1)

        def budget(name="demo"):
            return Budget(db, name, "job", "judge", "test", 1, 0.7)

        bound = budget()
        bound.reserve(0.6)
        with pytest.raises(BudgetExceeded):
            budget().reserve(0.2)
        with pytest.raises(BudgetExceeded):
            budget("other").reserve(0.5)
        bound.settle(0.6, CallRecord("job", "test", "text", usage=Usage(input=100), cost_cny=0.1))
        budget().reserve(0.5)
        Pool(db, None, 1)
        with pytest.raises(BudgetExceeded):
            budget().reserve(0.2)
        now[0] += 16 * 3600
        budget().reserve(0.7)


async def test_generate_role_through_mock_provider(tmp_path, monkeypatch):
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel
    from group_agent.automation import inference

    calls = []

    def respond(messages, info):
        calls.append(info.model_settings)
        return ModelResponse(parts=[TextPart('{"push":true}')])

    monkeypatch.setattr(inference, "build_pai_model", lambda *a: FunctionModel(respond))
    monkeypatch.setattr(inference, "load_model_credentials", lambda *a: None)
    spec = ModelSpec("test", "openai-compatible", "deepseek-flash", "", "", 3, 2, 8)
    cfg = SimpleNamespace(models={"test": spec}, credentials=None)
    with closing(AutomationStore(tmp_path / "auto.db")) as db:
        from unittest.mock import Mock

        account = Mock()
        pool = Pool(db, lambda: cfg, 1, account)

        async def check(_):
            pass

        roles = Roles(
            pool,
            settings().tasks["notice"],
            SimpleNamespace(execution_id="id"),
            check,
            {"judge": "test"},
            1,
        )
        with pytest.raises(PermissionError):
            await roles.generate("g", "unknown", "test", "test")
        assert await roles.structured("g", "judge", "test", "test", {}) == '{"push":true}'
        assert calls[0]["extra_body"]["thinking"]["type"] == "disabled"
        assert pool.today()["requests"] == 1
        account.append.assert_called_once()
        assert account.append.call_args.args[0].task == "automation:scheduled_message:judge:id"


async def test_running_service_two_groups(tmp_path):
    import asyncio
    from group_agent.automation.service import AutomationService

    channel = Channel()
    with closing(Store()) as chat:
        for group in ("g", "h"):
            observe(chat.con, "bot", group, 100)
        sender = LiveSender(channel, chat, AccessPolicy(AccessSnapshot("bot", "owner")))
        base = settings()
        task = base.tasks["notice"]
        config = replace(
            base,
            tasks={
                "notice": task,
                "other": replace(task, task_id="other", groups=("h",), options={"text": "second"}),
            },
        )
        service = AutomationService(
            config,
            tmp_path / "auto.db",
            SimpleNamespace(since=0, is_paused=lambda: False),
            asyncio.Event(),
            lambda _: None,
            sender=sender,
            rate=SendRateLimiter(),
        )
        await service.start()
        try:
            assert service.error is None
            await service.host.preview("notice")
            assert channel.frames == []
            service.store.con.execute("UPDATE tasks SET next_run_at=?", (service.store.clock(),))
            async with asyncio.timeout(4):
                while len(channel.frames) < 2:
                    await asyncio.sleep(0.05)
            assert {g for g, _ in channel.frames} == {"g", "h"}
            assert [row["state"] for row in service.store.deliveries()] == [
                "preview",
                "sent",
                "sent",
            ]
            service.set_paused(True)
            assert not service.allowed()
        finally:
            await service.aclose()
        with closing(AutomationStore(tmp_path / "auto.db")) as db:
            assert db.paused()
            assert len(db.deliveries()) == 3
