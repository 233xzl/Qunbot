"""A7 trusted plugin API, from temporary chat databases to preview only."""

import asyncio
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from group_agent.automation import AutomationHost, AutomationStore
from group_agent.automation.groups import ArchiveGroupSource
from group_agent.automation.config import AutomationSettings, PluginSettings
from group_agent.automation.sdk import (
    AutomationConfigError,
    DeliveryContent,
    GroupSnapshotV2,
    PluginManifest,
    TaskSpec,
    TriggerSpec,
)
from group_agent.config import Collection, ConfigError, Settings
from group_agent.config_service import ConfigService, load_bundle
from group_agent.contracts import Message
from group_agent.group_review import GroupReview
from group_agent.group_snapshot import SnapshotScope
from group_agent.group_topics import TopicIndex
from group_agent.memory import MemoryStore
from group_agent.memory_evidence import ArchiveEvidence
from group_agent.store import Store
from group_agent.runtime import RuntimeController
from test_automation import Clock
from test_group_review import enabled, seed
from test_memory_evidence import NOW


class Reader:
    manifest = PluginManifest("reader", capabilities=("groups.read",))

    async def start(self, ctx):
        self.calls = []
        self.before_submit = lambda: None

    async def stop(self):
        pass

    async def execute(self, ctx):
        self.ctx = ctx
        value = await ctx.groups.get_context("G1")
        self.calls.append(value)
        if value:
            self.before_submit()
            await ctx.delivery.submit(
                target="G1",
                content=DeliveryContent("text", "preview"),
                dedup_key=ctx.execution.trigger_key,
            )


class Lab:
    def __init__(self, tmp_path, chat, memory, records):
        self.clock = Clock(NOW)
        self.cfg = enabled(Settings())
        self.store = chat
        chat.archive_policy = lambda *_: True
        chat.con.create_function("unixepoch", 1, lambda _: self.clock())
        self.memory = memory
        self.records = records
        self.path = tmp_path / "chat.sqlite3"
        self.index = ArchiveEvidence(chat.con, lambda: self.cfg, "G1")
        self.review = GroupReview(memory, self.index)
        self.source = ArchiveGroupSource(self.path, memory, lambda: self.cfg)
        self.paused = False
        self.host = AutomationHost(
            records, clock=self.clock, group_source=self.source, allowed=lambda: not self.paused
        )
        self.plugin = Reader()
        self.host.register_plugin(self.plugin)
        self.task = TaskSpec(
            "read",
            "reader",
            ("G1", "G2"),
            TriggerSpec(kind="interval", every_seconds=60),
            context_groups=("G1",),
        )
        self.host.add_task(self.task)

    def burst(self):
        for i in range(3):
            msg = Message(
                "BOT",
                "G1",
                f"live{i}",
                f"person{i}",
                ({"type": "text", "data": {"text": f"Gemini 模型 {i}"}},),
            )
            self.store.ingest(msg, NOW, NOW)

    def prepare(self):
        TopicIndex(self.index).prepare(NOW)
        self.burst()

    async def preview(self):
        ident = await self.host.preview("read")
        return next(r for r in self.records.executions() if r["execution_id"] == ident)


@pytest.fixture
async def lab(tmp_path):
    with (
        closing(Store(tmp_path / "chat.sqlite3")) as chat,
        closing(MemoryStore(tmp_path / "memory.sqlite3")) as memory,
        closing(AutomationStore(tmp_path / "automation.sqlite3")) as records,
    ):
        env = Lab(tmp_path, chat, memory, records)
        await env.host.start()
        try:
            yield env
        finally:
            await env.host.stop()


async def test_grant_policy_checks_membership_without_reading_content(lab):
    scope=SnapshotScope("BOT","G1","reader:read")
    with pytest.raises(PermissionError):
        await lab.source.check_policy(scope)
    lab.burst()
    await lab.source.check_policy(scope)
    with pytest.raises(PermissionError):
        await lab.source.check_policy(SnapshotScope("BOT","G2","reader:read"))


async def test_empty_authorized_group_no_implicit_index(lab):
    lab.burst()
    assert (await lab.preview())["status"] == "succeeded"
    assert lab.plugin.calls == [None] and not lab.records.deliveries()
    assert not lab.store.con.execute(
        "SELECT 1 FROM sqlite_master WHERE name='archive_evidence'"
    ).fetchone()


async def test_explicit_single_profile_scope(lab, tmp_path):
    lab.prepare()
    lab.memory.upsert_group_profile("G1", summary="工具", manual_notes="秘密", source="manual")
    grant = dict(bot="BOT", group="G1", purpose="reader:read")
    lab.source.allow_summaries([grant])
    await lab.preview()
    snap = lab.plugin.calls[-1]
    assert snap.group_summary == "工具"
    assert not snap.dynamic_topics and not snap.long_term_topics
    assert "秘密" not in snap.model_dump_json()
    other = await lab.source.read(SnapshotScope("BOT", "G1", "another:task"), NOW)
    assert not other.value.group_summary
    lab.memory.upsert_group_profile("G1", summary="新版", source="manual")
    await lab.preview()
    assert lab.plugin.calls[-1].group_summary == "新版"
    seed(lab.store.con, "BOT", NOW)
    sample = lab.review.prepare(NOW, tmp_path)
    ident = lab.review.propose(sample, NOW)
    lab.review.decide(ident, "approve", NOW, "已审核")
    await lab.preview()
    assert lab.plugin.calls[-1] is None
    lab.review.decide(ident, "share", NOW)
    await lab.preview()
    assert lab.plugin.calls[-1].group_summary == "已审核"
    lab.review.decide(ident, "unshare", NOW)
    await lab.preview()
    assert lab.plugin.calls[-1] is None


async def test_shared_summary_version_and_privacy(lab, tmp_path):
    seed(lab.store.con, "BOT", NOW)
    lab.burst()
    lab.memory.upsert_group_profile("G1", manual_notes="内部备注", source="manual")
    lab.memory.upsert_member_profile("G1", "person1", summary="私有档案")
    sample = lab.review.prepare(NOW, tmp_path)
    original = lab.review.propose(sample, NOW)
    lab.review.decide(original, "approve", NOW, "已确认的群级简介")
    await lab.preview()
    assert lab.plugin.calls == [None]
    lab.review.decide(original, "share", NOW)
    assert (await lab.preview())["status"] == "succeeded"
    snap = lab.plugin.calls[-1]
    assert isinstance(snap, GroupSnapshotV2)
    assert snap.group_summary == "已确认的群级简介"
    assert not snap.dynamic_topics
    for private in (
        "内部备注",
        "私有档案",
        "person",
        "私有昵称",
        "代码调试",
        "message_id",
        "BOT",
        "G1",
    ):
        assert private not in snap.model_dump_json()
    lab.review.decide(original, "unshare", NOW)
    await lab.preview()
    assert lab.plugin.calls[-1] is None
    lab.review.decide(original, "share", NOW)
    second = lab.review.propose(replace(sample, items=sample.items[:90]), NOW)
    lab.review.decide(second, "approve", NOW, "另一版本")
    await lab.preview()
    assert lab.plugin.calls[-1] is None
    lab.review.decide(second, "share", NOW)
    lab.plugin.before_submit = lambda: lab.review.decide(second, "unshare", NOW)
    assert (await lab.preview())["error"] == "PermissionError"
    assert len(lab.records.deliveries()) == 1


async def test_preview_and_scheduled_read_never_reuse_stale_results(lab):
    lab.prepare()
    lab.plugin.before_submit = lambda: lab.clock.advance(1)
    assert (await lab.preview())["status"] == "succeeded"
    assert lab.plugin.calls[-1].dynamic_topics[0].strength == 1
    lab.clock.advance(59)
    assert await lab.host.run_due() == 1
    assert lab.plugin.calls[-1].dynamic_topics[0].strength < 1
    assert len(lab.records.deliveries()) == 2
    with pytest.raises(AutomationConfigError):
        await lab.plugin.ctx.groups.get_context("G1")
    lab.plugin.before_submit = lambda: lab.store.revoke("BOT", "G1", "live0", "person0")
    assert (await lab.preview())["error"] == "PermissionError"
    assert len(lab.records.deliveries()) == 2
    lab.plugin.before_submit = lambda: lab.clock.advance(301)
    assert (await lab.preview())["error"] == "PermissionError"
    assert len(lab.records.deliveries()) == 2


@pytest.mark.parametrize(
    "change",
    [
        "capability",
        "grant",
        "blocked",
        "collection",
        "archive",
        "memory",
        "left",
        "disabled",
        "bot",
        "unconfirmed",
    ],
)
async def test_denied_reads_never_reach_plugin(lab, change):
    lab.prepare()
    if change == "grant":
        lab.host.add_task(replace(lab.task, context_groups=()))
    elif change == "capability":
        lab.plugin.manifest = PluginManifest("reader")
    elif change == "blocked":
        lab.cfg = replace(lab.cfg, blocked_groups=frozenset({"G1"}))
    elif change == "collection":
        lab.cfg = replace(lab.cfg, collection=Collection(disabled_groups=frozenset({"G1"})))
    elif change == "bot":
        lab.cfg = replace(lab.cfg, bot_id="OTHER")
    elif change in ("archive", "memory"):
        lab.cfg = replace(lab.cfg, **{change: replace(getattr(lab.cfg, change), enabled=False)})
    else:
        with lab.store.con:
            lab.store.con.execute(
                "UPDATE received_groups SET enabled=?,membership=?",
                (
                    int(change != "disabled"),
                    "pending"
                    if change == "unconfirmed"
                    else "left"
                    if change == "left"
                    else "present",
                ),
            )
    assert (await lab.preview())["error"] == "PermissionError"
    assert not lab.plugin.calls and not lab.records.deliveries()


async def test_scope_and_execution_ownership(lab):
    lab.prepare()

    async def execute(ctx):
        with pytest.raises(PermissionError):
            await ctx.groups.get_context("G2")
        with pytest.raises(AutomationConfigError):
            await ctx.groups.get_context("other")
        with pytest.raises(AutomationConfigError):
            await asyncio.create_task(ctx.groups.get_context("G1"))
        with pytest.raises(TypeError):
            await ctx.groups.get_context("G1", at=NOW)
        assert (await ctx.groups.get_context("G1")).dynamic_topics
        lab.paused = True
        with pytest.raises(AutomationConfigError):
            await ctx.groups.get_context("G1")

    lab.plugin.execute = execute
    assert (await lab.preview())["status"] == "succeeded"


async def test_pending_maintenance_only_restricts_access(lab):
    lab.prepare()
    initial = AutomationSettings(
        enabled=True, plugins={"reader": PluginSettings(True)}, tasks={"read": lab.task}
    )
    controller = RuntimeController(replace(lab.cfg, automation=initial))
    controller.session = SimpleNamespace(automation=SimpleNamespace(host=lab.host))

    def pending(groups):
        return replace(
            lab.cfg,
            automation=replace(initial, tasks={"read": replace(lab.task, context_groups=groups)}),
        )

    result = await controller.apply_config(pending(("G1", "G2")))
    assert result["state"] == "pending_maintenance"
    assert lab.host.context_groups("read") == ("G1",)
    original = lab.source.read

    async def revoke(scope, at):
        result = await original(scope, at)
        await controller.apply_config(pending(()))
        return result

    lab.source.read = revoke
    assert (await lab.preview())["error"] == "PermissionError"
    assert not lab.plugin.calls
    assert lab.host.context_groups("read") == ()
    await controller.apply_config(pending(("G1", "G2")))
    assert lab.host.context_groups("read") == ()


async def test_check_scope_and_recheck_after_await(lab):
    lab.prepare()
    original = lab.source.read

    async def changed(scope, at):
        assert scope == SnapshotScope("BOT", "G1", "reader:read")
        return replace(await original(scope, at), scope=replace(scope, purpose="other"))

    lab.source.read = changed
    assert (await lab.preview())["error"] == "PermissionError"

    async def revoked(scope, at):
        result = await original(scope, at)
        lab.records.disable_task("read")
        return result

    lab.source.read = revoked
    assert (await lab.preview())["error"] == "PermissionError"
    assert lab.plugin.calls == []


async def test_published_grants_redacted_and_not_recovered_from_sqlite(lab, tmp_path):
    config = ConfigService(tmp_path / "config")
    data = {
        "schema_version": 1,
        "automation": {
            "enabled": True,
            "plugins": {"reader": {"enabled": True}},
            "tasks": {
                "read": {
                    "enabled": True,
                    "plugin": "reader",
                    "groups": ["G1", "G2"],
                    "context_groups": ["G1"],
                    "trigger": {"kind": "interval", "every_seconds": 60},
                }
            },
        },
    }
    draft = config.save_draft(data)
    assert config.diff(draft.path)["automation.tasks.read.context_groups"]["after"] == "[redacted]"
    config.publish(draft.path, None)
    settings = load_bundle(config.root).settings
    lab.prepare()
    await lab.host.stop()
    await lab.host.start(settings.automation)
    assert (await lab.preview())["status"] == "succeeded"
    assert lab.plugin.calls[-1].dynamic_topics
    await lab.host.stop()
    host = AutomationHost(lab.records, clock=lab.clock, group_source=lab.source)
    host.register_plugin(Reader())
    await host.start()
    try:
        key = await host.preview("read")
        assert (
            next(r for r in lab.records.executions() if r["execution_id"] == key)["error"]
            == "PermissionError"
        )
    finally:
        await host.stop()
    for groups in (["other"], ["G1", "G1"], "G1", None):
        data["automation"]["tasks"]["read"]["context_groups"] = groups
        with pytest.raises(ConfigError):
            config.save_draft(data)
