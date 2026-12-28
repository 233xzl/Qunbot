"""Offline regressions for old configuration snapshots and answer tool visibility."""

from contextlib import closing
from dataclasses import replace
import json
import sqlite3
import tomllib

from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
import pytest
import tomli_w

from group_agent.admin.cli import initialize
from group_agent.admin.server import create_app
from group_agent.config import ArchiveSpec, ConfigError, MemorySpec, SessionSpec, load_settings
from group_agent.config_service import ConfigService, build_bundle, load_bundle
from group_agent.live_agent import LiveAgent
from group_agent.memory import MemoryStore
from group_agent.persona import prompt_options
from test_archive import seeded, tools
from test_live_replay import USAGE, decision_model, live_config
from test_orchestrator import BASE, Harness, ev
from test_session import QUICK, prompt_text, session_detail


def old_version(instance, *, enabled=True):
    source = instance / "settings.toml"
    source.write_text("schema_version = 1\n", encoding="utf-8")
    key = initialize(instance, source)
    service = ConfigService(instance / "config-history")
    path = service.active_path()
    data = tomllib.loads(path.read_text("utf-8"))
    data["memory"] = {"enabled": enabled}
    path.write_text(tomli_w.dumps(data), encoding="utf-8")
    # An unmanaged file in the original directory still resolves the pre-fix default.
    legacy = build_bundle(data, path.with_name("unmanaged.toml"))
    record = dict(service.status(), digest=legacy.revision)
    for dest in (service.root / "active.json", path.parent / "revision.json"):
        dest.write_text(json.dumps(record), encoding="utf-8")
    return key, service, legacy.settings.memory.db_path


@pytest.mark.parametrize("enabled", [False, True])
def test_implicit_memory_path_survives_publish_and_rollback(tmp_path, enabled):
    _, service, old = old_version(tmp_path, enabled=enabled)
    target = tmp_path / MemorySpec().db_path
    assert old == service.active_path().parent / MemorySpec().db_path
    with closing(MemoryStore(old)):
        pass
    first = service.status()
    assert load_settings(service.root).memory.db_path == target
    assert load_settings(service.active_path()).memory.db_path == target
    assert not target.exists()
    preview = prompt_options(load_settings(service.root), preview=True)["answer"]
    assert ("search_group_memory" in preview) == enabled
    assert "grep_group_history" not in preview
    override = tmp_path / "custom.sqlite3"
    assert (
        load_bundle(service.root, {"memory.db_path": str(override)}).settings.memory.db_path
        == override
    )
    second = service.publish(service.active_path(), first["revision"])
    service.rollback(first["revision"], second["revision"])
    assert load_settings(service.root).memory.db_path == target
    assert load_bundle(service.active_path()).data["memory"]["db_path"] == str(target)
    path = service.version_path(first["revision"])
    assert "db_path" not in tomllib.loads(path.read_text("utf-8"))["memory"]


def test_old_memory_blocks_empty_switch_until_verified_backup(tmp_path):
    key, service, old = old_version(tmp_path)
    target = tmp_path / MemorySpec().db_path
    backup = tmp_path / "backup.sqlite3"
    first = service.status()
    with closing(MemoryStore(old)) as store:
        store.upsert_group_profile("G1", summary="旧画像", manual_notes="手写", locked=True)
        # Includes committed WAL data while the original connection is still open.
        with pytest.raises(ConfigError, match="旧库有数据"):
            load_settings(service.root)
        assert not target.exists()
        with closing(sqlite3.connect(backup)) as dest:
            store.con.backup(dest)
            assert dest.execute("PRAGMA quick_check").fetchone() == ("ok",)
    target.parent.mkdir(parents=True)
    with closing(sqlite3.connect(backup)) as src, closing(sqlite3.connect(target)) as dest:
        src.backup(dest)
    with pytest.raises(ConfigError, match="目标库已存在"):
        service.publish(service.active_path(), first["revision"])
    assert service.status() == first
    old.parent.rename(tmp_path / "retired-memory")
    app = create_app(tmp_path, allowed_hosts={"testserver"}, controller_options={"offline": True})
    assert app.state.controller.settings.memory.db_path == target
    with TestClient(app) as client:
        assert client.post(
            "/api/login", json={"key": key}, headers={"X-Qunbot-Request": "1"}
        ).is_success
        assert client.get("/api/memory/G1").json()["profile"]["manual_notes"] == "手写"
    service.rollback(first["revision"], first["revision"])
    with closing(MemoryStore(load_settings(service.root).memory.db_path)) as store:
        assert store.get_group_profile("G1")["locked"]
    assert backup.is_file()


def test_earlier_memory_conflict_and_explicit_path(tmp_path):
    _, service, old = old_version(tmp_path)
    earlier = service.version_path("a" * 32).parent / MemorySpec().db_path
    with closing(MemoryStore(earlier)) as store:
        store.upsert_group_profile("G1", manual_notes="人工备注")
    target = tmp_path / MemorySpec().db_path
    with closing(MemoryStore(target)) as store:
        store.upsert_group_profile("G1", manual_notes="保留")
    with pytest.raises(ConfigError, match="a" * 32):
        load_settings(service.root)
    assert not old.exists()
    with closing(MemoryStore(target)) as store:
        assert store.get_group_profile("G1")["manual_notes"] == "保留"
    path = service.active_path()
    data = tomllib.loads(path.read_text("utf-8"))
    data["memory"]["db_path"] = "custom.sqlite3"
    assert build_bundle(data, path).settings.memory.db_path == path.parent / "custom.sqlite3"
    earlier.write_bytes(b"unreadable file" * 20)
    with pytest.raises(ConfigError, match="无法核验"):
        load_settings(service.root)


def test_implicit_path_rejects_orphaned_target_wal(tmp_path):
    _, service, _ = old_version(tmp_path)
    target = tmp_path / MemorySpec().db_path
    target.parent.mkdir(parents=True)
    target.with_name(target.name + "-wal").write_bytes(b"unresolved")
    with pytest.raises(ConfigError, match="WAL"):
        load_settings(service.root)
    assert not target.exists()


def test_managed_draft_and_standalone_paths(tmp_path):
    service = ConfigService(tmp_path / "config-history")
    draft = service.save_draft({"schema_version": 1})
    assert draft.settings.memory.db_path == tmp_path / MemorySpec().db_path
    base = tmp_path / "standalone"
    path = base / "settings.toml"
    assert (
        build_bundle({"schema_version": 1}, path).settings.memory.db_path
        == base / MemorySpec().db_path
    )
    assert build_bundle({}, path).settings.memory.db_path == tmp_path / MemorySpec().db_path


GREP = "grep_group_history"
READ = "read_group_history"
MEM = "search_group_memory"
PROFILE = "get_member_profile"
UPDATE = "update_member_profile"
TOOLS = {GREP, READ, MEM, PROFILE, UPDATE, "web_search", "read_url", "read_images"}


async def capture(
    tmp_path, archive, memory, *, profile=None, daily=0, loop=True, stop=False, web=False
):
    h = Harness(limits=QUICK, daily=daily)
    h.orch.clock = h.intake.clock = h.usage.clock = lambda: BASE
    settings = replace(
        h.settings,
        session=SessionSpec(enabled=True),
        archive=archive,
        memory=memory,
        group_profiles={"G1": profile} if profile else {},
    )
    h.orch._base_settings = settings
    calls = []

    async def answer(messages, info):
        names = {tool.name for tool in info.function_tools}
        calls.append((info.instructions, names, prompt_text(messages[-1])))
        return ModelResponse(parts=[TextPart("收到")], usage=USAGE)

    with closing(MemoryStore()) as store:
        store.upsert_group_profile("G1", summary="专属群画像")
        cfg = live_config(
            tmp_path,
            lambda: FunctionModel(answer),
            lambda: decision_model(),
            decision_mode="lightweight",
            answer_tools=loop,
            memory=store,
            web_client=object() if web else None,
            prompt_text=prompt_options(settings),
        )
        cfg.knowledge = None
        h.orch.agent = LiveAgent(h.orch, cfg)
        try:
            for mid in ["q1", "q2", "q3"] if stop else ["q1"]:
                if mid == "q3":
                    h.access.update(collection_off_groups={"G1"})
                h.feed(ev(mid, text="测试提问" + mid, t=BASE))
                await h.settle()
                assert h.runs()[mid]["state"] == "succeeded"
            if stop:
                ids = [session_detail(h, mid)["id"] for mid in ("q1", "q2", "q3")]
                assert ids[0] == ids[1] != ids[2]
            return calls
        finally:
            await h.orch.aclose()
            h.store.close()


@pytest.mark.parametrize(
    "archive,memory,options,expected",
    [
        (ArchiveSpec(), MemorySpec(), {}, set()),
        (ArchiveSpec(True), MemorySpec(), {}, {GREP, READ}),
        (ArchiveSpec(), MemorySpec(True), {}, {MEM}),
        (ArchiveSpec(True), MemorySpec(True), {}, {GREP, READ, MEM}),
        (ArchiveSpec(True, reads=0), MemorySpec(True, searches=0), {}, {GREP}),
        (ArchiveSpec(True, searches=0), MemorySpec(), {}, set()),
        (ArchiveSpec(True), MemorySpec(True), {"daily": 2.5}, set()),
        (ArchiveSpec(True), MemorySpec(True), {"loop": False}, set()),
        (
            ArchiveSpec(True),
            MemorySpec(),
            {
                "profile": {
                    "enabled": True,
                    "archive": {"enabled": False},
                    "memory": {"enabled": True},
                }
            },
            {MEM},
        ),
    ],
)
async def test_answer_instructions_match_registered_tools(
    tmp_path, archive, memory, options, expected
):
    [(system, names, user)] = await capture(tmp_path, archive, memory, **options)
    assert names & {GREP, READ, MEM} == expected
    assert (PROFILE in names) == (MEM in expected)
    assert (UPDATE in names) == (MEM in expected)
    if UPDATE in names:
        assert "从互动中自然形成印象" in system and "本轮可更新成员" in user
    assert {name for name in TOOLS if name in system} == names
    assert all(name not in user for name in TOOLS - names)
    if "profile" in options:
        assert "专属群画像" in user
    elif options:
        assert not names


@pytest.mark.parametrize("searches", [0, 3])
async def test_collection_change_rebuilds_session_and_removes_memory(tmp_path, searches):
    first, second, stopped = await capture(
        tmp_path, ArchiveSpec(bool(searches)), MemorySpec(True, searches=searches), stop=True
    )
    if not searches:
        assert second[:2] == stopped[:2]
    assert first[:2] == second[:2]
    assert "专属群画像" in first[2]
    system, names, user = stopped
    assert not names & {GREP, READ, MEM, PROFILE, UPDATE}
    assert "专属群画像" not in user
    assert all(name not in system + user for name in (GREP, READ, MEM, PROFILE, UPDATE))


@pytest.mark.parametrize(
    "search,read,expected", [(0, 1, {"read_url"}), (1, 0, {"web_search"}), (0, 0, set())]
)
async def test_group_tool_budgets(tmp_path, search, read, expected):
    profile = {
        "enabled": True,
        "runtime": {"web_searches": search, "web_reads": read, "image_reads": 0},
    }
    [(system, names, user)] = await capture(
        tmp_path, ArchiveSpec(), MemorySpec(), profile=profile, web=True
    )
    assert names == expected
    assert {name for name in TOOLS if name in system + user} == expected


async def test_history_result_only_recommends_available_read():
    h, base = seeded()
    with closing(h.store):
        history = tools(h, base + 150, reads=1)
        assert READ in history.grep(["原神"])
        history.read(next(iter(history.refs)))
        assert READ not in history.grep(["原神"])
        assert READ not in tools(h, base + 150, reads=0).grep(["原神"])
