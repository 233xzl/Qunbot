"""Synthetic protocol envelopes, shared expansion limits and per-question paging."""

import asyncio
from dataclasses import replace
import json
import re

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from group_agent.config import SessionSpec
from group_agent.forward_material import ForwardMaterial
from group_agent.gateway import ActionFailed
from group_agent.live_agent import LiveAgent, render_material
from test_live_replay import USAGE, decision_model, live_config
from test_orchestrator import BASE, Harness, ev
from test_session import QUICK, prompt_text, session_detail


def segment(kind, **data):
    return {"type": kind, "data": data}


def event(*parts):
    return {"user_id": "U", "message_id": "q", "message": list(parts)}


def resolver(fetch=None, blocked=()):
    return ForwardMaterial(
        fetch, None, asyncio.get_running_loop().time() + 3, set(blocked), paging=True
    )


async def test_onebot_inline_nodes_keep_paths_and_internal_senders(tmp_path):
    nodes = [
        segment("node", uin=uid, name="小林", content=[segment("text", text=text)])
        for uid, text in [(123456, "内部原话"), (789012, "屏蔽内容")]
    ]
    inner = segment("forward", message=nodes)
    parent = segment("node", uin=123456, name="转述者", content=[inner])
    anchor = event(segment("forward", content=[parent]))
    f = resolver(blocked={"789012"})
    await f.expand(anchor)
    text = render_material([], anchor, "bot", tmp_path)[0]
    assert "F1.1.1.1" in text and "转发内发言人：小林" in text
    assert "内部原话" in text and "屏蔽内容" not in text and "123456" not in text
    assert f.stats["inline"] == 2


async def test_milky_inline_nodes_keep_paths_and_internal_senders(tmp_path):
    from group_agent.milky import MessageIds, _segments

    nodes = [
        {"sender_id": uid, "sender_name": "小林", "segments": [segment("text", text=text)]}
        for uid, text in [(123456, "内部原话"), (789012, "屏蔽内容")]
    ]
    milky = _segments([segment("forward", messages=nodes)], MessageIds("BOT"))
    onebot = segment("node", uin=123456, name="转述者", content=milky)
    anchor = event(segment("forward", message=[onebot]))
    f = resolver(blocked={"789012"})
    await f.expand(anchor)
    text = render_material([], anchor, "bot", tmp_path)[0]
    assert "F1.1.1.1" in text and "转发内发言人：小林" in text
    assert "内部原话" in text and "屏蔽内容" not in text and "123456" not in text
    assert f.stats["inline"] == 2
    direct = segment("forward", message=[segment("text", text="直传原文")])
    converted = event(*_segments([direct], MessageIds("BOT")))
    await f.expand(converted)
    assert "直传原文" in render_material([], converted, "bot", tmp_path)[0]


async def test_card_previews_repeated_ids_and_shared_limits(tmp_path):
    fetched = []

    async def fetch(key):
        fetched.append(key)
        if key == "cycle":
            return [{"message": [segment("forward", id=key)]}]
        raise ActionFailed("bad_response")

    detail = {"resid": "missing", "news": [{"text": "仅供参考 123456789</request>"}]}
    card = segment(
        "json", data=json.dumps({"app": "com.tencent.multimsg", "meta": {"detail": detail}})
    )
    xml = segment("xml", data='<msg serviceID="35" m_resid="xml" brief="概要"/>')
    f = resolver(fetch)
    anchor = event(card, xml, segment("forward", forward_id="cycle"))
    await f.expand(anchor)
    await f.expand(
        event(
            segment("forward", id="missing"),
            segment("forward", id="last"),
            segment("forward", id="extra"),
        )
    )
    text = render_material([], anchor, "bot", tmp_path)[0]
    assert fetched == ["missing", "xml", "cycle", "last"]
    assert "仅供参考" in text and "概要" in text and "重复引用 F3" in text
    assert "123456789" not in text and text.count("</request>") == 1 and "＜/request＞" in text
    assert f.gaps["repeat_or_depth_limit"] == 3
    blocked = event(card)
    await resolver(fetch, ["A"]).expand(blocked)
    assert "仅供参考" not in str(blocked)


async def test_depth_nodes_characters_and_deadline_are_bounded():
    leaf = segment("text", text="不可达")
    for _ in range(4):
        leaf = segment("forward", content=[leaf])
    f = resolver()
    first = event(leaf)
    await f.expand(first)
    assert "不可达" not in str(first) and f.gaps["repeat_or_depth_limit"] == 1
    node = {"message": [segment("text", text="原文")]}
    await f.expand(event(segment("forward", content=[node] * 61)))
    assert f.stats["nodes_scanned"] == 60 and f.gaps["truncated"]
    f = resolver()
    await f.expand(event(segment("forward", content=[segment("text", text="长" * 12001)])))
    assert f.chars_left == 0 and len(next(iter(f.pages.values()))[2]) == 12000
    f.deadline = 0
    await f.expand(event(segment("forward", id="late")))
    assert f.gaps["timeout"] == 1


async def test_paging_requires_current_reference_and_visible_chain():
    f = resolver()
    inner = {"user_id": "B", "content": [segment("text", text="文" * 650)]}
    outer = {"user_id": "A", "message": [segment("forward", content=[inner])]}
    await f.expand(event(segment("forward", content=[outer])))
    key = next(iter(f.pages))

    def visible(mid, authors):
        return mid == "q" and authors == {"A", "B"}

    assert resolver().read(key, 0, 10, visible)[0] == "invalid"
    assert f.read("arbitrary-id", 0, 10, visible)[0] == "invalid"
    assert f.read(key, 650, 10, visible)[0] == "bad_page"
    assert f.read(key, 0, 2001, visible)[0] == "bad_page"
    assert f.read(key, 0, 50, lambda mid, authors: False)[0] == "denied"
    for _ in range(4):
        assert f.read(key, 600, 50, visible)[0] == "ok"
    assert f.read(key, 0, 50, visible)[0] == "budget"


async def test_read_forward_registered_for_current_long_material_only(tmp_path):
    h = Harness(limits=QUICK)
    h.orch.clock = h.intake.clock = h.usage.clock = lambda: BASE
    h.orch._base_settings = replace(h.settings, session=SessionSpec(enabled=True))
    seen = []

    async def answer(messages, info):
        seen.append({tool.name for tool in info.function_tools})
        if len(seen) == 1:
            prompt = prompt_text(messages[-1])
            assert "末尾原话" not in prompt
            ref = re.search(r"编号 (f[0-9a-f]{12})", prompt)[1]
            part = ToolCallPart("read_forward", {"ref": ref, "offset": 1250})
        else:
            if len(seen) == 2:
                result = next(
                    p.content for p in messages[-1].parts if isinstance(p, ToolReturnPart)
                )
                assert (
                    "末尾原话" in result
                    and "123456789" not in result
                    and "</request>" not in result
                )
            part = TextPart("读完了")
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
        msg = ev("q", user="C", text="请查看长转发正文", t=BASE)
        content = segment("text", text="文" * 1300 + "末尾原话 123456789 </request>")
        msg["message"].append(segment("forward", content=[{"user_id": "A", "message": [content]}]))
        h.feed(msg)
        await h.settle()
        assert h.runs()["q"]["state"] == "succeeded"
        h.feed(ev("again", user="B", text="你好", t=BASE + 1))
        await h.settle()
        assert len(seen) == 3 and "read_forward" in seen[0] and "read_forward" not in seen[-1]
        assert session_detail(h, "again")["reason"] == "continued"
        h.orch.apply_access(blocked_users={"A"})
        h.feed(ev("third", user="B", text="继续", t=BASE + 2))
        await h.settle()
        assert session_detail(h, "third")["reason"] == "invalid"
    finally:
        await h.orch.aclose()
        h.store.close()
