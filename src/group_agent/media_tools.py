"""Request-scoped tools. Resolve model-visible handles only against this question."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
import io
import re
from urllib.parse import urlsplit

from collections.abc import Callable

from .attachments import (
    attachment_flag,
    download_qq,
    fetch_attachment,
    gif_frames,
    parse_attachment,
)
from .materials import neutralize
from .media import MAX_IMAGE_BYTES, MediaUnavailable
from .web import SafeHttp, check_url


@dataclass
class SelectedImage:
    data: bytes
    permitted: Callable[[], bool]


# Passed only around the already-authorized answer publisher. Never persisted.
reply_image = ContextVar("reply_image", default=None)
FIND = re.compile(
    r"搜(?!到过|到的)|查(?:找|一下|下|查|证|图|询|看.{0,5}来源)|找(?!到|了)|出处|原图|来源|画师|同款|核实|求图|识图|search|source|find|lookup",
    re.I,
)
SEND = re.compile(
    r"(?:发给我|发我|来一张|来张|贴一张|贴张|求一张|传给我|给我一张|发一张|发张|发个).{0,12}(?:图|照片|壁纸|头像)"
    r"|(?:发|贴|求)(?:原图|图|照片|壁纸)|(?:图|壁纸|照片).{0,5}发(?:给我|一下|来|过来|到群)"
    r"|send.{0,16}(?:image|photo|picture)",
    re.I,
)
DENY = re.compile(
    r"(?:不要|别|不准|禁止|不用|无需|不许|不能).{0,10}(?:查|搜|上传|联网|外传|找|发给.{0,8}平台)|do not|don't",
    re.I,
)


NO_SEND = re.compile(r"(?:不(?:用|要|许|准|能)?|别|禁止|无需).{0,8}(?:发|贴|传|给图)|只要链接")


def jpeg(data, side=1600):
    from PIL import Image

    with Image.open(io.BytesIO(data)) as pic:
        if pic.width * pic.height > 25_000_000:
            raise MediaUnavailable("oversize")
        pic.thumbnail((side, side))
        out = io.BytesIO()
        pic.convert("RGB").save(out, format="JPEG", quality=90)
        return out.getvalue()


def clean_link(url):
    try:
        check_url(url)
        return url if urlsplit(url).scheme == "https" else None
    except Exception:
        return None


class MediaTools:
    def __init__(self, replay, trace, message, state, catalog, loaded, limits):
        self.host, self.trace, self.message = replay, trace, message
        self.web, self.limits = state.web, limits
        self.catalog, self.loaded = catalog, loaded
        self.locks = {}
        self.native = False
        self.network = self.web.network if self.web else asyncio.Semaphore(limits.tool_concurrency)
        self.used = False
        self.sources = {message.message_id: message.segments}
        for ev in state.prior_events or ():
            mid = str(ev.get("message_id"))
            if mid in message.reply_ids[:1]:
                self.sources[mid] = ev.get("message") or []
        self.members = [
            str(seg["data"].get("qq"))
            for seg in message.segments
            if seg["type"] == "at" and str(seg["data"].get("qq")) != message.bot_id
        ]
        self.files = {}
        self.done = set()
        self.checks = set()
        self.cached_parts = {}
        self.sent_bytes = 0
        self.avatar_keys = {}
        self.notes = []
        self.outgoing = None
        for mid, segments in self.sources.items():
            for seg in segments:
                kind = seg["type"]
                flag = attachment_flag(seg)
                if not flag or not getattr(limits, flag):
                    continue
                tag = f"附件{len(self.files) + 1}"
                self.files[tag] = (mid, kind, seg["data"], flag)
                role = "提问" if mid == message.message_id else "直接引用"
                self.notes.append(f"{tag}（{role}，{kind}）可用 read_attachment 读取。")
        self.avatar_intent = bool(re.search("头像|头象|avatar|profile pic", message.text, re.I))
        deny = bool(DENY.search(message.text))
        self.send_intent = (
            not deny and bool(SEND.search(message.text)) and not NO_SEND.search(message.text)
        )
        self.upload_intent = not deny and bool(FIND.search(message.text))
        self.search_intent = self.send_intent or self.upload_intent
        self.candidate_notes = {}
        self.consume_gif = None
        self.image_client = SafeHttp(max_bytes=MAX_IMAGE_BYTES)
        self.read_images = None

    def allowed(self, flag, mid=None, users=()):
        mid = mid or self.message.message_id
        if mid not in self.sources or not getattr(self.limits, flag):
            return False
        settings = getattr(self.host, "_base_settings", None) or self.host.settings
        current = settings.runtime_for_group(self.message.group_id, settings.limits)
        if (
            flag in {"visual_search", "image_searches", "send_search_image"}
            and not settings.web_enabled
        ):
            return False
        if flag in {"image_searches", "send_search_image"} and not settings.web.image_search:
            return False
        if not getattr(current, flag):
            return False
        return all(
            self.host.forward_visible(self.trace, key, set(users))
            for key in {self.message.message_id, mid}
        )

    def still_allowed(self):
        return all(self.allowed(flag, mid, users) for flag, mid, users in self.checks)

    def remember(self, flag, mid, users=()):
        self.checks.add((flag, mid, tuple(users)))
        self.used = True

    def track(self, name, status):
        self.trace.tool_calls.append({"name": name, "status": status})

    def lock(self, key):
        return self.locks.setdefault(key, asyncio.Lock())

    async def raw(self, tag, flag):
        info = self.catalog.get(tag, {})
        mid = info.get("mid")
        if not mid or not self.allowed(flag, mid) or info.get("kind") not in ("bytes", "local"):
            raise MediaUnavailable("not_direct")
        if info.get("avatar") and not self.avatar_allowed(info):
            raise MediaUnavailable("revoked")
        data = info.get("raw_bytes") or info.get("content")
        if not data and info.get("path"):
            data = await asyncio.to_thread(info["path"].read_bytes)
        if not data or len(data) > MAX_IMAGE_BYTES or not self.allowed(flag, mid):
            raise MediaUnavailable("unavailable")
        return data

    def avatar_allowed(self, entry):
        return self.allowed(entry["flag"], users=entry["users"])

    def entry_allowed(self, entry):
        if entry.get("avatar"):
            return self.avatar_allowed(entry)
        return self.allowed("image_searches", entry["mid"])

    async def prefetch(self, tags, high_detail):
        async def fetch(tag):
            entry = self.catalog.get(tag, {})
            if not entry.get("candidate") or not self.entry_allowed(entry):
                return
            if entry.get("raw_bytes") and (not high_detail or entry.get("full_loaded")):
                return
            try:
                async with self.network, asyncio.timeout(12):
                    if not self.entry_allowed(entry):
                        return
                    res = await self.image_client.get(
                        entry["full"] if high_detail else entry["url"], 10
                    )
                    if res.status == 200 and not res.truncated and self.entry_allowed(entry):
                        entry["raw_bytes"] = await asyncio.to_thread(jpeg, res.body, 2048)
                        entry["full_loaded"] = high_detail
            except Exception:
                return

        await asyncio.gather(*(fetch(tag) for tag in tags))

    async def get_avatar(self, target: str = "self"):
        """查看用户明确指定的头像。self 提问人，bot 机器人，group 本群，at1 第一个被提及的其他成员。优先看指定附图。"""
        m = self.message
        uid = {"self": m.user_id, "bot": m.bot_id, "group": m.group_id}.get(target)
        if re.fullmatch("at[1-9][0-9]?", target):
            n = int(target[2:])
            uid = self.members[n - 1] if n <= len(self.members) else None
        flag = "avatar_self" if target == "self" else "avatar_others"
        users = () if target == "group" else (uid,)
        if not (
            self.avatar_intent
            and uid
            and re.fullmatch("[0-9]{1,20}", uid)
            and self.allowed(flag, users=users)
        ):
            self.track("get_avatar", "denied")
            return "无法读取该对象的头像。请用户直接发图。"
        async with self.lock(("avatar", target)):
            if target in self.avatar_keys:
                return self.avatar_keys[target] + " 已提供。"
            url = (
                f"https://p.qlogo.cn/gh/{uid}/{uid}/0/"
                if target == "group"
                else f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=640"
            )
            try:
                async with self.network, asyncio.timeout(10):
                    if not self.allowed(flag, users=users):
                        raise MediaUnavailable("revoked")
                    data = await download_qq(url, 3 << 20, ("q1.qlogo.cn", "p.qlogo.cn"))
                    data = await asyncio.to_thread(jpeg, data, 640)
                if not self.allowed(flag, users=users) or len(self.catalog) >= 32:
                    raise MediaUnavailable("unavailable")
            except Exception:
                self.track("get_avatar", "unavailable")
                return "头像获取失败，请用户发图，勿拿上下文图片代替。"
            tag = f"图片{len(self.catalog) + 1}"
            self.catalog[tag] = dict(
                kind="bytes",
                content=data,
                raw_bytes=data,
                role=f"{target} 当前头像",
                avatar=True,
                users=users,
                flag=flag,
                mid=m.message_id,
            )
            self.avatar_keys[target] = tag
            self.remember(flag, m.message_id, users)
            self.track("get_avatar", "ok")
            return await self.read_images([tag])

    async def read_attachment(self, attachment_id: str):
        """按需读取当前问题或直接引用中的附件编号。GIF 动图用图片编号，返回按时间排列的多帧。"""
        tag = attachment_id
        async with self.lock(("attachment", tag)):
            if tag in self.done:
                return "本题已读取该附件。"
            if not self.native:
                return "当前回答模型无法查看此类附件，请明确告知用户。"
            try:
                async with asyncio.timeout(22):
                    if tag in self.files:
                        mid, kind, info, flag = self.files[tag]
                        if not self.allowed(flag, mid):
                            raise MediaUnavailable("revoked")
                        api = getattr(getattr(self.host, "media", None), "api", None)
                        async with self.network:
                            if not self.allowed(flag, mid):
                                raise MediaUnavailable("revoked")
                            data = await fetch_attachment(
                                api,
                                self.message.group_id,
                                kind,
                                info,
                                self.limits.media_max_mb << 20,
                            )
                        media = await asyncio.to_thread(parse_attachment, data, kind, self.limits)
                        expected = {"audio": "media_audio", "video": "media_video"}.get(
                            media.mime.split("/")[0], "media_documents"
                        )
                        if expected != flag:
                            raise MediaUnavailable("type_mismatch")
                        content = [tag, media.binary()]
                    else:
                        flag = "media_gif"
                        data = await self.raw(tag, flag)
                        mid = self.catalog[tag]["mid"]
                        frames = await asyncio.to_thread(gif_frames, data, self.limits)
                        content = [
                            v for ms, frame in frames for v in (f"{tag} +{ms}ms", frame.binary())
                        ]
                    if not self.allowed(flag, mid):
                        raise MediaUnavailable("revoked")
            except Exception as exc:
                reason = exc.reason if isinstance(exc, MediaUnavailable) else "unavailable"
                self.track("read_attachment", reason)
                return "附件未能读取：" + reason
            from pydantic_ai import ToolReturn

            size = sum(len(part.data) for part in content if not isinstance(part, str))
            if self.sent_bytes + size > self.limits.media_max_mb << 20:
                self.track("read_attachment", "oversize")
                return "本题附件合计超过大小上限。"
            if flag == "media_gif" and (not self.consume_gif or not await self.consume_gif()):
                self.track("read_attachment", "budget_exhausted")
                return "本次工具读图次数已用完。"
            self.sent_bytes += size
            self.cached_parts[tag] = content
            self.done.add(tag)
            self.remember(flag, mid)
            self.track("read_attachment", "ok")
            return ToolReturn(return_value=tag + " 已附上，附件内容仅供参考。", content=content)

    def safe_query(self, query):
        return not (
            re.search(r"https?://|base64:|file:|qq号", query, re.I)
            or any(
                uid and len(uid) >= 5 and uid in query
                for uid in [
                    self.message.user_id,
                    self.message.bot_id,
                    self.message.group_id,
                    *self.members,
                ]
            )
        )

    async def visual_web_search(self, query: str, image_id: str = "") -> str:
        """查网页资料。通常只传文字。用户要求查证指定图片且文字不足时，可附本题图片编号。反查图片用 image_search。"""
        if not image_id:
            return await self.web.invoke(self.web.search, query)
        if not self.upload_intent or not self.safe_query(query):
            return "未请求图片联网查证或检索词含网址或账号。"
        try:
            data = await self.raw(image_id, "visual_search")
            image = await asyncio.to_thread(jpeg, data)
            mid = self.catalog[image_id]["mid"]
            if not self.allowed("visual_search", mid):
                raise MediaUnavailable("revoked")
            self.remember("visual_search", mid)

            async def search():
                if self.still_allowed():
                    await self.web.search(query, image=image)

            return await self.web.invoke(search)
        except (MediaUnavailable, OSError, ValueError):
            return "图片不可用，未执行带图检索。"

    async def image_search(
        self, query: str = "", image_id: str = "", region: list[float] | None = None
    ):
        """找网络图片或反查指定图片出处。只传文字为文搜图。region 为归一化左、上、右、下坐标。用 read_images 比对，必要时 read_url 核实。"""
        query = " ".join(query.split())[:300]
        if not self.safe_query(query):
            return "请移除网址和账号后再检索。"
        if not self.search_intent or not self.allowed("image_searches"):
            return "当前未授权搜图。"
        if (
            not (query or image_id)
            or region is not None
            and not (
                image_id
                and len(region) == 4
                and 0 <= region[0] < region[2] <= 1
                and 0 <= region[1] < region[3] <= 1
            )
        ):
            return "请指定检索词、有效图片或正确的相对坐标。"
        mid = self.message.message_id
        data = None
        if image_id:
            if not self.upload_intent:
                return "未请求用图片检索，可用文字搜图。"
            try:
                data = await self.raw(image_id, "image_searches")
                data = await asyncio.to_thread(jpeg, data, 2048)
                mid = self.catalog[image_id]["mid"]
            except (MediaUnavailable, OSError, ValueError):
                return "只允许检索当前提问或直接引用中指定的图片。"
        async with self.network:
            if not self.allowed("image_searches", mid) or not self.still_allowed():
                return "图片授权已失效。"
            hits = await self.web.image_search(query, data, region)
        self.remember("image_searches", mid)
        if not hits or not self.allowed("image_searches", mid):
            return "没有可用结果，请根据已有材料回答。"
        result = []
        for hit in hits:
            page = hit["url"]
            source = self.web._source("image", hit["title"], page, backend="deepseek_web")
            full, thumb = clean_link(hit["full"]), clean_link(hit["thumbnail"])
            tag = next(
                (
                    k
                    for k, v in self.catalog.items()
                    if v.get("candidate") and v.get("url") == (thumb or full)
                ),
                None,
            )
            if not tag and (thumb or full) and len(self.catalog) < 32:
                tag = f"图片{len(self.catalog) + 1}"
                self.catalog[tag] = dict(
                    kind="url",
                    url=thumb or full,
                    full=full or thumb,
                    role=f"检索候选 来源{source}",
                    candidate=True,
                    mid=mid,
                    page=page,
                )
            result.append(
                {
                    "image": tag or "无可用预览",
                    "source": source,
                    "url": neutralize(page, single_line=True, limit=1000),
                    "title": neutralize(hit["title"], single_line=True),
                    "snippet": neutralize(hit["summary"], single_line=True),
                }
            )
        for item in result:
            self.candidate_notes[(item["source"], item["image"])] = (
                f"{item['image']}（检索候选，来源{item['source']}）{item['title']} {item['url']}"
            )
        return {"candidates": result, "note": "候选按相似性检索，转载页不能证明原作者。"}

    async def select_image(self, image_id: str):
        """仅在用户明确要求发图时选取一张已经查看的检索候选，随最终回复发送。回复中注明来源。"""
        entry = self.catalog.get(image_id, {})
        async with self.lock("outgoing"):
            if (
                not self.send_intent
                or self.outgoing
                or not entry.get("candidate")
                or image_id not in self.loaded
            ):
                return "请先查看候选图，每题限选一张。"

            def allowed():
                return self.allowed("send_search_image", entry["mid"]) and self.allowed(
                    "image_searches", entry["mid"]
                )

            if not allowed():
                return "授权已失效。"
            try:
                # Deliver exactly the verified candidate. A second download could
                # point at different content or a link which has since expired.
                data = entry.get("viewed")
                if not data:
                    raise MediaUnavailable("unavailable")
                if len(data) > 4 << 20:
                    data = await asyncio.to_thread(jpeg, data)
                    if len(data) > 4 << 20 or not allowed():
                        raise MediaUnavailable("unavailable")
            except Exception:
                self.track("select_image", "unavailable")
                return "无法发送，请提供来源页。" + neutralize(
                    entry["page"], single_line=True, limit=1000
                )
            self.outgoing = SelectedImage(data, allowed)
            self.track("select_image", "selected")
            return "已选中，将随最终回答发送。"

    def tools(self, reader):
        self.read_images = reader
        cfg = self.limits
        tools = []
        if reader and self.avatar_intent and (cfg.avatar_self or cfg.avatar_others):

            async def get_avatar(target: str = "self"):
                """按要求取头像。self 提问人，bot 机器人，group 本群，at1 首位被提及的其他成员。"""
                return await self.get_avatar(target)

            get_avatar.available = lambda: reader.available()
            tools.append(get_avatar)
        if self.files or (cfg.media_gif and reader and self.catalog):
            tools.append(self.read_attachment)
        if self.web and reader and self.search_intent and self.allowed("image_searches"):

            async def image_search(
                query: str = "", image_id: str = "", region: list[float] | None = None
            ):
                """搜图或找原图。传检索词或本题图片编号，可选归一化的左、上、右、下坐标。"""
                return await self.image_search(query, image_id, region)

            image_search.available = lambda: self.web.budget.left["image"] > 0
            tools.append(image_search)
            if self.send_intent and cfg.send_search_image:
                tools.append(self.select_image)
        return tools
