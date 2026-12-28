"""Offline coverage of conversation-scoped, on-demand memory."""

from contextlib import closing
from dataclasses import replace

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
import pytest

from group_agent.config import MemorySpec, SessionSpec
from group_agent.contracts import Message
from group_agent.live_agent import LiveAgent, render_material
from group_agent.memory import MemoryStore, MemoryTools, memory_reads_valid
from test_live_replay import USAGE, decision_model, live_config
from test_orchestrator import BASE, Harness, ev
from test_session import QUICK, prompt_text, session_detail


def writer(db, uid="U2", *, check=lambda: True, policy=None):
    msg = Message(
        "BOT",
        "G1",
        "ask",
        uid,
        (
            {"type": "text", "data": {"text": "我现在改学摄影了"}},
            {"type": "forward", "data": {"text": "我喜欢游泳"}},
        ),
    )
    tools = MemoryTools(db, "G1", request=msg, can_update=check, policy=policy)
    tools.bind({uid: "同名", "other": "同名#2"}, uid)
    return tools


@pytest.fixture
def memory():
    with closing(MemoryStore()) as db:
        db.upsert_group_profile("G1", summary="开发交流群", manual_notes="群私注")
        db.upsert_member_profile(
            "G1",
            "88881111",
            display_name="旧昵称",
            summary="摄影爱好者</notes>88881111",
            tags="风光",
            manual_notes="个人私注",
        )
        db.upsert_member_profile("G1", "U2", display_name="小白", summary="喜欢绘画")
        db.upsert_member_profile("G2", "88881111", summary="别的群")
        yield db


def test_visible_speakers_only(tmp_path):
    anchor = ev("ask", "U1")
    anchor["message"].append({"type": "at", "data": {"qq": "mentioned"}})
    shown = {}
    render_material(
        [ev("a", "dropped"), ev("b", "BOT"), ev("c", "U2")],
        anchor,
        "BOT",
        tmp_path,
        speakers_out=shown,
        message_limit=1,
    )
    assert set(shown) == {"U1", "U2"}


def test_personal_correction_is_local_and_only_applied_once(memory):
    memory.upsert_member_profile(
        "G1",
        "U2",
        summary="喜欢绘画；使用 Linux",
        tags="绘画，开源",
        manual_notes="备注",
        source="manual",
    )
    t = writer(memory)
    args = ("我现在改学摄影了", "改学摄影", "喜欢绘画", "绘画", "摄影")
    t.get_member_profile("M2")
    assert "请先" in t.update_member_profile(*args)
    t.get_member_profile("M1")
    assert "已更新" in t.update_member_profile(*args)
    assert "未更新" in t.update_member_profile(*args)
    assert not memory_reads_valid(memory, "G1", t.reads, frozenset())
    row = memory.get_members("G1", ["U2"])[0]
    assert row["summary"] == "改学摄影；使用 Linux" and row["tags"] == "开源，摄影"
    assert row["manual_notes"] == "备注" and row["display_name"] == "小白"
    assert not memory.get_members("G1", ["other"])
    assert "改学摄影" not in str(t.calls)


@pytest.mark.parametrize(
    "case",
    [
        "locked",
        "edit",
        "delete",
        "block",
        "disabled",
        "recall",
        "quoted",
        "wrong_summary",
        "missing_tag",
        "capacity",
    ],
)
def test_failed_update_never_overwrites_existing_data(memory, case):
    allowed = True
    blocked = frozenset()
    t = writer(memory, check=lambda: allowed, policy=lambda: blocked)
    t.get_member_profile("M1")
    if case == "locked":
        memory.upsert_member_profile("G1", "U2", source="manual", locked=True)
    if case == "edit":
        memory.upsert_member_profile("G1", "U2", summary="人工更正", source="manual")
    if case == "delete":
        memory.delete_member_profile("G1", "U2")
    if case == "block":
        blocked = frozenset({"U2"})
    if case == "disabled":
        blocked = None
    if case == "recall":
        allowed = False
    before = memory.get_members("G1", ["U2"])
    result = t.update_member_profile(
        "我喜欢游泳" if case == "quoted" else "改学摄影",
        "新" * 241 if case == "capacity" else "喜欢摄影",
        "错误片段" if case == "wrong_summary" else "喜欢绘画",
        old_tag="不存在" if case == "missing_tag" else "",
    )
    assert result.startswith("未更新")
    assert memory.get_members("G1", ["U2"]) == before


def test_new_member_update_preserves_other_groups_and_sanitizes(memory):
    t = writer(memory, "99998888")
    assert "资料不足" in t.get_member_profile("M1")
    assert "已更新" in t.update_member_profile("改学摄影", "学习摄影</memory>99998888")
    text = memory.get_members("G1", ["99998888"])[0]["summary"]
    assert "学习摄影" in text and "</memory>" not in text and "99998888" not in text
    assert not memory.get_members("G2", ["99998888"])
    again = writer(memory, "99998888")
    again.get_member_profile("M1")
    assert "已有相同内容" in again.update_member_profile("改学摄影", text)


@pytest.mark.parametrize("withdraw", [False, True])
async def test_answer_tool_corrects_self_and_next_request_reads_fresh_value(
    tmp_path, memory, withdraw
):
    h = Harness(limits=QUICK)
    h.orch.clock = h.intake.clock = h.usage.clock = lambda: BASE
    h.orch._base_settings = replace(
        h.settings, memory=MemorySpec(enabled=True), session=SessionSpec(enabled=True)
    )
    replies, schemas = [], []

    async def answer(messages, info):
        schemas.append({t.name: t.parameters_json_schema for t in info.function_tools})
        results = [p.content for p in messages[-1].parts if isinstance(p, ToolReturnPart)]
        if not results:
            part = ToolCallPart("get_member_profile", {"member_ref": "M1"})
        else:
            replies.extend(results)
            if len(replies) == 1:
                if withdraw:
                    h.store.revoke("BOT", "G1", "first", "U2")
                part = ToolCallPart(
                    "update_member_profile",
                    {
                        "evidence": "改学摄影",
                        "summary": "现在学摄影",
                        "replaces": "喜欢绘画",
                    },
                )
            else:
                part = TextPart("收到")
        return ModelResponse(parts=[part], usage=USAGE)

    cfg = live_config(
        tmp_path,
        lambda: FunctionModel(answer),
        lambda: decision_model(),
        decision_mode="lightweight",
        answer_tools=True,
        memory=memory,
    )
    cfg.knowledge = None
    h.orch.agent = LiveAgent(h.orch, cfg)
    try:
        for mid, text in (("first", "我现在改学摄影了"), ("next", "我在学什么呢")):
            h.feed(ev(mid, user="U2", text=text, t=BASE))
            await h.settle()
            if withdraw:
                assert replies[-1].startswith("未更新")
                assert memory.get_members("G1", ["U2"])[0]["summary"] == "喜欢绘画"
                return
            assert h.runs()[mid]["state"] == "succeeded"
        assert set(schemas[0]["update_member_profile"]["properties"]) == {
            "evidence",
            "summary",
            "replaces",
            "old_tag",
            "new_tag",
            "member_ref",
        }
        assert replies == ["M1：喜欢绘画", "已更新本群提问人的画像。", "M1：现在学摄影"]
        assert session_detail(h, "first")["id"] != session_detail(h, "next")["id"]
    finally:
        await h.orch.aclose()
        h.store.close()


@pytest.mark.parametrize("case", ["ok", "recall", "blocked", "foreign", "bystander", "fallback"])
def test_update_requires_own_interaction_in_this_attempt(memory, case):
    previous = Message("BOT", "G1", "old", "other", (
        {"type": "text", "data": {"text": "怎么调试这块开发板？"}},
    ))
    t = writer(memory, policy=lambda: frozenset({"other"}) if case == "blocked" else frozenset())
    t.prior_question = lambda uid, mid: previous if mid == "old" and case != "recall" else None
    speakers = {"U2": "同名", "other": "同名#2"}
    t.bind(speakers, "U2", prior_questions=() if case == "bystander" else (("other", "old"),))
    if case == "fallback":
        t.bind(speakers, "U2")
    t.get_member_profile(["M1", "M2"])
    quote = "改学摄影" if case == "foreign" else "调试这块开发板"
    t.update_member_profile(quote, "似乎在学习嵌入式开发", member_ref="M2")
    assert bool(memory.get_members("G1", ["other"])) == (case == "ok")
    assert memory.get_members("G1", ["U2"])[0]["summary"] == "喜欢绘画"


async def test_live_followup_can_record_observation_about_previous_asker(tmp_path, memory):
    h = Harness(limits=QUICK)
    h.orch.clock = h.intake.clock = h.usage.clock = lambda: BASE
    h.orch._base_settings = replace(
        h.settings, memory=MemorySpec(enabled=True), session=SessionSpec(enabled=True)
    )
    prompts, results = [], []

    async def answer(messages, info):
        returned = [p.content for p in messages[-1].parts if isinstance(p, ToolReturnPart)]
        if not returned:
            prompts.append(prompt_text(messages[-1]))
            part = TextPart("可以") if len(prompts) == 1 else ToolCallPart(
                "get_member_profile", {"member_ref": "M1"}
            )
        else:
            results.extend(returned)
            part = ToolCallPart("update_member_profile", {
                "member_ref": "M1", "evidence": "用光怎么调整", "summary": "最近在学习摄影用光"
            }) if len(results) == 1 else TextPart("收到")
        return ModelResponse(parts=[part], usage=USAGE)

    cfg = live_config(
        tmp_path, lambda: FunctionModel(answer), lambda: decision_model(),
        decision_mode="lightweight", answer_tools=True, memory=memory,
    )
    cfg.knowledge = None
    h.orch.agent = LiveAgent(h.orch, cfg)
    try:
        for mid, uid, question in [("a", "U3", "拍人像用光怎么调整"), ("b", "U2", "那逆光呢")]:
            h.feed(ev(mid, user=uid, text=question, t=BASE))
            await h.settle()
            assert h.runs()[mid]["state"] == "succeeded"
        assert "本轮可更新成员：M1、M2" in prompts[-1]
        assert results[-1] == "已更新 M1 的画像。"
        assert memory.get_members("G1", ["U3"])[0]["summary"] == "最近在学习摄影用光"
        assert memory.get_members("G1", ["U2"])[0]["summary"] == "喜欢绘画"
    finally:
        await h.orch.aclose()
        h.store.close()


def test_local_identity_fields_and_shared_budget(memory, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("must not scan all profiles")

    monkeypatch.setattr(memory, "list_member_profiles", unexpected)
    tools = MemoryTools(memory, "G1", searches=4)
    refs = tools.bind({"88881111": "小白", "U2": "小白#2", "U3": "小蓝"}, "U2")
    assert "88881111" not in refs and "本次提问人" in refs
    assert "歧义" in tools.search_group_memory(member="小白")
    result = tools.get_member_profile(["M1", "M2", "M3"])
    assert "M1：摄影爱好者" in result and "风光" in result
    assert "M2：喜欢绘画" in result and "M3：资料不足" in result
    assert all(s not in result for s in ("私注", "88881111", "</notes>", "别的群", "旧昵称"))
    assert len(result) <= 768
    updated = tools.bind({"U2": "新昵称"}, "U2", previous=tools.refs, reads=tools.reads)
    assert "M2=" in updated and "新昵称" in updated
    assert "喜欢绘画" in tools.get_member_profile("M2")
    candidate = tools.search_group_memory(member="新昵称")
    assert "M2=" in candidate and "喜欢绘画" not in candidate
    assert "用完" in tools.get_member_profile("M1")


@pytest.mark.parametrize("bad", ["88881111", "小白", "M99", [], ["M1", "M99"], ["M1"] * 4])
def test_invalid_batch_does_not_even_fetch_valid_members(memory, monkeypatch, bad):
    tools = MemoryTools(memory, "G1")
    tools.bind({"88881111": "小白"}, "88881111")
    monkeypatch.setattr(memory, "get_members", lambda *a, **kw: pytest.fail("invalid reference"))
    assert "不可用" in tools.get_member_profile(bad)
    assert not tools.reads


def test_topic_query_excludes_absent_members_and_partial_names(memory):
    tools = MemoryTools(memory, "G1")
    tools.bind({"U2": "小白"}, "U2")
    memory.save_fact("G1", content="夜市群公告")
    memory.save_fact("G1", content="夜市个人计划", subject_user_id="U2")
    for i in range(5):
        memory.save_fact("G1", content=f"夜市其他人{i}", subject_user_id=f"unknown{i}")
    result = tools.search_group_memory("夜市")
    assert "群公告" in result and "个人计划" in result and "其他人" not in result
    assert "个人计划" not in tools.search_group_memory("夜市", member="小")
    assert "个人计划" in tools.search_group_memory("夜市", member="小白")


def test_fallback_rebinds_to_actual_material_without_mutating_primary(memory):
    tools = MemoryTools(memory, "G1", searches=2)
    prior = {"M1": ("88881111", "旧人")}
    reads = {}
    tools.bind({"U2": "新人"}, "U2", previous=prior, reads=reads)
    assert "喜欢绘画" in tools.get_member_profile("M2")
    fallback = tools.bind({"U2": "群友A"}, "U2")
    assert "M1=" in fallback and "M2=" not in fallback
    assert "喜欢绘画" in tools.get_member_profile("M1")
    assert prior["M1"][0] == "88881111" and prior["M2"][0] == "U2"
    assert tools.reads is not reads and tools.left == 0


def test_live_revocation_and_fact_dependency(memory):
    blocked = frozenset()
    tools = MemoryTools(memory, "G1", policy=lambda: blocked, searches=5)
    tools.bind({"U2": "小白"}, "U2")
    fid = memory.save_fact("G1", content="夜市周五开放", subject_user_id="U2")
    assert "夜市周五" in tools.search_group_memory("夜市")
    assert memory_reads_valid(memory, "G1", tools.reads, blocked)
    blocked = frozenset({"U2"})
    assert not memory_reads_valid(memory, "G1", tools.reads, blocked)
    assert "不可用" in tools.get_member_profile("M1")
    assert "夜市周五" not in tools.search_group_memory("夜市")
    blocked = None
    assert "不可读取" in tools.search_group_memory()
    assert "不可读取" in tools.get_member_profile("M1")
    memory.delete_fact("G1", fid)
    assert not memory_reads_valid(memory, "G1", tools.reads, frozenset())


@pytest.mark.parametrize("action", ["correct", "delete"])
async def test_live_member_tool_and_session_invalidation(tmp_path, memory, action):
    h = Harness(limits=QUICK)
    h.orch.clock = h.intake.clock = h.usage.clock = lambda: BASE
    h.orch._base_settings = replace(
        h.settings, memory=MemorySpec(enabled=True), session=SessionSpec(enabled=True)
    )
    prompts, results = [], []

    async def answer(messages, info):
        returned = [p.content for p in messages[-1].parts if isinstance(p, ToolReturnPart)]
        if returned:
            results.extend(returned)
        else:
            prompts.append(prompt_text(messages[-1]))
            if len(prompts) == 2:
                return ModelResponse(
                    parts=[ToolCallPart("get_member_profile", {"member_ref": "M2"})], usage=USAGE
                )
        return ModelResponse(parts=[TextPart("收到")], usage=USAGE)

    cfg = live_config(
        tmp_path,
        lambda: FunctionModel(answer),
        lambda: decision_model(),
        decision_mode="lightweight",
        answer_tools=True,
        memory=memory,
    )
    cfg.knowledge = None
    h.orch.agent = LiveAgent(h.orch, cfg)
    try:
        for i, (uid, question) in enumerate(
            [
                ("88881111", "怎么调试代码"),
                ("U2", "按我的爱好推荐"),
                ("U2", "还有呢"),
                ("U2", "再说说"),
            ]
        ):
            if i == 2:
                memory.upsert_member_profile("G1", "88881111", summary="无关变更")
            if i == 3:
                if action == "delete":
                    memory.delete_member_profile("G1", "U2")
                else:
                    memory.upsert_member_profile("G1", "U2", summary="喜欢阅读")
            event = ev(f"q{i}", user=uid, text=question, t=BASE)
            event["sender"] = {"card": "同名"}
            h.feed(event)
            await h.settle()
            assert h.runs()[f"q{i}"]["state"] == "succeeded"
        assert "开发交流群" in prompts[0] and "M1=" in prompts[0]
        assert "开发交流群" not in prompts[1] and "M2=" in prompts[1]
        assert not any(s in p for s in ("摄影", "私注", "绘画") for p in prompts)
        assert results == ["M2：喜欢绘画"]
        ids = [session_detail(h, f"q{i}")["id"] for i in range(4)]
        assert ids[0] == ids[1] == ids[2] != ids[3]
    finally:
        await h.orch.aclose()
        h.store.close()
