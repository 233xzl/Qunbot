"""Step 1A. Synthetic transcripts and offline Pydantic AI models only."""

from dataclasses import replace
import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from group_agent.config import ArchiveSpec, SessionSpec
from group_agent.context_budget import BACKGROUND_TOKENS, DYNAMIC_TOKENS
from group_agent.context_strategies import explain_c
from group_agent.live_agent import LiveAgent, RECENT_CHAT_HEADING, render_material
from group_agent.session import SessionManager
from test_live_replay import USAGE, decision_model, live_config
from test_orchestrator import BASE, Harness, ev, recall, wall
from test_session import QUICK, prompt_text, session_harness


def line(mid, offset, text, user="A", reply=None):
    return ev(mid, user, text=text, t=BASE + offset, at=False, reply=reply)


def ask(text="那拍照呢", reply=None):
    return ev("q", "B", text=text, t=BASE, reply=reply)


def exchange():
    return [line("p", -100, "X200 这款手机怎么样"), line("b", -90, "续航很不错", "BOT", "p")]


def reasons(events, **kwargs):
    return {p.message_id: f"{p.relation}/{p.method}" for p in explain_c(events, "q", **kwargs)}


@pytest.mark.parametrize("count,before", [(7, True), (8, False), (21, False)])
def test_recent_window_uses_only_eligible_background(count, before):
    events = [
        line("old", -1801, "过早"),
        line("edge", -1800, "半小时整"),
        line("older", -901, "超过十五分钟"),
        *[line(f"m{i}", -900 + i, f"近期{i}") for i in range(count)],
        line("pending", -20, "在途文本"),
        ask("说个笑话"),
    ]
    selected = reasons(events, pending_ids=frozenset({"pending"}))
    assert ("edge" in selected) == ("older" in selected) == before
    assert "old" not in selected and "pending" not in selected
    assert len(selected) == min(20, count + 2 * before)
    assert ("m0" in selected) == (count <= 20)


def test_time_gap_and_background_are_separate(tmp_path):
    prior = [line("early", -1100, "早一点"), line("late", -400, "晚一点")]
    anchor = ask("解释一下")
    text, _, stats, _ = render_material(
        prior, anchor, "BOT", tmp_path, reasons=reasons(prior + [anchor])
    )
    assert text.index("早一点") < text.index("间隔约 11 分钟") < text.index("晚一点")
    assert "距提问约 6 分钟" in text
    assert stats["recent_chat"] == 2


def test_pair_and_original_object_survive_chat():
    prior = exchange()
    assert reasons([*prior, ask()]) == {
        "p": "answers/group_followup_chain",
        "b": "group_continues/followup_cue",
    }
    interruption = line("chat", -30, "晚饭火锅吃什么")
    weak = reasons([*prior, interruption, ask("那个值吗")])
    assert set(weak.values()) == {"recent_chat/recent_window"}
    strong = reasons([*prior, interruption, ask("X200 的拍照效果呢")])
    assert strong["b"] == "group_continues/shared_terms"
    assert strong["p"] == "answers/group_followup_chain"


@pytest.mark.parametrize(
    "kind", ["quote", "new_image", "switch", "url", "stale", "other_model", "pending"]
)
def test_do_not_force_cross_member_link(kind):
    prior = exchange()
    anchor = ask()
    pending = frozenset()
    if kind == "quote":
        prior += [line("other", -1, "另一个对象")]
        anchor = ask(reply="other")
    elif kind == "new_image":
        anchor["message"].append({"type": "image", "data": {}})
    elif kind == "switch":
        anchor = ask("换个话题，X200 怎么退货")
    elif kind == "url":
        anchor = ask("那这个呢 https://example.test")
    elif kind == "stale":
        prior[0]["time"], prior[1]["time"] = BASE - 250, BASE - 181
    elif kind == "other_model":
        anchor = ask("那 R900 怎么样")
    else:
        pending = frozenset({"p"})
    selected = reasons([*prior, anchor], pending_ids=pending)
    assert not any(r.startswith("group_continues/") for r in selected.values())
    if kind == "pending":
        assert "p" not in selected
    if kind == "quote":
        assert selected["other"] == "reply_to/quote_chain"


def test_budget_prioritizes_old_quote_and_counts_question_separately(tmp_path):
    quote = line("src", -800, "开头" + "甲" * 6000 + "交付日期是周五" + "乙" * 6000 + "结论")
    anchor = ask("交付日期是什么时候" + "？" * 6000, reply="src")
    prior = [quote, *[line(str(i), -50 + i, "插话" * 100) for i in range(45)]]
    tags = {e["message_id"]: "recent_chat/recent_window" for e in prior}
    tags["src"] = "reply_to/quote_chain"
    text, _, stats, bodies = render_material(prior, anchor, "BOT", tmp_path, reasons=tags)
    assert all(s in text for s in ["[#1]", "开头", "原文有删节", "交付日期是周五", "结论"])
    assert "插话" not in text
    assert "？" * 6000 in text and "甲" * 6000 in bodies["quoted"]
    budget = stats["budget"]
    assert budget["dynamic_tokens_est"] <= DYNAMIC_TOKENS
    assert budget["request_tokens_est"] > DYNAMIC_TOKENS
    assert budget["dropped"] == 45 and budget["clipped"] == 1


def test_deduplicate_before_counting_and_never_commit_discarded_media(tmp_path):
    view = SessionManager().begin("BOT", "G1", "k", SessionSpec(enabled=True), BASE)
    prior = [line(f"x{i}", i - 60, "短") for i in range(55)]
    prior[0]["message"].append(
        {
            "type": "image",
            "data": {"media_ref": {"status": "available", "content": b"abc"}},
        }
    )
    quoted = line("p", -61, "直接引用")
    catalog = {}
    text, _, stats, _ = render_material(
        [dict(quoted, _session_only=True), quoted, *prior],
        ask(reply="p"),
        "BOT",
        tmp_path,
        reasons={"p": "reply_to/quote_chain"},
        session=view,
        allow_image_tool=True,
        catalog_out=catalog,
    )
    assert text.count("直接引用") == 1
    assert stats["messages"] == 40 and len(view.shown) == 41
    assert "x0" not in view.shown and "x0" not in view.numbers and not catalog


def test_requote_rereads_visible_excerpt_without_renumbering(tmp_path):
    manager = SessionManager()
    spec = SessionSpec(enabled=True)
    source = line("src", -80, "首段" + "甲" * 6000 + "保修期限为三年" + "乙" * 6000 + "尾段")
    first = manager.begin("BOT", "G1", "k", spec, BASE)
    text, _, _, _ = render_material(
        [source], ask("大意是什么", reply="src"), "BOT", tmp_path, session=first
    )
    assert "保修期限为三年" not in text and "原文有删节" in text
    first.messages = ["turn"]
    manager.commit("BOT", first, BASE)
    second = manager.begin("BOT", "G1", "k", spec, BASE + 1)
    followup = ev("q2", "B", text="保修期限如何", t=BASE + 1, reply="src")
    text, _, stats, _ = render_material([source], followup, "BOT", tmp_path, session=second)
    assert "保修期限为三年" in text and "回复#m1" in text
    assert stats["budget"]["dynamic_tokens_est"] <= DYNAMIC_TOKENS
    assert second.numbers["src"] == first.numbers["src"]


async def test_followup_before_bot_echo_uses_committed_request(tmp_path):
    h, calls = session_harness(tmp_path)
    base = int(wall())
    try:
        h.feed(ev("p", user="A", text="X200 的续航怎么样", t=base))
        await h.settle()
        h.feed(ev("q", user="B", text="那拍照呢", t=base + 2))
        await h.settle()
        current = prompt_text(calls[-1][-1])
        assert "可能承接" in current and "#m1" in current
        assert "X200" not in current and "X200" in prompt_text(calls[-1][0])
        assert json.loads(h.runs()["q"]["detail"])["live"]["decision_source"] == "lightweight"
    finally:
        await h.orch.aclose()
        h.store.close()


def test_background_and_new_material_share_one_budget(tmp_path):
    prior = exchange() + [
        dict(line(str(i), i - 60, "背景" * 100), _session_only=True) for i in range(40)
    ]
    text, _, stats, _ = render_material(
        prior, ask(), "BOT", tmp_path, reasons=reasons([*exchange(), ask()])
    )
    assert text.index("X200") < text.index("续航") < text.index(RECENT_CHAT_HEADING)
    assert "可能承接" in text
    assert 0 < stats["budget"]["background_tokens_est"] <= BACKGROUND_TOKENS
    assert stats["budget"]["dynamic_tokens_est"] <= DYNAMIC_TOKENS
    assert stats["messages"] <= 40


@pytest.mark.parametrize("mode", ["model", "lightweight"])
async def test_decision_and_answer_use_same_pair(tmp_path, mode):
    h = Harness(limits=QUICK)
    h.orch.clock = h.intake.clock = h.usage.clock = lambda: BASE
    h.orch._base_settings = replace(h.settings, session=SessionSpec(enabled=True))
    answers, decisions = [], []

    async def answer(messages, info):
        answers.append(prompt_text(messages[-1]))
        return ModelResponse(parts=[TextPart("收到")], usage=USAGE)

    cfg = live_config(
        tmp_path,
        lambda: FunctionModel(answer),
        lambda: decision_model(calls=decisions),
        decision_mode=mode,
        answer_tools=True,
    )
    h.orch.agent = LiveAgent(h.orch, cfg)
    try:
        for event in [*exchange(), ask()]:
            h.feed(event)
        await h.settle()
        assert len(answers) == 1
        assert len(decisions) == int(mode == "model")
        for text in [*answers, *(prompt_text(d["messages"][-1]) for d in decisions)]:
            assert "X200" in text and "续航很不错" in text and "可能承接" in text
    finally:
        await h.orch.aclose()
        h.store.close()


async def test_session_increments_reuse_numbers_and_keep_budget(tmp_path):
    h, calls = session_harness(tmp_path)
    base = int(wall())
    try:
        h.feed(ev("first", text="旧对象原文", user="A", t=base, at=False))
        h.feed(ev("q1", text="第一轮的问题", t=base + 1))
        await h.settle()
        for i in range(48):
            h.feed(ev(f"bg{i}", user="A", text=f"增量{i} " + "群聊" * 50, t=base + 2 + i, at=False))
        h.feed(ev("q2", text="再解释一下", reply="first", t=base + 51))
        await h.settle()
        text = prompt_text(calls[-1][-1])
        # The first neighbours of the quote remain primary even under background pressure.
        assert "增量0 " in text.split(RECENT_CHAT_HEADING)[0]
        assert "增量47" in text and "增量10 " not in text
        assert "旧对象原文" not in text and "#m1" in text
        live = json.loads(h.runs()["q2"]["detail"])["live"]
        stats = live["session_material"]
        assert stats["messages"] <= 40
        assert stats["budget"]["background_tokens_est"] <= BACKGROUND_TOKENS
        assert stats["budget"]["references"] >= 1
        assert any(c["history_input_bound"] > 0 for c in live["calls"])
    finally:
        await h.orch.aclose()
        h.store.close()


async def test_history_speaker_matches_continuing_session(tmp_path):
    h, calls = session_harness(tmp_path)
    h.orch._base_settings = replace(h.orch._base_settings, archive=ArchiveSpec(enabled=True))
    create_tools = h.orch.history_tools
    captured = []

    def capture(trace, labels):
        captured.append(create_tools(trace, labels))
        return captured[-1]

    h.orch.history_tools = capture
    base = int(wall())
    try:
        h.feed(ev("q1", user="A", text="请介绍这个产品", t=base))
        await h.settle()
        h.feed(ev("line", user="B", text="上限三千", t=base + 1, at=False))
        h.feed(ev("q2", user="C", text="刚才谁说了预算", t=base + 2))
        await h.settle()
        prompt = prompt_text(calls[-1][-1])
        assert "群友B" in prompt
        assert captured[-1].labels["B"] == "群友B"
        assert "上限三千" in captured[-1].grep(["上限"], speaker="群友B")
    finally:
        await h.orch.aclose()
        h.store.close()


async def test_zero_increment_limit_keeps_direct_quote(tmp_path):
    h, calls = session_harness(tmp_path, max_new_messages=0)
    base = int(wall())
    try:
        h.feed(ev("q1", text="开始第一轮", t=base))
        await h.settle()
        h.feed(ev("extra", user="B", text="不需要的增量", at=False, t=base + 1))
        h.feed(ev("src", user="A", text="这里有一条足够长的直接引用", at=False, t=base + 2))
        h.feed(ev("q2", reply="src", text="解释一下这句话", t=base + 3))
        await h.settle()
        text = prompt_text(calls[-1][-1])
        assert "不需要的增量" not in text and "足够长的直接引用" in text
    finally:
        await h.orch.aclose()
        h.store.close()


@pytest.mark.parametrize("reset", ["idle", "restart"])
async def test_cold_session_restores_only_visible_group_background(tmp_path, reset):
    h, calls = session_harness(tmp_path)
    base = int(wall())
    try:
        h.feed(ev("q1", text="先开一个会话", t=base))
        await h.settle()
        if reset == "restart":
            h.orch.sessions = SessionManager()
        else:
            h.orch.sessions.sessions["BOT", "G1"].last_at -= 1300
        h.feed(ev("chat", user="C", text="上限是三千", at=False, t=base + 2))
        h.feed(ev("q2", user="B", text="刚才上限多少", t=base + 502))
        await h.settle()
        assert len(calls[-1]) == 1
        assert "上限是三千" in prompt_text(calls[-1][0])
        assert "回答1" not in prompt_text(calls[-1][0])
        live = json.loads(h.runs()["q2"]["detail"])["live"]
        assert "speaker_labels" not in live["material"]
        assert live["session"]["reason"] == ("new" if reset == "restart" else "idle")
    finally:
        await h.orch.aclose()
        h.store.close()


async def test_revoke_block_and_time_boundary(tmp_path):
    h, calls = session_harness(tmp_path)
    base = int(wall())
    try:
        for mid, user, t in [
            ("future", "F", base + 10),
            ("gone", "A", base - 400),
            ("deny", "D", base - 600),
        ]:
            h.feed(ev(mid, user=user, text="不可见" + mid, at=False, t=t))
        h.feed(recall("gone", user="A"))
        h.orch.apply_access(blocked_users={"D"})
        h.feed(ev("q", text="今天聊了什么", t=base))
        await h.settle()
        assert "不可见" not in prompt_text(calls[-1][-1])
    finally:
        await h.orch.aclose()
        h.store.close()
