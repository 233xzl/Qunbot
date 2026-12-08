"""Stage 1 tests: read_images tool, long-image slicing, session image fix, cards & Bilibili."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import io
import json
from types import SimpleNamespace

import httpx
from PIL import Image
from pydantic_ai.messages import (
    BinaryContent,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel

from group_agent.cards import is_bilibili, is_short_link, parse_card
from group_agent.config import SessionSpec
from group_agent.forward_material import ForwardMaterial
from group_agent.live_agent import LiveAgent, load_image_parts, render_material
from group_agent.models import Ledger
from group_agent.policy import RuntimeLimits, ToolBudget
from group_agent.replay.runner import run_case
from group_agent.web import SafeHttp, WebTool
from test_live_replay import FakeWeb, USAGE, decision_model, live_config
from test_orchestrator import Harness, ev, wall
from test_web import PUBLIC, FakeClient, fake_resolver


def _png_bytes(w: int = 12, h: int = 12, color: str = "blue") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def test_generic_json_and_xml_cards_and_xxe_guard():
    music_seg = {
        "type": "json",
        "data": {
            "data": json.dumps(
                {
                    "app": "com.tencent.music.lua",
                    "view": "music",
                    "meta": {
                        "music": {
                            "title": "夜曲",
                            "desc": "周杰伦",
                            "jumpUrl": "https://music.example.invalid/1",
                            "tag": "QQ音乐",
                            "preview": "https://p.qpic.cn/cover.jpg",
                        }
                    },
                },
                ensure_ascii=False,
            )
        },
    }
    parsed = parse_card(music_seg)
    assert parsed is not None
    assert parsed["kind"] == "rich"
    assert parsed["title"] == "夜曲"
    assert parsed["desc"] == "周杰伦"
    assert parsed["url"] == "https://music.example.invalid/1"
    assert parsed["source"] == "QQ音乐"
    assert parsed["preview"] == "https://p.qpic.cn/cover.jpg"

    # Generic QQ link icon is stripped from preview.
    generic_news = {
        "type": "json",
        "data": {
            "data": json.dumps(
                {
                    "app": "com.tencent.tuwen.lua",
                    "meta": {
                        "news": {
                            "title": "T",
                            "jumpUrl": "https://example.com",
                            "preview": "https://1.url.cn/tiqq/remind/img/link.png?123",
                        }
                    },
                }
            )
        },
    }
    assert parse_card(generic_news).get("preview") is None

    xml_seg = {
        "type": "xml",
        "data": {
            "data": '<msg serviceID="1" url="https://news.example.invalid/a" brief="[分享]早报">'
            '<item><title>今日早报</title><summary>摘要内容</summary>'
            '<picture cover="https://p.qpic.cn/a.png"/></item>'
            '<source name="日报"/></msg>'
        },
    }
    x = parse_card(xml_seg)
    assert x is not None and x["kind"] == "xml"
    assert x["title"] == "今日早报" and x["desc"] == "摘要内容"
    assert x["url"] == "https://news.example.invalid/a" and x["source"] == "日报"
    assert x["preview"] == "https://p.qpic.cn/a.png"

    xxe_seg = {
        "type": "xml",
        "data": {"data": '<!DOCTYPE foo [<!ENTITY xxe "bar">]><msg><title>&xxe;</title></msg>'},
    }
    assert parse_card(xxe_seg) is None
    assert is_short_link("https://bili2233.cn/xyz") and is_bilibili("https://bili2233.cn/xyz")


async def test_forward_multi_image_deferred_and_cards_expanded(tmp_path):
    img_raw = _png_bytes()
    nodes = [
        {
            "sender": {"user_id": "U1"},
            "message": [
                {"type": "text", "data": {"text": "合集"}},
                *[
                    {"type": "image", "data": {"file": f"img_{i}.png"}}
                    for i in range(13)
                ],
                {
                    "type": "json",
                    "data": {
                        "data": json.dumps(
                            {
                                "app": "com.tencent.tuwen.lua",
                                "meta": {
                                    "news": {
                                        "title": "转发里的卡片",
                                        "jumpUrl": "https://example.com/in-fwd",
                                    }
                                },
                            }
                        )
                    },
                },
            ],
        }
    ]

    async def fetch(key):
        return nodes

    async def read_image(data):
        return img_raw

    anchor = {
        "user_id": "U2",
        "message_id": "a1",
        "message": [{"type": "forward", "data": {"id": "fwd1"}}],
    }
    resolver = ForwardMaterial(fetch, read_image, asyncio.get_running_loop().time() + 5, set())
    await resolver.expand(anchor)
    assert not resolver.gaps

    catalog = {}
    text, attach, stats, _ = render_material(
        [], anchor, "BOT", tmp_path, allow_image_tool=True, catalog_out=catalog
    )
    assert len(attach) == 0  # multi-image forward deferred, not attached upfront
    assert len(catalog) == 13
    assert "[图片13，未附上，可调用 read_images 查看]" in text
    assert "[分享卡片：转发里的卡片｜https://example.com/in-fwd]" in text
    assert stats["image_catalog"]["图片13"]["kind"] == "forward"


def test_load_image_parts_slices_long_screenshots(tmp_path):
    path = tmp_path / "long.png"
    Image.new("RGB", (600, 4000), "white").save(path, format="PNG")
    parts, animated = load_image_parts(path, max_side=1024, high_detail=False)
    assert not animated
    assert len(parts) >= 2
    assert all(p.media_type == "image/jpeg" for p in parts)


def test_read_images_tool_loads_deferred_forward_and_respects_budget(tmp_path):
    raw = _png_bytes(20, 20, "green")
    case = {
        "case_id": "fwd_read_images",
        "environment": {"bot_id": "BOT", "group_id": "G1", "owner_id": "OWNER", "blacklist": []},
        "events": [
            {
                "post_type": "message",
                "message_type": "group",
                "self_id": "BOT",
                "group_id": "G1",
                "user_id": "U1",
                "message_id": "m_1",
                "time": 100,
                "message": [
                    {"type": "image", "data": {"media_ref": {"status": "deferred", "forward_data": {"file": "f1"}}}},
                    {"type": "image", "data": {"media_ref": {"status": "deferred", "forward_data": {"file": "f2"}}}},
                    {"type": "image", "data": {"media_ref": {"status": "deferred", "forward_data": {"file": "f3"}}}},
                ],
            },
            {
                "post_type": "message",
                "message_type": "group",
                "self_id": "BOT",
                "group_id": "G1",
                "user_id": "U2",
                "message_id": "m_2",
                "time": 110,
                "message": [
                    {"type": "reply", "data": {"id": "m_1"}},
                    {"type": "at", "data": {"qq": "BOT"}},
                    {"type": "text", "data": {"text": "看下第2和第3张图"}},
                ],
            },
        ],
        "anchor": {"message_id": "m_2"},
    }
    seen_messages = []

    def answer(messages, info):
        seen_messages.append(messages)
        tool_names = {t.name for t in info.function_tools}
        assert "read_images" in tool_names
        if len(seen_messages) == 1:
            return ModelResponse(
                parts=[ToolCallPart("read_images", {"image_ids": ["2", "图片3"]}, "c1")],
                usage=USAGE,
            )
        if len(seen_messages) == 2:
            # Verify BinaryContent reached the second turn via UserPromptPart.
            binaries = [
                c
                for m in messages
                for p in m.parts
                if isinstance(p, UserPromptPart) and isinstance(p.content, list)
                for c in p.content
                if isinstance(c, BinaryContent)
            ]
            assert len(binaries) == 2
            # Try exceeding budget of 2.
            return ModelResponse(
                parts=[ToolCallPart("read_images", {"image_ids": ["图片1"]}, "c2")],
                usage=USAGE,
            )
        returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        assert "已用完" in str(returns[-1].content)
        return ModelResponse(parts=[TextPart("看到了第2和第3张图。")], usage=USAGE)

    def factory(replay):
        replay.media = SimpleNamespace(forward_image=lambda data: asyncio.sleep(0, result=raw))
        cfg = live_config(
            tmp_path,
            lambda: FunctionModel(answer),
            lambda: decision_model({"route": "chat", "should_clarify": False, "reason": "x"}),
            ledger=Ledger(1),
            answer_tools=True,
            web_client=FakeWeb(),
            answer_thinking="LOW",
            time_rule=False,
        )
        return LiveAgent(replay, cfg)

    result = run_case(case, "B", RuntimeLimits(image_reads=2), agent_factory=factory)
    assert result["runs"][0]["state"] == "sent"
    assert any(c["name"] == "read_images" and c["status"] == "ok" for c in result["runs"][0]["tool_calls"])


async def test_session_quoted_earlier_unattached_image_is_not_skipped(tmp_path):
    img_path = tmp_path / "pic.png"
    img_path.write_bytes(_png_bytes())
    h = Harness(limits=RuntimeLimits(group_min_interval_seconds=0, group_per_minute=1000))
    h.orch.media_root = tmp_path
    h.orch._base_settings = replace(
        h.settings, session=SessionSpec(enabled=True, max_new_messages=20)
    )
    seen_parts = []

    def gemini():
        async def fn(messages, info):
            seen_parts.append(messages)
            return ModelResponse(parts=[TextPart("收到")], usage=USAGE)

        return FunctionModel(fn)

    cfg = live_config(
        tmp_path,
        gemini,
        lambda: FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("备用")], usage=USAGE)),
        decision_mode="lightweight",
        answer_tools=True,
        web_client=FakeWeb(),
    )
    h.orch.agent = LiveAgent(h.orch, cfg)
    t = int(wall())
    h.feed(ev("q1", user="U1", text="第一问", t=t))
    await h.settle()
    # Background image posted after q1 -> enters q2 as _session_only (not auto-attached).
    h.feed(
        {
            "post_type": "message",
            "message_type": "group",
            "self_id": "BOT",
            "group_id": "G1",
            "user_id": "U2",
            "message_id": "bg_img",
            "time": t + 1,
            "message": [{"type": "image", "data": {"file": "pic.png"}}],
        }
    )
    seq_bg = h.orch.store.lookup("BOT", "G1", "bg_img")["seq"]
    h.orch.store.add_media_slots(seq_bg, [(0, 100)], t + 1)
    assert h.orch.store.attach_media(
        seq_bg,
        0,
        {"sha256": "x" * 64, "mime": "image/png", "bytes": 100, "width": 12, "height": 12, "path": "pic.png"},
        t + 1,
    )
    h.feed(ev("q2", user="U1", text="第二问", t=t + 2))
    await h.settle()
    # Now q3 directly quotes bg_img! It MUST attach the image even though bg_img is in session.known.
    h.feed(
        {
            "post_type": "message",
            "message_type": "group",
            "self_id": "BOT",
            "group_id": "G1",
            "user_id": "U3",
            "message_id": "q3",
            "time": t + 3,
            "message": [
                {"type": "reply", "data": {"id": "bg_img"}},
                {"type": "at", "data": {"qq": "BOT"}},
                {"type": "text", "data": {"text": "看看这张图"}},
            ],
        }
    )
    await h.settle()
    last_req = seen_parts[-1][-1]
    binaries = [
        c
        for p in last_req.parts
        if isinstance(p, UserPromptPart) and isinstance(p.content, list)
        for c in p.content
        if isinstance(c, BinaryContent)
    ]
    assert len(binaries) == 1


def test_bilibili_detail_enrichment_and_non_video_fallback():
    registered = []

    def handler(request):
        if request.url.host == "b23.tv" and request.url.path == "/vid":
            return httpx.Response(302, headers={"location": "https://www.bilibili.com/video/BV1xx411c7mD"})
        if request.url.host == "b23.tv" and request.url.path == "/opus":
            return httpx.Response(302, headers={"location": "https://www.bilibili.com/opus/999"})
        if request.url.path == "/x/web-interface/view/detail":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "View": {
                            "aid": 12345,
                            "bvid": "BV1xx411c7mD",
                            "title": "测试视频",
                            "desc": "",
                            "owner": {"name": "UP主"},
                            "pubdate": 1762560000,
                            "duration": 65,
                            "pic": "http://i0.hdslb.com/bfs/archive/cover.jpg",
                            "pages": [{"part": "第一P"}, {"part": "第二P"}],
                            "stat": {"view": 1000, "like": 88, "reply": 12},
                        },
                        "Tags": [{"tag_name": "科普"}, {"tag_name": "教程"}],
                    },
                },
            )
        if request.url.path == "/x/v2/reply":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "upper": {"top": {"content": {"message": "置顶省流：核心结论"}}},
                        "replies": [{"like": 500, "content": {"message": "热评总结内容"}}],
                    },
                },
            )
        raise AssertionError(str(request.url))

    resolver = fake_resolver(
        {**PUBLIC, "www.bilibili.com": ["104.16.0.10"], "api.bilibili.com": ["104.16.0.11"]}
    )
    tool = WebTool(
        client=FakeClient(),
        http=SafeHttp(resolver=resolver, transport=httpx.MockTransport(handler)),
        budget=ToolBudget(RuntimeLimits()),
        remaining=lambda: 100.0,
        on_cover_image=lambda url, role: registered.append((url, role)) or "图片1",
    )
    info = asyncio.run(tool.read_link("https://b23.tv/vid"))
    assert info["tags"] == ["科普", "教程"]
    assert info["pages"] == ["第一P", "第二P"]
    assert registered == [("https://i0.hdslb.com/bfs/archive/cover.jpg", "B站视频《测试视频》封面")]
    mat = tool.material()
    assert "科普、教程" in mat and "第一P；第二P" in mat
    assert "置顶省流：核心结论" in mat and "[500赞] 热评总结内容" in mat
    assert "UP主未填写简介" in mat and "图片1" in mat

    # Non-video Bilibili short link falls back to web.fetch instead of dropping.
    page = asyncio.run(tool.read_link("https://b23.tv/opus"))
    assert page is not None and "正文" in page["content"]
