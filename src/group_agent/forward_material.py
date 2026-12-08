"""Expand selected merged messages into bounded, read-only material for one answer."""

import asyncio
from collections import Counter

from .cards import parse_card
from .gateway import GatewayError
from .media import MediaUnavailable

MAX_CATALOG_IMAGES = 32
EAGER_THRESHOLD = 2


class ForwardMaterial:
    def __init__(self, fetch, image_reader, deadline, blocked_users, max_images=4):
        self.fetch, self.image_reader = fetch, image_reader
        self.deadline, self.blocked_users = deadline, blocked_users
        self.max_images = max_images
        self.images_left, self.chars_left = MAX_CATALOG_IMAGES, 12000
        self.stats, self.gaps = Counter(), Counter()
        self.seen = set()

    def gap(self, reason):
        self.gaps[reason] += 1
        return {"type": "forward_gap", "data": {}}

    async def expand(self, event):
        result = []
        for part in event["message"]:
            if part.get("type") == "forward":
                await self.resource(part.get("data", {}).get("id"), result, 0)
            else:
                result.append(part)
        pending = [
            (idx, part["_pending_forward_image"])
            for idx, part in enumerate(result)
            if isinstance(part, dict) and "_pending_forward_image" in part
        ]
        eager = len(pending) <= EAGER_THRESHOLD
        for idx, data in pending:
            if not self.image_reader:
                result[idx] = {"type": "image", "data": {"media_ref": {"status": "omitted", "reason": "image_budget"}}}
                self.gaps["image_budget"] += 1
                continue
            if eager:
                ref = await self._read_eager(data)
            else:
                ref = {"status": "deferred", "forward_data": dict(data)}
            result[idx] = {"type": "image", "data": {"media_ref": ref}}
        event["message"] = result

    async def _read_eager(self, data):
        try:
            async with asyncio.timeout_at(self.deadline):
                content = await self.image_reader(data)
            return {"status": "available", "content": content}
        except (MediaUnavailable, TimeoutError) as exc:
            reason = getattr(exc, "reason", "timeout")
            self.gaps[reason] += 1
            return {"status": "unavailable", "reason": reason}

    async def resource(self, key, out, depth):
        if not isinstance(key, str) or not key:
            out.append(self.gap("missing_id"))
            return
        if key in self.seen or depth > 2 or len(self.seen) >= 4:
            out.append(self.gap("repeat_or_depth_limit"))
            return
        self.seen.add(key)
        try:
            async with asyncio.timeout_at(self.deadline):
                nodes = await self.fetch(key)
        except (GatewayError, TimeoutError) as exc:
            out.append(self.gap(getattr(exc, "kind", "timeout")))
            return
        self.stats["nodes_received"] += len(nodes)
        if not nodes:
            out.append(self.gap("empty"))
        for node in nodes:
            if self.stats["nodes_used"] >= 60 or not self.chars_left:
                out.append(self.gap("truncated"))
                break
            sender = node.get("sender") or {}
            if (
                not isinstance(sender, dict)
                or str(sender.get("user_id", node.get("user_id"))) in self.blocked_users
            ):
                continue
            parts = node.get("message")
            if not isinstance(parts, list):
                out.append(self.gap("invalid_node"))
                continue
            self.stats["nodes_used"] += 1
            name = str(sender.get("card") or sender.get("nickname") or "群友")[:40]
            out.append({"type": "forward_speaker", "data": {"text": name}})
            for part in parts[:64]:
                if not isinstance(part, dict) or not isinstance(data := part.get("data"), dict):
                    continue
                kind = part.get("type")
                if kind == "text":
                    text = str(data.get("text", ""))
                    clipped = text[: self.chars_left]
                    self.chars_left -= len(clipped)
                    out.append({"type": "forward_text", "data": {"text": clipped}})
                    if clipped != text:
                        out.append(self.gap("truncated"))
                elif kind == "forward":
                    await self.resource(data.get("id"), out, depth + 1)
                elif kind == "image":
                    self._queue_image(data, out)
                elif kind in ("json", "xml"):
                    if parse_card(part) is not None:
                        out.append(part)
                    else:
                        out.append({"type": "forward_text", "data": {"text": "[卡片，无法解析]"}})
                else:
                    out.append(
                        {
                            "type": "forward_text",
                            "data": {
                                "text": {
                                    "at": "[提及成员]",
                                    "reply": "[引用]",
                                    "face": "[表情]",
                                }.get(kind, "[其他消息]")
                            },
                        }
                    )
            if len(parts) > 64:
                out.append(self.gap("truncated"))

    def _queue_image(self, data, out):
        if self.images_left > 0:
            self.images_left -= 1
            out.append({"_pending_forward_image": data})
            return
        self.gaps["image_budget"] += 1
        out.append({"type": "image", "data": {"media_ref": {"status": "omitted", "reason": "image_budget"}}})
