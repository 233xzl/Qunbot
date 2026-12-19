"""History lookups, session boundaries and invalidation, with an offline model."""

from contextlib import closing
from dataclasses import replace
import re

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from group_agent import archive
from group_agent.config import ArchiveSpec, SessionSpec
from group_agent.live_agent import LiveAgent
from group_agent.session import SessionManager
from group_agent.store import Store
from test_live_replay import USAGE, decision_model, live_config
from test_orchestrator import BASE, Harness, ev
from test_session import QUICK, session_detail


def add(store, mid, user, text, t, group="G1"):
    with store.con:
        store.con.execute(
            "INSERT INTO archive(bot_id,group_id,message_id,user_id,time,text)"
            " VALUES ('BOT',?,?,?,?,?)",
            (group, mid, user, t, text),
        )


def tools(store, before=BASE, **kw):
    return archive.HistoryTools(
        store.con, "BOT", "G1", "A", before, {}, frozenset, searches=3, reads=5, **kw
    )


def ref(text):
    return re.search(r"\[(h[a-f0-9]+-\d+)\]", text)[1]


def test_ranked_search_prefers_phrase_then_full_then_partial():
    with closing(Store()) as store:
        add(store, "1", "A", "定好周五开会", BASE - 10)
        add(store, "2", "B", "周五别忘了开会", BASE - 5)
        add(store, "3", "A", "开会改期", BASE - 1)
        h = tools(store)
        out = h.grep(["周五", "开会"])
        assert out.index("定好") < out.index("别忘") < out.index("改期")
        assert "共命中 2 条" in h.grep(["周五", "开会"], match="all")
        any_hits = h.grep(["周五", "开会"], match="any")
        assert any_hits.index("改期") < any_hits.index("别忘") < any_hits.index("定好")


def test_neighbours_are_deduplicated_and_bound_to_visible_dates():
    with closing(Store()) as store:
        for i, text in enumerate(["前言", "暗号甲", "中间", "暗号乙", "后记", "未来"]):
            add(store, str(i), "A" if i in (1, 3) else "B", text, BASE - 5 + i)
        add(store, "cross", "A", "暗号外群", BASE - 2, "G2")
        h = tools(store, cutoff=lambda: BASE - 4)
        out = h.grep(["暗号"], speaker="提问人")
        assert out.count("中间") == 1 and "后记" in out
        assert "前句" in out and "后句" in out
        assert "前言" not in out and "未来" not in out and "外群" not in out
        assert "前言" not in h.read(ref(out))
        assert len(h.refs) == 4


def test_result_cap_keeps_target_and_registers_only_shown_rows():
    with closing(Store()) as store:
        for i in range(50):
            add(store, str(i), "A", "甲" * 470 + f"暗号{i}", BASE - 60 + i)
        h = tools(store)
        out = h.grep(["暗号"])
        assert out.count("命中 [") == 8
        assert "暗号49" in out and "…" in out and "未显示" in out
        assert len(out) <= archive.RESULT_CHARS
        first_refs = set(h.refs)
        assert all(f"[{r}]" in out for r in first_refs)
        # Before-only neighbours must not push the requested target out of view.
        detail = h.read(ref(out), before=10, after=10)
        assert len(detail) <= archive.RESULT_CHARS
        assert "→ [" in detail and "暗号49" in detail and "未显示" in detail
        assert all(f"[{r}]" in detail for r in set(h.refs) - first_refs)


def test_reference_cannot_be_guessed_rebound_or_transferred_between_branches():
    with closing(Store()) as store:
        add(store, "original", "A", "原来约定", BASE - 100)
        a, b = tools(store), tools(store)
        ra, rb = ref(a.grep(["约定"])), ref(b.grep(["约定"]))
        assert ra != rb and "original" not in ra
        assert "失效" in b.read(ra) and "失效" in a.read("h1")
        archive.clear(store.con, "BOT", "G1")
        add(store, "original", "A", "新的约定", BASE - 100)
        assert "不可用" in a.read(ra)


def test_permissions_rechecked_at_call_time_and_errors_are_distinct():
    with closing(Store()) as store:
        enabled = True
        h = tools(store, allowed=lambda: enabled)
        add(store, "1", "A", "周五开会", BASE - 10)
        key = ref(h.grep(["开会"]))
        enabled = False
        assert "不可用" in h.read(key) and "不可用" in h.grep(["开会"])
        enabled = True
        store.con.execute("DROP TABLE archive")
        assert not archive.sources_visible(
            store.con, "BOT", "G1", set(h.refs.values()), BASE, 0, set()
        )
        assert "暂时无法" in h.grep(["开会"])
        assert h.calls[-1]["status"] == "unavailable"


@pytest.mark.parametrize(
    "tokens,delay,compact",
    [
        (9999, 181, False),
        (10000, 181, True),
        (15999, 180, False),
        (16000, 1, True),
    ],
)
def test_new_window_and_carry(tokens, delay, compact):
    manager = SessionManager()
    spec = SessionSpec(enabled=True, compaction="recent")
    for i in range(4):
        view = manager.begin("BOT", "G1", "k", spec, i)
        view.request = ev(str(i))
        view.messages = ["turn"]
        view.tokens = tokens if i == 3 else 1
        assert manager.commit("BOT", view, i, answer_text=f"答{i}")
    view = manager.begin("BOT", "G1", "k", spec, 3 + delay)
    assert (view.reason == "compacted_tokens") is compact
    if compact:
        assert [e["message_id"] for e in view.carry if not e.get("_carried_answer")] == [
            "1",
            "2",
            "3",
        ]


@pytest.mark.parametrize(
    "change",
    [
        "continue",
        "recall",
        "blocked",
        "clear",
        "expire",
        "future",
        "collection",
        "compact",
    ],
)
async def test_archive_evidence_revalidated_before_session_reuse(tmp_path, change):
    h = Harness(limits=QUICK)
    now = BASE
    h.orch.clock = h.intake.clock = h.usage.clock = lambda: now
    h.orch._base_settings = replace(
        h.settings,
        session=SessionSpec(enabled=True, compaction="recent"),
        archive=ArchiveSpec(enabled=True, retention_days=1),
    )
    add(h.store, "target", "A", "约定暗号是乌鸦", BASE - 86395)
    add(h.store, "other", "B", "邻居发言", BASE - 86394)
    seen = []

    async def answer(messages, info):
        seen.append(messages)
        previous = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        if len(seen) == 1:
            assert "即使没人要求" in info.instructions and "直接答" in info.instructions
            part = ToolCallPart("grep_group_history", {"keywords": ["暗号"]})
        elif len(seen) == 3 and change == "continue":
            part = ToolCallPart("read_group_history", {"ref": ref(previous[0])})
        else:
            part = TextPart("好的")
        return ModelResponse(parts=[part], usage=USAGE)

    cfg = live_config(
        tmp_path,
        lambda: FunctionModel(answer),
        lambda: decision_model(),
        decision_mode="lightweight",
        answer_tools=True,
    )
    h.orch.agent = LiveAgent(h.orch, cfg)
    try:
        h.feed(ev("q1", "C", text="上次那个暗号是什么", t=BASE))
        await h.settle()
        current = h.orch.sessions.sessions["BOT", "G1"]
        assert len(current.archive_refs) == 2
        assert "乌鸦" in str(seen[-1]) and "邻居发言" in str(seen[-1])
        if change == "recall":
            h.store.revoke("BOT", "G1", "target", BASE)
        elif change == "blocked":
            h.orch.apply_access(blocked_users={"B"})
        elif change == "clear":
            archive.clear(h.store.con, "BOT", "G1", user_id="B")
        elif change == "expire":
            now += 10
        elif change == "collection":
            h.orch.apply_access(collection_off_groups={"G1"})
        elif change == "compact":
            current.tokens = 16000
            archive.clear(h.store.con, "BOT", "G1")
        stamp = BASE - 86395 if change == "future" else now + 1
        h.feed(ev("q2", "C", text="当时的原话呢", t=stamp))
        await h.settle()
        if change == "continue":
            assert session_detail(h, "q2")["reason"] == "continued"
            assert len(seen) == 4 and "→ [" in str(seen[-1])
        else:
            assert session_detail(h, "q2")["reason"] in {"changed", "invalid"}
            assert "乌鸦" not in str(seen[-1]) and "邻居发言" not in str(seen[-1])
    finally:
        await h.orch.aclose()
        h.store.close()
