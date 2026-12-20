from contextlib import closing
from dataclasses import replace
import sqlite3
import time

from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
import pytest

from group_agent.admin.cli import initialize
from group_agent.admin.server import create_app
from group_agent.config import ArchiveSpec, ConfigError, SessionSpec, Settings
from group_agent.group_review import GroupReview, installed
from group_agent.live_agent import LiveAgent
from group_agent.memory import MemoryStore, MemoryTools
from group_agent.memory_evidence import ArchiveEvidence
from group_agent.persona import prompt_options
from group_agent.store import ARCHIVE_INSERT, Store
from test_live_replay import USAGE, decision_model, live_config
from test_orchestrator import BASE, Harness, ev
from test_session import QUICK, prompt_text, session_detail


def enabled(settings):
    return replace(
        settings,
        archive=ArchiveSpec(enabled=True),
        memory=replace(settings.memory, enabled=True),
        session=SessionSpec(enabled=True),
    )


def seed(con, bot, at, *, count=310, group="G1", topic="代码调试"):
    with con:
        con.executemany(
            ARCHIVE_INSERT,
            [
                (
                    bot,
                    group,
                    f"msg{i}",
                    f"member{i % 5}",
                    int(at) - 10 - i % 4 * 86400 - i,
                    None,
                    f"{topic}怎么做 {i}？",
                    "live",
                    "敏感昵称",
                )
                for i in range(count)
            ],
        )


@pytest.fixture
def lab(tmp_path):
    settings = enabled(Settings())
    with closing(Store()) as store, closing(MemoryStore(tmp_path / "memory.sqlite3")) as memory:
        seed(store.con, settings.bot_id, BASE)
        index = ArchiveEvidence(store.con, lambda: settings, "G1")
        review = GroupReview(memory, index)
        memory.upsert_group_profile(
            "G1", summary="人工简介", manual_notes="内部备注", source="manual"
        )
        yield review


def test_backed_up_and_scoped(lab, tmp_path):
    assert not installed(lab.con)
    con = lab.index.con
    seed(con, "other", BASE, count=2)
    seed(con, "BOT", BASE, count=2, group="other")
    sample = lab.prepare(BASE, tmp_path)
    assert sample.ready
    with closing(sqlite3.connect(next(tmp_path.glob("*/memory.sqlite3")))) as backup:
        assert not installed(backup)
        assert backup.execute("SELECT manual_notes FROM group_profiles").fetchone()[0] == "内部备注"
    seed(con, "other", BASE, count=5)
    assert con.execute("SELECT count(*) FROM archive_evidence").fetchone()[0] == 310
    ident = lab.propose(sample, BASE)
    assert not lab.memory.upsert_group_profile("G1", bot_id="BOT", summary="自动提炼覆盖")
    assert lab.propose(lab.prepare(BASE, tmp_path), BASE) == ident
    assert len(list(tmp_path.glob("*/memory.sqlite3"))) == 1
    detail = lab.detail(BASE)["pending"]
    assert "软件开发" in detail["summary"] and "敏感昵称" not in str(detail)
    assert len(detail["evidence"]) == 120
    assert lab.active(BASE) is None
    with pytest.raises(ConfigError):
        lab.decide(ident, "approve", BASE, "   ")
    lab.decide(ident, "approve", BASE, "技术爱好者")
    assert lab.active(BASE) == (ident, "技术爱好者")
    assert lab.memory.get_group_profile("G1")["summary"] == "人工简介"
    with pytest.raises(ConfigError):
        lab.decide(ident, "approve", BASE, "覆盖")
    with pytest.raises(ConfigError, match="没有变化"):
        lab.propose(sample, BASE)
    for cfg, group in [(lab.index.settings(), "G2"), (enabled(Settings(bot_id="elsewhere")), "G1")]:
        other = GroupReview(lab.memory, ArchiveEvidence(con, lambda: cfg, group))
        assert not other.active(BASE)
        with pytest.raises(ConfigError):
            other.decide(ident, "withdraw", BASE)
    lab.decide(ident, "withdraw", BASE)
    assert lab.active(BASE) is None


def test_stale_baseline_reject_and_lock(lab, tmp_path):
    sample = lab.prepare(BASE, tmp_path)
    ident = lab.propose(sample, BASE)
    lab.memory.upsert_group_profile("G1", locked=True, source="manual")
    with pytest.raises(ConfigError, match="锁定"):
        lab.decide(ident, "approve", BASE)
    lab.memory.upsert_group_profile("G1", locked=False, source="manual")
    with pytest.raises(ConfigError, match="基准"):
        lab.decide(ident, "approve", BASE)
    lab.decide(ident, "reject", BASE)
    assert not lab.detail(BASE).get("pending")


@pytest.mark.parametrize("stage", ["pending", "active", "past"])
def test_cleared_evidence_cannot_be_reused(lab, tmp_path, stage):
    sample = lab.prepare(BASE, tmp_path)
    ident = lab.propose(sample, BASE)
    if stage != "pending":
        lab.decide(ident, "approve", BASE, "第一版")
    if stage == "past":
        # Simulate a changed sample by keeping a smaller balanced subset.
        second = lab.propose(replace(sample, items=sample.items[:90]), BASE)
        lab.decide(second, "approve", BASE, "第二版")
        restored = lab.decide(ident, "restore", BASE)
        assert restored > second and lab.active(BASE) == (second, "第二版")
        assert lab.detail(BASE)["pending"]["origin"] == ident
        lab.decide(restored, "reject", BASE)
    with lab.index.con:
        lab.index.con.execute(
            "DELETE FROM archive WHERE message_id=?", (sample.items[-1].ref.message_id,)
        )
    if stage == "active":
        tools = MemoryTools(lab.memory, "G1", brief_reader=lambda: lab.active(BASE))
        assert "第一版" not in tools.search_group_memory()
        assert lab.active(BASE) is None
    else:
        with pytest.raises(ConfigError, match="失效"):
            lab.decide(ident, "restore" if stage == "past" else "approve", BASE)
    row = lab.con.execute(
        "SELECT status,summary,arrivals FROM group_briefs WHERE id=?", (ident,)
    ).fetchone()
    assert tuple(row) == ("invalid", "", "[]")


def test_blocked_author_invalidates_and_cannot_revive(lab, tmp_path):
    sample = lab.prepare(BASE, tmp_path)
    ident = lab.propose(sample, BASE)
    lab.decide(ident, "approve", BASE)
    original = lab.index.settings
    lab.index.settings = lambda: replace(
        original(), blocked_users=frozenset({sample.items[0].user_id})
    )
    assert lab.active(BASE) is None
    lab.index.settings = original
    assert lab.active(BASE) is None


def test_authenticated_review_api(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    key = initialize(tmp_path)
    app = create_app(tmp_path, demo=True, allowed_hosts={"testserver"})
    controller = app.state.controller
    cfg = controller.settings = enabled(controller.settings)
    assert cfg.memory.db_path.resolve().is_relative_to(tmp_path.resolve())
    assert cfg.serve_db.resolve().is_relative_to(tmp_path.resolve())
    cfg.serve_db.parent.mkdir(exist_ok=True, parents=True)
    now = time.time()
    with closing(Store(cfg.serve_db)) as store:
        seed(store.con, cfg.bot_id, now)
        seed(store.con, cfg.bot_id, now, group="small", count=20)
    path = "/api/memory/G1"
    with TestClient(app, headers={"X-Qunbot-Request": "1"}) as client:
        assert client.post(path + "/brief/draft", json={}).status_code == 401
        client.post("/api/login", json={"key": key}).raise_for_status()
        assert client.get("/assets/group-review.js").is_success
        topics = client.post(path + "/brief/topics", json={}).json()
        assert topics["schema_version"] == 2
        assert topics["dynamic_topics"] == [] and topics["group_summary"] == ""
        assert not cfg.memory.db_path.exists()
        assert client.get(path).json()["brief"] == {}
        result = client.post("/api/memory/small/brief/draft", json={}).json()
        assert result["coverage"]["total"] == 20 and "不足" in result["reason"]
        data = client.post(path + "/brief/draft", json={}).json()
        assert data["coverage"] == dict(total=310, sampled=120, speakers=5, days=4, cost_cny=0)
        ident = data["id"]
        assert client.get(path).json()["brief"]["pending"]["id"] == ident
        assert client.post(
            path + "/brief/approve", json={"id": ident, "summary": "审核后的群简介"}
        ).is_success
        assert client.get(path).json()["brief"]["active"]["summary"] == "审核后的群简介"
        assert not client.get(path).json()["brief"]["active"]["shared"]
        for action, shared in (("share", True), ("unshare", False)):
            client.post(path + "/brief/" + action, json={"id": ident}).raise_for_status()
            assert client.get(path).json()["brief"]["active"]["shared"] is shared
        assert client.post(path + "/brief/approve", json={"id": ident}).status_code == 400
        controller.settings = replace(cfg, blocked_groups=frozenset({"G1"}))
        assert client.get(path).json()["brief"] is None
        assert client.post(path + "/brief/draft", json={}).status_code == 400
        assert client.post(path + "/brief/topics", json={}).status_code == 400


async def test_approved_summary_enters_once_and_recall_restarts_session(tmp_path):
    h = Harness(limits=QUICK)
    h.orch.clock = h.intake.clock = h.usage.clock = lambda: BASE
    settings = h.orch._base_settings = enabled(h.settings)
    seed(h.store.con, settings.bot_id, BASE)
    calls = []

    async def answer(messages, info):
        calls.append(prompt_text(messages[-1]))
        return ModelResponse(parts=[TextPart("收到")], usage=USAGE)

    with closing(MemoryStore()) as memory:
        review = GroupReview(memory, ArchiveEvidence(h.store.con, lambda: h.orch.settings, "G1"))
        sample = review.prepare(BASE, tmp_path)
        ident = review.propose(sample, BASE)
        review.decide(ident, "approve", BASE, "已审核的技术群")
        cfg = live_config(
            tmp_path,
            lambda: FunctionModel(answer),
            lambda: decision_model(),
            decision_mode="lightweight",
            memory=memory,
            prompt_text=prompt_options(settings),
        )
        cfg.knowledge = None
        h.orch.agent = LiveAgent(h.orch, cfg)
        try:
            for mid in ["q1", "q2", "q3"]:
                if mid == "q3":
                    row = sample.items[0]
                    h.store.revoke(settings.bot_id, "G1", row.ref.message_id, row.user_id)
                h.feed(ev(mid, text="请教问题" + mid, t=BASE))
                await h.settle()
                assert h.runs()[mid]["state"] == "succeeded"
            ids = [session_detail(h, mid)["id"] for mid in ("q1", "q2", "q3")]
            assert ids[0] == ids[1] != ids[2]
            assert ["已审核的技术群" in text for text in calls] == [True, False, False]
        finally:
            await h.orch.aclose()
            h.store.close()
