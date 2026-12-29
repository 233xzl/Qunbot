"""0.9.0 boundaries with synthetic pictures, generated files and in-memory transports."""

import asyncio
import base64
import io
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
from PIL import Image
from pydantic_ai import BinaryContent
from pydantic_ai.messages import ToolCallPart, ToolReturnPart, TextPart, ModelResponse
from pydantic_ai.models.function import FunctionModel
import pytest

from group_agent.attachments import gif_frames, parse_attachment
from group_agent.config import Settings
from group_agent.contracts import Message, FallbackModel
from group_agent.live_agent import LiveAgent
from group_agent.media import MediaUnavailable
from group_agent.media_tools import MediaTools
from group_agent.models import BoundCall, Ledger, ModelCallError
from group_agent.policy import RuntimeLimits
from group_agent.web import DeepSeekWebClient, WebBackends, WebCredentials, HttpResult
from test_gemini_search import FakeGenai, GROUNDED, make_client, make_tool
from test_live_replay import live_config, USAGE
from test_live_send import LiveHarness, ev
from test_model_tools import tool_model


def picture():
    data = io.BytesIO()
    Image.new("RGB", (16, 16), "orange").save(data, "PNG")
    return data.getvalue()


@pytest.mark.parametrize("ignore_close", [False, True])
async def test_batch_limit_preserves_ids_and_does_not_fall_back(ignore_close):
    calls = []

    async def write():
        calls.append("side effect")

    def model(messages, info):
        calls.append("model")
        if not info.function_tools:
            assert {
                p.tool_call_id for m in messages for p in m.parts if isinstance(p, ToolReturnPart)
            } == {"one", "two"}
            if not ignore_close:
                return ModelResponse(parts=[TextPart("总结")], usage=USAGE)
        return ModelResponse(
            parts=[ToolCallPart("write", {}, name) for name in ("one", "two")], usage=USAGE
        )

    sink = []
    runner = BoundCall(
        tool_model(model), "answer", "i", ["p"], lambda: 20, sink, tools=[write], max_tool_calls=1
    )
    chain = FallbackModel(runner, runner)
    if ignore_close:
        with pytest.raises(ModelCallError, match="loop_limit"):
            await chain.run(None)
    else:
        assert await chain.run(None) == "总结"
    assert calls == ["model", "model"] and len(chain.attempts) == 1
    assert sink[0].finish_reason == "batch_limit" and sink[0].rounds[0]["rejected"] == 2


async def test_concurrent_web_material_isolation_and_one_settlement():
    calls = []

    async def search(q, t):
        calls.append(q)
        await asyncio.sleep(0.02 if q == "alpha" else 0)
        return [
            dict(title=q, url="https://example.org/" + q, site="", date="", summary="result-" + q)
        ]

    ledger = Ledger(1)
    web = make_tool(SimpleNamespace(search=search), ledger=ledger)
    a, b, c = await asyncio.gather(*(web.invoke(web.search, q) for q in ("alpha", "beta", "alpha")))
    for item in [a, c]:
        assert "result-alpha" in item and "beta" not in item
    assert "result-beta" in b and "alpha" not in b
    assert calls == ["alpha", "beta"] and len(web.evidence) == 2
    assert ledger.pending == 0 and len(ledger.records) == 2
    assert len({c["invocation"] for c in web.calls}) == 3


async def test_last_search_can_recover_once_but_visual_never_reroutes():
    fake = FakeGenai(GROUNDED)
    client, _ = make_client(fake)

    async def empty(query, timeout):
        return []

    tool = make_tool(
        WebBackends(SimpleNamespace(search=empty), None, client),
        limits=RuntimeLimits(web_searches=1),
    )
    assert await tool.search("q")
    assert tool.calls[-1]["reserve"] and not tool.budget.left["reserve"]
    assert not await tool.search("new") and len(fake.calls) == 1
    tool = make_tool(client)
    assert await tool.search("q", image=b"jpeg")
    assert fake.calls[-1]["contents"][1].inline_data.data == b"jpeg"
    assert await tool.search("no", image=b"img")
    assert not await make_tool(WebBackends(SimpleNamespace(search=empty), None, client)).search(
        "q", image=b"img"
    )
    assert len(fake.calls) == 3


def media(question, limits, web=None, segments=()):
    settings = Settings(bot_id="10000", runtime=limits)
    host = SimpleNamespace(settings=settings, forward_visible=lambda trace, mid, users: True)
    m = Message(
        "10000", "20000", "m", "30000", ({"type": "text", "data": {"text": question}}, *segments)
    )
    state = SimpleNamespace(web=web, prior_events=[])
    return MediaTools(host, SimpleNamespace(tool_calls=[]), m, state, {}, {}, limits)


async def test_image_search_scoped_references_preview_and_revocation():
    posts = []

    def api(req):
        posts.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://example.org/article",
                        "title": "候选",
                        "image": {
                            "url": "https://example.org/img",
                            "thumbnail_url": "https://example.org/thumb",
                        },
                    }
                ]
            },
        )

    limits = RuntimeLimits(image_searches=2, send_search_image=1)
    client = DeepSeekWebClient(WebCredentials("fake"), httpx.MockTransport(api))
    web = make_tool(client, limits=limits)
    session = media("帮我找原图并发给我一张图", limits, web)
    session.catalog["图片1"] = dict(kind="bytes", mid="m", content=picture())
    session.catalog["图片2"] = dict(kind="bytes", mid="context", content=picture())
    assert isinstance(await session.image_search(image_id="图片2"), str)
    assert isinstance(await session.image_search(image_id="图片1", region=[0, 0, 1, 2]), str)
    assert not posts
    hits = await session.image_search("样本", "图片1", [0, 0, 1, 1])
    tag = hits["candidates"][0]["image"]
    assert posts[0]["type"] == "image_to_image" and posts[0]["image"]["region"]["x_max"] == 1
    assert base64.b64decode(posts[0]["image"]["base64"]).startswith(b"\xff\xd8")
    assert "请先" in await session.select_image(tag)

    async def get(url, timeout):
        assert url.endswith("thumb")
        return HttpResult(url, 200, picture(), False)

    session.image_client.get = get
    await session.prefetch([tag], False)
    session.loaded[tag] = "normal"
    entry = session.catalog[tag]
    assert await session.select_image(tag) == "无法发送该候选图。"
    entry["viewed"] = entry["raw_bytes"]
    assert "选中" in await session.select_image(tag)
    assert session.outgoing.permitted() and session.outgoing.data == entry["viewed"]
    await session.image_search(query="文字")
    await session.image_search(query="文字")
    assert len(posts) == 2 and posts[1]["type"] == "text_to_image" and "image" not in posts[1]
    assert web.budget.left["read"] == 5 and web.budget.left["image"] == 0
    session.host.forward_visible = lambda *args: False
    assert not session.outgoing.permitted() and not session.still_allowed()


async def test_default_avatar_end_to_end(tmp_path, monkeypatch):
    downloads = []

    async def download(url, *args):
        downloads.append(url)
        return picture()

    monkeypatch.setattr("group_agent.media_tools.download_qq", download)
    calls = []

    async def answer(messages, info):
        names = {t.name for t in info.function_tools}
        calls.append(names)
        if len(calls) == 1:
            assert "get_avatar" in names and "image_search" not in names
            return ModelResponse(
                parts=[ToolCallPart("get_avatar", {"target": "self"}, "face")], usage=USAGE
            )
        parts = [
            p for m in messages for p in m.parts if isinstance(getattr(p, "content", None), list)
        ]
        assert any(
            isinstance(i, BinaryContent) and i.media_type.startswith("image/")
            for p in parts
            for i in p.content
        )
        return ModelResponse(parts=[TextPart("橙色头像")], usage=USAGE)

    cfg = live_config(
        tmp_path,
        lambda: FunctionModel(answer),
        lambda: None,
        decision_mode="lightweight",
        answer_tools=True,
    )
    h = LiveHarness()
    h.orch.agent = LiveAgent(h.orch, cfg)
    h.feed(ev("q", user="30000", text="评价我的头像"))
    await h.settle()
    assert h.outbound().get("q", {}).get("text") == "橙色头像", (calls, h.runs()["q"]["detail"])
    assert len(downloads) == 1 and "nk=30000" in downloads[0]
    detail = h.runs()["q"]["detail"]
    assert "qlogo" not in detail and "get_avatar:ok" in detail
    assert json.loads(detail)["live"]["remaining_tools"]["image_reads"] == 7


async def test_other_avatars_are_scoped_to_the_current_request(monkeypatch):
    downloads = []

    async def download(url, *args):
        downloads.append(url)
        return picture()

    async def read(tags):
        return tags[0]

    monkeypatch.setattr("group_agent.media_tools.download_qq", download)
    session = media(
        "看看群头像、你的头像和这位群友的头像",
        RuntimeLimits(),
        segments=({"type": "at", "data": {"qq": "40000"}},),
    )
    session.read_images = read
    for n, target in enumerate(("group", "bot", "at1"), 1):
        assert await session.get_avatar(target) == f"图片{n}"
    assert "/gh/20000/" in downloads[0] and "nk=10000" in downloads[1]
    assert "nk=40000" in downloads[2]
    assert "无法" in await session.get_avatar("at2")
    assert "无法" in await session.get_avatar("50000")
    assert len(downloads) == 3 and not session.upload_intent


async def test_consent_and_attachment_recheck(monkeypatch):
    limits = RuntimeLimits(
        avatar_others=0, media_documents=1, image_searches=2, send_search_image=1
    )
    session = media(
        "不要搜图，只评价我的头像",
        limits,
        make_tool(None),
        ({"type": "file", "data": {"file": "demo.pdf"}},),
    )
    assert not session.search_intent and not session.send_intent
    assert "无法" in await session.get_avatar("at2")
    assert "无法" in await session.get_avatar("group")
    assert "无法" in await session.read_attachment("附件1")
    session.native = True

    async def fetch(*args):
        session.host.forward_visible = lambda *args: False
        return pdf()

    monkeypatch.setattr("group_agent.media_tools.fetch_attachment", fetch)
    assert "revoked" in await session.read_attachment("附件1")
    assert not session.cached_parts


def pdf():
    from pypdf import PdfWriter

    f = io.BytesIO()
    doc = PdfWriter()
    doc.add_blank_page(90, 90)
    doc.write(f)
    return f.getvalue()


def test_native_media_and_gif_boundaries():
    import pysilk

    limits = RuntimeLimits(media_audio=1, media_documents=1, media_video=1, media_gif=1)
    f = io.BytesIO()
    pysilk.encode(io.BytesIO(bytes(96000)), f, 24000, 24000)
    voice = parse_attachment(f.getvalue(), "record", limits)
    assert voice.content.startswith(b"RIFF") and voice.binary().media_type == "audio/wav"
    with pytest.raises(MediaUnavailable, match="duration"):
        parse_attachment(f.getvalue(), "record", replace(limits, media_audio_seconds=1))
    assert parse_attachment(pdf(), "file", limits).mime == "application/pdf"
    with pytest.raises(MediaUnavailable, match="disabled"):
        parse_attachment(pdf(), "file", RuntimeLimits())
    f = io.BytesIO()
    img = Image.new("RGB", (32, 32), "blue")
    img.save(
        f, "GIF", save_all=True, append_images=[Image.new("RGB", (32, 32), "green")], duration=200
    )
    assert [n for n, _ in gif_frames(f.getvalue(), limits)] == [0, 200]
    video = sample_video()
    assert parse_attachment(video, "video", limits).mime == "video/mp4"
    with pytest.raises(MediaUnavailable, match="duration"):
        parse_attachment(video, "video", replace(limits, media_video_seconds=1))


def sample_video():
    import av

    img = Image.new("RGB", (32, 32), "blue")
    f = io.BytesIO()
    with av.open(f, mode="w", format="mp4") as writer:
        stream = writer.add_stream("mpeg4", rate=1)
        stream.codec_context.width = stream.codec_context.height = 32
        for frame in [av.VideoFrame.from_image(img), av.VideoFrame.from_image(img), None]:
            for packet in stream.encode(frame):
                writer.mux(packet)
    return f.getvalue()


async def test_gemini_attachment_round_trip(monkeypatch):
    """Exercise Google request validation and serialization before the mocked HTTP boundary."""
    from google import genai
    from google.genai import types
    from pydantic_ai import Agent, ToolReturn
    from pydantic_ai.models.google import GoogleModel
    from pydantic_ai.providers.google_cloud import GoogleCloudProvider

    from group_agent.attachments import Attachment
    from group_agent.models import _input_token_bound

    client = genai.Client(vertexai=True, api_key="offline-test")
    model = GoogleModel("gemini-helium", provider=GoogleCloudProvider(client=client))
    requests = []
    samples = [
        parse_attachment(sample_video(), "video", RuntimeLimits(media_video=1)),
        Attachment(b"audio", "audio/wav", 1400),
        Attachment(pdf(), "application/pdf", 1600),
        Attachment(picture(), "image/png", 1500),
    ]

    async def read_attachment():
        return ToolReturn(return_value="ok", content=[sample.binary() for sample in samples])

    async def transport(method, path, body, options):
        requests.append(body)
        part = (
            {"functionCall": {"name": "read_attachment", "args": {}}}
            if len(requests) == 1
            else {"text": "done"}
        )
        result = {
            "candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}]
        }
        return types.HttpResponse(headers={}, body=json.dumps(result))

    monkeypatch.setattr(client._api_client, "async_request", transport)
    try:
        result = await Agent(model, tools=[read_attachment]).run("Read the attachments")
    finally:
        await client.aio.aclose()
        client.close()

    assert result.output == "done" and len(requests) == 2
    parts = [p for content in requests[1]["contents"] for p in content["parts"]]
    assert not any("videoMetadata" in p or "video_metadata" in p for p in parts)
    assert "qunbot_tokens" not in json.dumps(requests)
    inline = [p["inlineData"] for p in parts if "inlineData" in p]
    assert [
        (p.get("mimeType") or p["mime_type"], base64.urlsafe_b64decode(p["data"])) for p in inline
    ] == [(a.mime, a.content) for a in samples]
    for sample in samples[:3]:
        assert _input_token_bound(sample.binary()) == sample.tokens


async def test_google_request_validation_releases_reservation():
    from google.genai import types
    from test_model_tools import tool_model

    def fail_before_http(messages, info):
        types._GenerateContentParameters.model_validate(
            {"contents": [{"parts": [{"video_metadata": {"qunbot_tokens": 123}}]}]}
        )

    model = tool_model(fail_before_http)
    with pytest.raises(ModelCallError) as err:
        await model.generate("answer", "test", ["input"], 10)
    assert err.value.record.failure_phase == "request_validation"
    assert err.value.record.usage.requests == 0
    assert model.ledger.spent == model.ledger.pending == 0


async def test_published_group_media_overrides_and_rollback(tmp_path):
    from test_config_service import draft
    from group_agent.config_service import ConfigService, load_bundle
    from group_agent.config import ConfigError

    store = ConfigService(tmp_path / "history")
    initial = store.publish(draft(tmp_path), None)
    settings = load_bundle(store.root).settings
    assert settings.runtime.avatar_self and settings.runtime.avatar_others
    assert not settings.runtime.image_searches
    new = store.publish(
        draft(
            tmp_path,
            """[web]
image_search = "deepseek"
[group_profiles.A]
enabled = true
[group_profiles.A.runtime]
avatar_others = 0
media_audio = 1
image_searches = 2
tool_concurrency = 1
""",
        ),
        initial["revision"],
    )
    settings = load_bundle(store.root).settings
    a = settings.for_group("A").limits
    assert a.avatar_self and not a.avatar_others
    assert a.media_audio and a.image_searches == 2 and a.tool_concurrency == 1
    assert settings.for_group("B").limits == RuntimeLimits()
    store.rollback(initial["revision"], new["revision"])
    assert load_bundle(store.root).settings.for_group("A").limits == RuntimeLimits()
    with pytest.raises(ConfigError, match="image_searches"):
        load_bundle(draft(tmp_path, "[group_profiles.A.runtime]\nimage_searches = 8\n"))


async def test_mixed_image_reply_from_model_through_outbox(tmp_path, monkeypatch):
    from group_agent.gateway import SendResult
    from group_agent.web import SafeHttp

    def api(req):
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "示例",
                        "url": "https://example.org/page",
                        "image": {"url": "https://example.org/preview"},
                    }
                ]
            },
        )

    async def download(self, url, timeout):
        assert url == "https://example.org/preview"
        return HttpResult(url, 200, picture(), False)

    monkeypatch.setattr(SafeHttp, "get", download)
    client = DeepSeekWebClient(WebCredentials("fake"), httpx.MockTransport(api))
    plan = [
        ("image_search", {"query": "星空"}),
        ("read_images", {"image_ids": ["图片1"]}),
        ("select_image", {"image_id": "图片1"}),
    ]

    async def answer(messages, info):
        if plan:
            name, args = plan.pop(0)
            assert name in {t.name for t in info.function_tools}
            return ModelResponse(parts=[ToolCallPart(name, args, name)], usage=USAGE)
        return ModelResponse(parts=[TextPart("来源 https://example.org/page")], usage=USAGE)

    cfg = live_config(
        tmp_path,
        lambda: FunctionModel(answer),
        lambda: None,
        decision_mode="lightweight",
        answer_tools=True,
        web_client=client,
    )

    class Channel:
        calls = []

        async def send_group_msg(self, group, segments, *, before_write=None, **kw):
            self.calls.append(segments)
            assert before_write is not None and await before_write()
            return SendResult("sent", "100")

    limits = RuntimeLimits(image_searches=2, send_search_image=1)
    h = LiveHarness(limits=limits, channel=Channel())
    h.orch._base_settings = replace(h.settings, runtime=limits)
    h.orch.agent = LiveAgent(h.orch, cfg)
    h.feed(ev("q", user="30000", text="帮我搜一张星空图并发给我一张图"))
    await h.settle()
    detail = h.runs()["q"]["detail"]
    assert len(h.channel.calls) == 1 and not plan, detail
    assert [p["type"] for p in h.channel.calls[0]] == ["reply", "text", "image"], detail
    assert h.outbound()["q"]["state"] == "sent"
    assert "base64" not in detail and "example.org" not in detail


async def test_quoted_document_only_reaches_google_as_binary(tmp_path, monkeypatch):
    downloads = []

    async def fetch(api, group, kind, data, cap):
        downloads.append(kind)
        return pdf()

    monkeypatch.setattr("group_agent.media_tools.fetch_attachment", fetch)

    async def answer(messages, info):
        if not downloads:
            assert "附件1" in str(messages)
            return ModelResponse(
                parts=[ToolCallPart("read_attachment", {"attachment_id": "附件1"}, "file")],
                usage=USAGE,
            )
        assert "application/pdf" in str(messages)
        return ModelResponse(parts=[TextPart("空白页")], usage=USAGE)

    cfg = live_config(
        tmp_path,
        lambda: FunctionModel(answer),
        lambda: None,
        decision_mode="lightweight",
        answer_tools=True,
    )
    limits = RuntimeLimits(media_documents=1)
    h = LiveHarness(limits=limits)
    h.orch._base_settings = replace(h.settings, runtime=limits)
    h.orch.agent = LiveAgent(h.orch, cfg)
    document = ev("doc", at=False)
    document["message"] = [{"type": "file", "data": {"file": "example.pdf", "file_id": "example"}}]
    h.feed(document)
    h.feed(ev("q", user="30000", text="读一下这个文件", reply="doc"))
    await h.settle()
    assert downloads == ["file"] and h.outbound()["q"]["text"] == "空白页", h.runs()["q"]["detail"]


async def test_record_cache_comes_from_gateway_only(tmp_path):
    import wave
    from group_agent.attachments import fetch_attachment

    path = tmp_path / "clip.wav"
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, 24000, 0, "NONE", ""))
        out.writeframes(bytes(4800))

    async def source(key):
        return None, str(path)

    api = SimpleNamespace(record_source=source)
    assert await fetch_attachment(api, "A", "record", {"file": "voice"}, 10000) == path.read_bytes()
    with pytest.raises(MediaUnavailable):
        await fetch_attachment(api, "A", "record", {"file": str(path)}, 10000)
    with pytest.raises(MediaUnavailable):
        await fetch_attachment(api, "A", "record", {"file": "voice"}, 100)


async def test_permissions_can_stop_submission_after_file_read():
    seen = []

    async def read():
        seen.append("read")
        return "attached"

    def fn(messages, info):
        seen.append("model")
        return ModelResponse(parts=[ToolCallPart("read", {}, "read")], usage=USAGE)

    model = tool_model(fn)
    with pytest.raises(ModelCallError, match="media_revoked"):
        await model.generate(
            "answer", "i", ["p"], 10, tools=[read], request_check=lambda: "read" not in seen
        )
    assert seen == ["model", "read"] and model.ledger.pending == 0


async def test_no_send_is_separate_from_search():
    from group_agent.persona import ANSWER_INSTRUCTIONS, for_tools

    limits = RuntimeLimits(image_searches=2, send_search_image=1)
    session = media("帮我搜图，别发图，只要链接", limits, make_tool(None))
    assert session.search_intent and not session.send_intent
    assert not media("评价我的头像", limits).upload_intent
    bound = for_tools(ANSWER_INSTRUCTIONS, {"image_search", "select_image", "read_images"})
    assert "明确要求发图时用 select_image 选一张看过的图。" in bound
    assert "附来源页" not in bound and "提供链接" not in bound
    assert "注明来源" not in (session.select_image.__doc__ or "")
