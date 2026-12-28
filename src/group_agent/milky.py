"""Milky HTTP + event stream, using Qunbot's existing admission and write capabilities."""

import asyncio
import json
import sqlite3

import httpx

from .gateway import (
    MAX_FRAME_BYTES,
    REACTION_ACTION,
    SEND_ACTION,
    ActionFailed,
    ActionRefused,
    ActionTimeout,
    GatewayDisconnected,
    GatewayError,
    OneBotGateway,
    _granted,
    check_action,
)


def _number(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("invalid id")
    return value


class MessageIds:
    """The store already scopes IDs to (bot, group). Only use verified legacy aliases."""

    def __init__(self, bot_id: str, con: sqlite3.Connection | None = None):
        self.bot_id = bot_id
        self.con = (
            con
            if con is not None
            and con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='milky_message_ids'"
            ).fetchone()
            else None
        )

    def local(self, group, seq):
        seq = _number(seq)
        if self.con is not None:
            row = self.con.execute(
                "SELECT message_id FROM milky_message_ids WHERE bot_id=? AND group_id=? AND seq=?",
                (self.bot_id, str(group), seq),
            ).fetchone()
            if row:
                return str(row[0])
        return f"m:{seq}"

    def remote(self, group, mid):
        mid = str(mid)
        if mid.startswith("m:") and mid[2:].isascii() and mid[2:].isdigit():
            return _number(int(mid[2:]))
        if self.con is not None:
            row = self.con.execute(
                "SELECT seq FROM milky_message_ids WHERE bot_id=? AND group_id=? AND message_id=?",
                (self.bot_id, str(group), mid),
            ).fetchone()
            if row:
                return _number(row[0])
        raise ActionRefused("unmapped_message")


def _forward_node(row, ids, level=0):
    return {
        "sender": {"user_id": row.get("sender_id"), "nickname": row.get("sender_name")},
        "time": row.get("time"),
        "message": _segments(row["segments"], ids, level=level),
    }


def _segments(items, ids, group=None, *, level=0):
    if not isinstance(items, list):
        raise ValueError
    result = []
    for item in items:
        kind, data = item["type"], item["data"]
        if not isinstance(data, dict):
            raise ValueError
        if kind == "text" and isinstance(data.get("text"), str):
            out = {"text": data["text"]}
        elif kind == "mention":
            kind, out = "at", {"qq": str(_number(data["user_id"]))}
        elif kind == "mention_all":
            kind, out = "at", {"qq": "all"}
        elif kind == "reply" and group is not None:
            out = {"id": ids.local(group, data["message_seq"])}
        elif kind == "image":
            out = {"file": data.get("resource_id", ""), "url": data.get("temp_url", "")}
        elif kind == "forward":
            out = {"id": data.get("forward_id") or data.get("id", "")}
            nodes = data.get("content") or data.get("messages") or data.get("message")
            if isinstance(nodes, list) and nodes and level <= 2:
                if isinstance(nodes[0], dict) and "type" in nodes[0]:
                    nodes = [{"segments": nodes}]
                out["content"] = [
                    _forward_node(row, ids, level + 1)
                    for row in nodes[:61]
                    if isinstance(row, dict) and isinstance(row.get("segments"), list)
                ]
        elif kind == "face":
            out = {"id": str(data["face_id"])}
        elif kind == "light_app":
            kind, out = "json", {"data": data.get("json_payload", "")}
        elif kind == "xml":
            out = {"data": data.get("xml_payload", "")}
        elif kind in ("record", "video", "file"):
            out = {"file": data.get("file_name", "")}
            for key in ("resource_id", "file_id", "file_size", "duration", "temp_url"):
                if data.get(key) is not None:
                    out[key] = data[key]
        else:
            # Never pass an unrecognised wire type through as a trusted OneBot segment.
            kind, out = "unknown", {}
        result.append({"type": kind, "data": out})
    return result


def _message(data, ids):
    if data["message_scene"] != "group":
        raise ValueError
    group = _number(data["peer_id"])
    sender = _number(data["sender_id"])
    member = data.get("group_member") or {}
    if member.get("user_id", sender) != sender or member.get("group_id", group) != group:
        raise ValueError
    return {
        "post_type": "message_sent" if str(sender) == ids.bot_id else "message",
        "message_type": "group",
        "self_id": ids.bot_id,
        "group_id": group,
        "user_id": sender,
        "message_id": ids.local(group, data["message_seq"]),
        "time": data.get("time"),
        "sender": member,
        "message": _segments(data["segments"], ids, group),
    }


def normalize(event, ids):
    if str(event.get("self_id")) != ids.bot_id:
        return None
    kind, data = event["event_type"], event["data"]
    if kind == "bot_offline":
        raise GatewayDisconnected("bot_offline")
    if kind == "message_receive" and data.get("message_scene") == "group":
        message = _message(data, ids)
        # An alias denotes pre-cutover history, never a fresh trigger after replay.
        if not message["message_id"].startswith("m:"):
            return None
        return message
    common = {"post_type": "notice", "self_id": ids.bot_id, "time": event.get("time")}
    if kind == "message_recall" and data.get("message_scene") == "group":
        group = _number(data["peer_id"])
        return dict(
            common,
            notice_type="group_recall",
            group_id=group,
            message_id=ids.local(group, data["message_seq"]),
            user_id=_number(data["sender_id"]),
            operator_id=data.get("operator_id"),
        )
    if kind in ("group_member_increase", "group_member_decrease"):
        return dict(
            common,
            notice_type=kind.replace("_member", ""),
            group_id=_number(data["group_id"]),
            user_id=_number(data["user_id"]),
        )
    return None


class MilkyGateway(OneBotGateway):
    """Share connection lifecycle, queue, grants and rate limits with OneBot."""

    group_scoped_ids = True

    def __init__(self, url, token, on_event=None, *, bot_id, con=None, **kwargs):
        super().__init__(url, token, on_event, **kwargs)
        self.ids = MessageIds(str(bot_id), con)
        self._api = "http://" + url.removeprefix("ws://").removesuffix("/event") + "/api/"
        self._headers = {"Authorization": f"Bearer {token}"}
        self.login_error = None

    async def _post(self, name, body):
        # No redirects, environment proxies, or automatic retry of sends.
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=self.action_timeout) as client:
                async with client.stream(
                    "POST", self._api + name, headers=self._headers, json=body
                ) as response:
                    if not response.is_success:
                        raise GatewayDisconnected("http_error")
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > MAX_FRAME_BYTES:
                            raise GatewayDisconnected("oversize")
            result = json.loads(raw)
        except httpx.TimeoutException:
            raise ActionTimeout("timeout") from None
        except (httpx.HTTPError, ValueError):
            raise GatewayDisconnected("http_error") from None
        if not isinstance(result, dict):
            raise GatewayDisconnected("bad_response")
        if result.get("status") == "failed":
            code = result.get("retcode")
            raise ActionFailed("failed", code if type(code) is int else None)
        if result.get("status") != "ok" or result.get("retcode") != 0:
            raise GatewayDisconnected("bad_response")
        return result.get("data")

    async def _verify(self):
        login = await self._post("get_login_info", {})
        if not isinstance(login, dict) or str(login.get("uin")) != self.ids.bot_id:
            self.login_error = "account_mismatch"
            if self._connection is not None:
                await self._connection.close()
            raise ActionRefused("account_mismatch")
        return {"user_id": login["uin"], "nickname": login.get("nickname", "")}

    async def _open(self, connect):
        self.login_error = "unavailable"
        await self._verify()
        raw = await super()._open(connect)
        self.login_error = None
        return raw

    async def probe(self):
        import websockets

        raw = await self._open(websockets.connect)
        try:
            info = await self._post("get_impl_info", {})
            if not isinstance(info, dict):
                raise ActionFailed("bad_response")
            return {"connected": True, "version": str(info.get("impl_version", ""))[:48]}
        finally:
            await raw.close()

    def _decode(self, frame):
        try:
            return normalize(json.loads(frame), self.ids)
        except (KeyError, AttributeError, IndexError):
            raise ValueError("malformed event") from None

    async def _request(self, action, params, timeout, grant, progress):
        if not _granted(action, grant):
            check_action(action)
        self.stats["action_calls"] += 1
        try:
            async with asyncio.timeout(self.action_timeout if timeout is None else timeout):
                async with self._semaphore:
                    await self._bucket.acquire()
                    if not self.connected:
                        raise GatewayDisconnected("not_connected")
                    result = await self._dispatch(action, params or {}, progress)
        except TimeoutError:
            self.stats["action_timeouts"] += 1
            raise ActionTimeout("timeout") from None
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            if progress:
                raise GatewayDisconnected("bad_response") from None
            raise ActionFailed("bad_response") from None
        except GatewayError as exc:
            self.stats[f"action_errors_{exc.kind}"] += 1
            raise
        self.stats["action_ok"] += 1
        return result

    async def _dispatch(self, action, p, progress):
        if action == "get_login_info":
            return await self._verify()
        if action == "get_status":
            await self._verify()
            return {"online": True, "good": True}
        if action == "get_group_file_url":
            data = await self._post(
                "get_group_file_download_url",
                {"group_id": _number(int(p["group_id"])), "file_id": p["file_id"]},
            )
            return {"url": data["download_url"]}
        if action == "get_image":
            data = await self._post("get_resource_temp_url", {"resource_id": p["file"]})
            return {"url": data["url"]}
        if action == "get_forward_msg":
            data = await self._post("get_forwarded_messages", {"forward_id": p["id"]})
            return {
                "messages": [
                    _forward_node(row, self.ids) for row in data["messages"]
                ]
            }
        group_keys = {
            "get_group_list": "groups",
            "get_group_info": "group",
            "get_group_member_info": "member",
            "get_group_member_list": "members",
        }
        if action in group_keys:
            data = (await self._post(action, p))[group_keys[action]]
            rows = data if isinstance(data, list) else [data]
            if action != "get_group_list" and any(
                row.get("group_id") != p["group_id"] for row in rows
            ):
                raise ActionFailed("group_mismatch")
            if action == "get_group_member_info" and data.get("user_id") != p["user_id"]:
                raise ActionFailed("member_mismatch")
            if action in ("get_group_info", "get_group_list"):
                for group in rows:
                    group["group_name"] = group.get("group_name", group.get("name", ""))
            return data
        gid = _number(int(p["group_id"]))
        if action == "get_msg":
            seq = self.ids.remote(gid, p["message_id"])
            data = await self._post(
                "get_message", {"message_scene": "group", "peer_id": gid, "message_seq": seq}
            )
            msg = data["message"]
            if msg["peer_id"] != gid or msg["message_seq"] != seq:
                raise ActionFailed("message_mismatch")
            return _message(msg, self.ids)
        if action == REACTION_ACTION:
            seq = self.ids.remote(gid, p["message_id"])
            await self._verify_write()
            return await self._post(
                "send_group_message_reaction",
                {
                    "group_id": gid,
                    "message_seq": seq,
                    "reaction": p["emoji_id"],
                    "is_add": True,
                },
            )
        if action == SEND_ACTION:
            parts = p["message"]
            kinds = [s["type"] for s in parts]
            if kinds in (["reply", "text"], ["reply", "text", "image"]):
                seq = self.ids.remote(gid, parts[0]["data"]["id"])
                message = [{"type": "reply", "data": {"message_seq": seq}}, parts[1]]
                if len(parts) == 3:
                    uri = parts[2]["data"]["file"]
                    if not uri.startswith("base64://"):
                        raise ActionRefused("bad_request")
                    message.append({"type": "image", "data": {"uri": uri, "sub_type": "normal"}})
            elif kinds == ["text"]:
                message = parts
            elif kinds == ["image"] and parts[0]["data"]["file"].startswith("base64://"):
                message = [{"type":"image","data":{"uri":parts[0]["data"]["file"],"sub_type":"normal"}}]
            else:
                raise ActionRefused("bad_request")
            body = {"group_id":gid, "message":message}
            await self._verify_write()
            if (guard := p.get("_before_write")) and not await guard():
                raise ActionRefused("revoked")
            progress["written"] = True
            data = await self._post("send_group_message", body)
            return {"message_id": self.ids.local(gid, data["message_seq"])}
        raise ActionRefused("action_not_allowed")

    async def _verify_write(self):
        connection = self._connection
        await self._verify()
        if connection is None or connection is not self._connection:
            raise GatewayDisconnected("not_connected")
