"""Loopback Milky contract and Qunbot integration with synthetic group messages."""

import asyncio
from contextlib import closing
from dataclasses import replace
import socket
from types import SimpleNamespace

import httpx
from fastapi import FastAPI, Request, WebSocket
import pytest
import uvicorn

from group_agent.config import ConfigError, load_gateway_credentials, parse_settings
from group_agent.admin.cli import initialize
from group_agent.admin.server import create_app
from group_agent.gateway import ActionRefused, OneBotApi
from group_agent.milky import MessageIds, MilkyGateway, normalize
from group_agent.runtime import application_plan
from group_agent.serve import run_serve
from group_agent.intake import EventIntake
from group_agent.shadow import ShadowIngestor, run_shadow
from group_agent.admission import AccessPolicy, AccessSnapshot
from group_agent.store import Store

BOT = 101
GROUP = 202


def segment(kind, **data):
    return dict(type=kind, data=data)


def message(seq=1, *, sender=303, group=GROUP, at=True):
    segments = [segment("text", text="hello")]
    if at:
        segments.insert(0, segment("mention", user_id=BOT))
    return {
        "event_type": "message_receive",
        "self_id": BOT,
        "data": dict(
            message_scene="group",
            peer_id=group,
            sender_id=sender,
            message_seq=seq,
            time=1800000030,
            segments=segments,
            group_member={"user_id": sender, "group_id": group, "card": "Member"},
        ),
    }


def test_groups_aliases_recall_and_nested_at():
    with closing(Store()) as store:
        store.con.execute(
            "CREATE TABLE milky_message_ids(bot_id TEXT, group_id TEXT, seq INTEGER, message_id TEXT)"
        )
        store.con.execute(
            "INSERT INTO milky_message_ids VALUES(?,?,?,?)", (str(BOT), str(GROUP), 1, "-31")
        )
        ids = MessageIds(str(BOT), store.con)
        intake = EventIntake(store, AccessPolicy(AccessSnapshot(str(BOT), "303")))
        assert ids.remote(GROUP, "-31") == 1
        with pytest.raises(ActionRefused):
            ids.remote(909, "-31")
        assert normalize(message(), ids) is None
        assert normalize(dict(message(2), self_id=404), ids) is None
        assert intake.handle(normalize(message(group=909), ids)) == "trigger"
        event = message(2, at=False)
        event["data"]["segments"] += [
            segment("reply", message_seq=1, segments=[segment("mention", user_id=BOT)]),
            segment("mention_all"),
            segment("at", qq=str(BOT)),
            segment("image", resource_id="img", temp_url="https://example.invalid/img"),
            segment("light_app", json_payload="{}"),
            segment("forward", forward_id="f"),
        ]
        result = intake.intake(normalize(event, ids))
        assert result.status == "stored" and result.message.reply_ids == ("-31",)
        assert result.message.segments[-3]["data"]["file"] == "img"
        assert result.message.segments[-2]["type"] == "json"
        assert result.message.segments[-1]["data"]["id"] == "f"
        assert intake.handle(normalize(message(3, sender=BOT), ids)) == "stored"
        assert intake.handle(normalize(message(3, sender=BOT), ids)) == "duplicate"
        assert intake.intake(normalize(message(4), ids)).request.is_owner
        recall = dict(event_type="message_recall", self_id=BOT, data=message(4)["data"])
        assert intake.handle(normalize(recall, ids)) == "recall_revoked"
        assert intake.handle(normalize(message(4), ids)) == "duplicate"
        recall["data"]["message_seq"] = 1
        assert intake.handle(normalize(recall, ids)) == "recall_tombstone"
        assert store.lookup(str(BOT), str(GROUP), "-31")["revoked"]
        assert not store.lookup(str(BOT), "909", "m:1")["revoked"]


@pytest.mark.parametrize(
    "url",
    [
        "https://localhost:1212",
        "http://example.invalid:1212",
        "http://localhost:1212/?foo",
        "http://a@localhost:3",
    ],
)
def test_only_local_milky(tmp_path, url):
    path = tmp_path / "test.env"
    path.write_text(f"MILKY_HTTP_URL={url}\nMILKY_ACCESS_TOKEN=hidden\n")
    base = parse_settings({}, tmp_path / "test.toml")
    assert base.gateway_protocol == "onebot"
    trial = replace(base, gateway_protocol="milky", secrets_file=path)
    assert application_plan(base, trial)["maintenance"]
    with pytest.raises(ConfigError, match="MILKY_HTTP_URL"):
        load_gateway_credentials(trial)


@pytest.fixture
async def wire(tmp_path):
    app = FastAPI()
    state = SimpleNamespace(
        user=BOT, events=asyncio.Queue(), requests=[], connections=0, send_result=None
    )
    auth = "Bearer synthetic"

    @app.websocket("/qq/event")
    async def event(ws: WebSocket):
        assert ws.headers["authorization"] == auth
        await ws.accept()
        state.connections += 1
        while True:
            item = await state.events.get()
            if item is None:
                await ws.close()
                return
            await ws.send_json(item)

    @app.post("/qq/api/{action}")
    async def api(action: str, body: dict, request: Request):
        assert request.headers["authorization"] == auth
        state.requests.append((action, body))
        if action == "send_group_message" and state.send_result is not None:
            return state.send_result
        data = {
            "get_login_info": {"uin": state.user, "nickname": "bot"},
            "get_impl_info": {"impl_version": "test"},
            "get_group_info": {"group": {"group_id": GROUP, "group_name": "Example"}},
            "get_group_member_list": {
                "members": [{"group_id": GROUP, "user_id": 303, "nickname": "A"}]
            },
            "get_group_list": {"groups": [{"group_id": GROUP, "group_name": "Example"}]},
            "get_message": {"message": message(2)["data"]},
            "get_resource_temp_url": {"url": "https://example.invalid/resource"},
            "get_forwarded_messages": {
                "messages": [
                    {
                        "sender_name": "X",
                        "sender_id": 303,
                        "segments": [segment("text", text="forward")],
                    }
                ]
            },
            "send_group_message_reaction": {},
            "send_group_message": {"message_seq": 42, "time": 1800000042},
        }[action]
        return {"status": "ok", "retcode": 0, "data": data}

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="error", lifespan="off", ws="websockets-sansio")
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        task.result()
                    await asyncio.sleep(0.01)
            file = tmp_path / "qq.env"
            file.write_text(
                f"MILKY_HTTP_URL=http://127.0.0.1:{port}/qq/\nMILKY_ACCESS_TOKEN=synthetic\n"
            )
            state.settings = parse_settings(
                {
                    "identity": {"bot_id": str(BOT)},
                    "serve": {"gateway_protocol": "milky", "self_sync": True},
                    "secrets_file": str(file),
                },
                tmp_path / "test.toml",
            )
            assert not state.settings.self_sync
            creds = load_gateway_credentials(state.settings)
            state.url = creds.ws_url
            yield state
        finally:
            for _ in range(state.connections + 1):
                state.events.put_nowait(None)
            server.should_exit = True
            await asyncio.wait_for(task, 5)


async def test_transport_and_capabilities(wire):
    events = asyncio.Queue()
    g = MilkyGateway(
        wire.url,
        "synthetic",
        events.put_nowait,
        bot_id=BOT,
        allow_actions=True,
        answer_send=True,
        reaction=True,
        reconnect_initial=0.01,
    )
    api = OneBotApi(g)
    stop = asyncio.Event()
    task = asyncio.create_task(g.run(stop))
    try:
        assert await g.wait_connected(3)
        with pytest.raises(ActionRefused):
            await g.call("send_group_message", {})
        wire.events.put_nowait(None)
        wire.events.put_nowait(message(7))
        assert (await asyncio.wait_for(events.get(), 4))["message_id"] == "m:7"
        assert g.stats["connects"] == 2
        assert (await api.get_group_info("202"))["group_name"] == "Example"
        assert (await api.get_group_member_list("202"))[0]["user_id"] == 303
        assert (await api.get_msg("m:2", group_id="202"))["message_id"] == "m:2"
        assert (await api.get_image("img")).url.endswith("resource")
        assert (await api.get_forward_msg("f"))[0]["message"][0]["data"]["text"] == "forward"
        reaction = g.reaction_channel("8")
        assert (await reaction.set_msg_emoji_like("m:7", group_id="202")).status == "ok"
        assert wire.requests[-1] == (
            "send_group_message_reaction",
            dict(group_id=GROUP, message_seq=7, reaction="8", is_add=True),
        )
        send = g.answer_send_channel()
        segments = [segment("reply", id="m:7"), segment("text", text="answer")]
        assert (await send.send_group_msg("202", segments)).message_id == "m:42"
        assert wire.requests[-1] == (
            "send_group_message",
            dict(
                group_id=GROUP,
                message=[segment("reply", message_seq=7), segment("text", text="answer")],
            ),
        )
        for outgoing, expected in [
            (segment("text",text="notice"),segment("text",text="notice")),
            (segment("image",file="base64://YWJj"),segment("image",uri="base64://YWJj",sub_type="normal")),
        ]:
            assert (await send.send_group_msg("202",[outgoing])).message_id=="m:42"
            assert wire.requests[-1]==("send_group_message",dict(group_id=GROUP,message=[expected]))
        async def denied():
            return False
        assert (await send.send_group_msg("202",segments,before_write=denied)).status=="failed"
        wire.send_result = {"invalid": "unknown delivery"}
        assert (await send.send_group_msg("202", segments)).status == "uncertain"
        wire.user = 404
        assert (await send.send_group_msg("202", segments)).status == "failed"
        assert sum(name == "send_group_message" for name, _ in wire.requests) == 4
    finally:
        stop.set()
        await task


async def test_wrong_account_never_opens_socket(wire):
    wire.user = 555
    g = MilkyGateway(wire.url, "synthetic", bot_id=BOT)
    with pytest.raises(ActionRefused, match="account_mismatch"):
        await g.probe()
    assert wire.connections == 0
    wire.user = BOT
    assert (await g.probe())["connected"]


async def test_shadow_no_writes(wire):
    stop = asyncio.Event()
    with closing(Store()) as store:
        ingestor = ShadowIngestor(store, str(BOT), on_stored=lambda _: stop.set())
        wire.events.put_nowait(message())
        stats = await asyncio.wait_for(
            run_shadow(wire.url, "synthetic", ingestor, stop, protocol="milky"), 4
        )
        assert stats["connects"] == 1
        assert store.lookup(str(BOT), str(GROUP), "m:1")
        assert wire.requests == [("get_login_info", {})]
        assert ingestor.counts == {"stored": 1}


async def test_admin_gateway_probe_and_draft(wire, tmp_path):
    instance = tmp_path / "admin"
    key = initialize(instance)
    app = create_app(instance)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8765",
        headers={"X-Qunbot-Request": "1"},
    ) as client:
        (await client.post("/api/login", json={"key": key})).raise_for_status()
        config = (await client.get("/api/config")).json()
        assert config["schema"]["serve"]["gateway_protocol"]["default"] == "onebot"
        for name, value in (
            ("MILKY_HTTP_URL", wire.url.replace("ws:", "http:").removesuffix("/event")),
            ("MILKY_ACCESS_TOKEN", "synthetic"),
        ):
            response = await client.post(
                "/api/credentials", json={"name": name, "value": value, "action": "replace"}
            )
            assert response.json()["state"] == "pending_maintenance"
        config["data"]["serve"]["gateway_protocol"] = "milky"
        config["data"]["identity"]["bot_id"] = str(BOT)
        saved = await client.post(
            "/api/config/draft",
            json={
                "data": config["data"],
                "expected": config["draft_revision"],
                "draft_revision": config["draft_revision"],
            },
        )
        assert saved.is_success, saved.text
        status = await client.post("/api/gateway/check", json={})
        assert status.json()["connected"]
        assert "synthetic" not in status.text
        assert (await client.get("/api/status")).json()["gateway_protocol"] == "onebot"
        assert all(action in {"get_login_info", "get_impl_info"} for action, _ in wire.requests)


async def test_real_serve_routes_once(wire, tmp_path):
    from test_serve import settings_for

    stop = asyncio.Event()
    wire.events.put_nowait(message(1, at=False))
    wire.events.put_nowait(message(2))
    wire.events.put_nowait(message(2))
    db = tmp_path / "db.sqlite3"

    async def watch():
        async with asyncio.timeout(12):
            while not any(k == "send_group_message" for k, _ in wire.requests):
                await asyncio.sleep(0.03)
            wire.events.put_nowait(message(42, sender=BOT, at=False))
            await asyncio.sleep(0.2)
            stop.set()

    watcher = asyncio.create_task(watch())
    try:
        await run_serve(
            replace(wire.settings, models=settings_for(tmp_path).models),
            db_path=db,
            media_root=tmp_path / "media",
            duration=14,
            dry_models=True,
            budget_cny=0.1,
            cleanup=False,
            knowledge_path=None,
            stop=stop,
            live_send=True,
        )
        await watcher
    finally:
        watcher.cancel()
    assert sum(k == "send_group_message" for k, _ in wire.requests) == 1
    with closing(Store(db)) as store:
        assert store.con.execute("SELECT count(*) FROM messages").fetchone()[0] == 3
        assert store.lookup(str(BOT), str(GROUP), "m:42")
