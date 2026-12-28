"""Authenticated, same-origin local management service."""

from collections.abc import Mapping
from contextlib import asynccontextmanager, contextmanager, closing
import json
import mimetypes
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI, Request, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from .. import received_groups
from ..automation.forms import catalog, validate_forms
from ..config import ConfigError, MODELS_SCALARS, _models, load_gateway_credentials
from ..config_service import ConfigService, load_bundle, materialize, schema
from ..credentials import prepare_provider_keys
from ..memory import MemoryStore
from ..group_review import GroupReview, installed
from ..group_snapshot import SnapshotScope
from ..group_topics import TopicIndex
from ..memory_evidence import ArchiveEvidence
from ..runtime import RuntimeController, application_plan
from . import monitor
from .auth import Auth
from .automation import automation_path, automation_router

COOKIE = "qunbot_session"


def create_app(instance, *, demo=False, allowed_hosts=None, controller_options=None):
    instance = Path(instance).resolve()
    service = ConfigService(instance / "config-history")
    auth = Auth(instance)
    overrides = {}
    if demo:
        overrides = {
            "serve.db_path": str(instance / "demo" / "agent.sqlite3"),
            "knowledge.db_path": str(instance / "demo" / "knowledge.sqlite3"),
            "memory.db_path": str(instance / "demo" / "memory.sqlite3"),
            "billing.db_path": str(instance / "demo" / "billing.sqlite3"),
            "collection.media_dir": str(instance / "demo" / "media"),
            "serve.live_send": False,
            "serve.processing_reaction": False,
            "serve.self_sync": False,
            "agent.web_enabled": False,
        }

    def active():
        return load_bundle(service.root, overrides)

    def credential_store(settings):
        # Older instances have a managed fallback file but no Milky references.
        store = settings.credentials
        if store.fallback == instance / "private" / "credentials.env":
            from dataclasses import replace

            refs = dict(store.references)
            for key in ("MILKY_HTTP_URL", "MILKY_ACCESS_TOKEN"):
                refs.setdefault(key, {"source": "managed", "key": key, "path": str(store.fallback)})
            return replace(store, references=refs)
        return store

    controller = RuntimeController(
        active().settings, **{"dry_models": demo, "offline": demo, **(controller_options or {})}
    )

    @asynccontextmanager
    async def lifespan(app):
        yield
        await controller.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.controller, app.state.auth, app.state.service = controller, auth, service
    app.include_router(automation_router(controller))
    hosts = allowed_hosts or {"127.0.0.1:8765", "localhost:8765"}

    @app.middleware("http")
    async def authorize(request, call_next):
        host = request.headers.get("host", "")
        if host not in hosts:
            return JSONResponse({"error": "访问地址不匹配"}, status_code=400)
        if request.method not in {"GET", "HEAD"}:
            origin = request.headers.get("origin")
            if (origin and urlsplit(origin).netloc != host) or request.headers.get(
                "x-qunbot-request"
            ) != "1":
                return JSONResponse({"error": "请求来源不匹配"}, status_code=403)
        if request.url.path.startswith("/api/") and request.url.path != "/api/login":
            if not auth.valid(request.cookies.get(COOKIE)):
                return JSONResponse({"error": "请先登录"}, status_code=401)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'"
        )
        return response

    @app.exception_handler(ConfigError)
    async def config_error(request, exc):
        return JSONResponse({"error": str(exc)}, status_code=400)

    async def body(request):
        raw = await request.body()
        if len(raw) > 1024 * 1024:
            raise ConfigError("请求超过 1 MB")
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError):
            raise ConfigError("请求需要有效 JSON") from None
        if not isinstance(data, dict):
            raise ConfigError("请求需要 JSON 对象")
        return data

    @app.post("/api/login")
    async def login(request: Request):
        data = await body(request)
        token, status = auth.login(data.get("key"))
        response = JSONResponse(
            {"ok": bool(token), **({"error": "密钥无效或尝试过于频繁"} if not token else {})},
            status_code=status,
        )
        if token:
            response.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=43200)
        return response

    @app.post("/api/logout")
    async def logout(request: Request):
        auth.sessions.pop(request.cookies.get(COOKIE), None)
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE)
        return response

    @app.get("/api/status")
    async def status():
        current = service.status()
        return {
            **controller.status(),
            "gateway_protocol": controller.settings.gateway_protocol,
            "demo": demo,
            "target_revision": current["revision"],
            "pending": current["revision"] != controller.settings.published_revision,
        }

    @app.post("/api/runtime/{action}")
    async def runtime_action(action: str):
        if action == "start":
            if controller.state in {"stopped", "failed"}:
                controller.settings = active().settings
            return await controller.start()
        if action in {"stop", "pause", "resume"}:
            return await getattr(controller, action)()
        raise ConfigError("未知运行操作")

    @app.get("/api/config")
    async def get_config():
        from ..automation.plugins import ScheduledMessagePlugin

        draft_path = service.root / "draft.toml"
        draft = load_bundle(draft_path) if draft_path.is_file() else load_bundle(service.root)
        from ..persona import (
            CORRECTIONS,
            LEGACY_PERSONA,
            configured_tools,
            for_tools,
            prompt_options,
        )
        from ..gemini_search import SEARCH_PROMPT

        prompts = dict(draft.settings.prompts)
        return {
            "data": materialize(draft),
            "retired_models": draft.retired_models,
            "prompts": prompts,
            "default_persona": LEGACY_PERSONA,
            "prompt_defaults": {
                **prompt_options(draft.settings, preview=True),
                "persona": LEGACY_PERSONA,
                "evidence": for_tools(CORRECTIONS, configured_tools(draft.settings)),
                "search": SEARCH_PROMPT,
            },
            "draft_revision": draft.revision if draft_path.is_file() else None,
            "published_revision": service.status()["revision"],
            "schema": schema(),
            "automation_forms": {
                name: form.model_dump() if form else None
                for name, form in catalog(automation_path(controller).parent).items()
            },
            "automation_plugins": {
                ScheduledMessagePlugin.manifest.plugin_id: ScheduledMessagePlugin.manifest.version,
            },
            "overrides": overrides,
            "credentials": credential_store(draft.settings).status(),
        }

    def group_catalog():
        with database() as con:
            rows = received_groups.directory(con, controller.settings.bot_id)
        return [row for row in rows if row["group_id"] not in controller.settings.blocked_groups]

    def validate_profiles(profiles):
        if not isinstance(profiles, Mapping):
            raise ConfigError("群个性化设置格式有误")
        current = active().settings.group_profiles
        changed = {gid for gid, profile in profiles.items() if current.get(gid) != profile}
        if changed and not changed <= {
            r["group_id"] for r in group_catalog() if r["membership"] == "present"
        }:
            raise ConfigError("请选择已收到消息且已确认在群的群聊")

    def validate_automation_targets(data, previous):
        # Called after structural validation, both on save and on publication.
        # Stale historical targets must not block unrelated edits or disabling a task.
        config = data.get("automation", {})
        validate_forms(automation_path(controller).parent, config)
        targets = set()
        for key, task in config.get("tasks", {}).items():
            old = previous.automation.tasks.get(key)
            plugin = task["plugin"]
            old_plugin = previous.automation.plugins.get(plugin)
            enabled = (
                config.get("enabled")
                and config["plugins"][plugin].get("enabled")
                and task.get("enabled")
            )
            if old and old.plugin_id == plugin and (
                not enabled
                or (previous.automation.enabled and old_plugin and old_plugin.enabled and old.enabled)
            ):
                targets.update(set(task["groups"]) - set(old.groups))
                targets.update(set(task.get("context_groups", ())) - set(old.context_groups))
            else:
                targets.update(task["groups"])
        if not targets:
            return
        allowed = {
            row["group_id"] for row in group_catalog()
            if row["membership"] == "present" and row["enabled"]
        }
        if demo:
            allowed.add("DEMO")
        allowed.difference_update(data.get("identity", {}).get("blocked_groups", []))
        if not targets <= allowed:
            raise ConfigError("自动化任务请选择已确认在群且未停用的群聊")

    @app.get("/api/received-groups")
    def get_received_groups():
        return group_catalog()

    @app.post("/api/received-groups/{gid}/reply")
    async def switch_group(gid: str, request: Request):
        enabled = (await body(request)).get("enabled")
        if not isinstance(enabled, bool):
            raise ConfigError("请选择本群回复状态")
        async with controller.lock:
            session = controller.session
            if not session or controller.state != "running" or (enabled and session.pause.paused):
                raise ConfigError("请先在总览启动或恢复全局回复")
            orch = session.orchestrator
            con, bot = orch.store.con, controller.settings.bot_id
            row = con.execute(
                "SELECT membership FROM received_groups WHERE bot_id=? AND group_id=?", (bot, gid)
            ).fetchone()
            if not row or (
                enabled and (row[0] != "present" or gid in orch.access.snapshot.blocked_groups)
            ):
                raise ConfigError("该群目前不可启动")
            with con:
                if enabled:
                    con.execute(
                        "UPDATE received_groups SET enabled=1 WHERE bot_id=? AND group_id=?",
                        (bot, gid),
                    )
                else:
                    received_groups.stop_boundary(con, bot, gid)
                    orch.cancel_group(gid)
            return {"enabled": enabled}

    @app.post("/api/config/draft")
    async def save_draft(request: Request):
        data = await body(request)
        if not isinstance(data.get("data"), dict) or not isinstance(data.get("prompts", {}), dict):
            raise ConfigError("配置与提示词必须为对象")
        for table in ("models", "connections", "web", "model_roles", "credentials"):
            if not isinstance(data["data"].get(table, {}), dict):
                raise ConfigError("模型与供应商配置格式无效")
        validate_profiles(data["data"].get("group_profiles", {}))
        write_keys = prepare_provider_keys(instance, data["data"], data.get("provider_keys", []))
        editor = data["data"]
        previous = active().settings
        models = editor.get("models", {})
        web = editor.get("web", {})
        if isinstance(models, dict) and isinstance(web, dict):
            roles = editor.get("model_roles", {})
            if isinstance(roles, dict):
                for role, default in [("answer", "gemini"), ("fallback", "deepseek")]:
                    alias = roles.get(role, default)
                    if isinstance(alias, str) and alias in previous.models and alias not in models:
                        raise ConfigError(f"请先换绑 {role} 使用的模型 {alias}")
            if "search" not in web and (
                web.get("search_provider") == "gemini" or web.get("gemini_supplement")
            ):
                alias = web.get("gemini_credentials_model", "gemini")
                if isinstance(alias, str) and alias in previous.models and alias not in models:
                    raise ConfigError(f"请先换绑搜索使用的模型 {alias}")
        for name, conn in editor.get("connections", {}).items():
            if not isinstance(conn, dict):
                raise ConfigError("供应商配置格式无效")
            if conn.get("protocol") == "systemone":
                raise ConfigError("SystemOne 已退役，请选择其他协议")
            if (
                conn.get("protocol")
                and conn.get("api_key_env")
                and (conn.get("base_url") or conn.get("base_url_env") or conn.get("vertex"))
            ):
                _models(
                    {
                        "models": {
                            "provider": {
                                **conn,
                                "model": "probe",
                                "price_input": 0,
                                "price_output": 0,
                            }
                        }
                    }
                )
        for name, model in models.items():
            if (
                name not in MODELS_SCALARS
                and isinstance(model, dict)
                and model.get("protocol") == "systemone"
            ):
                raise ConfigError("SystemOne 已退役，请选择其他协议")

        def before_write():
            validate_automation_targets(editor, previous)
            write_keys()

        draft = service.save_editor(
            data["data"], data.get("prompts", {}), data.get("expected"), before_write=before_write
        )
        effective = load_bundle(draft.path, overrides)
        return {
            "draft_revision": draft.revision,
            "diff": service.diff(draft.path),
            "plan": application_plan(controller.settings, effective.settings),
        }

    async def apply_source(source, expected, digest=None, rollback_of=None):
        candidate = load_bundle(source, overrides)

        def publish():
            validate_profiles(candidate.settings.group_profiles)
            if candidate.settings.automation.tasks:
                validate_automation_targets(candidate.data, active().settings)
            if digest and load_bundle(source).revision != digest:
                raise ConfigError("draft: changed; reload before applying")
            service.publish(source, expected, rollback_of=rollback_of)
            return active().settings

        return await controller.apply_config(
            candidate.settings,
            publish=publish,
            reload_credentials=bool(
                candidate.settings.credential_refs
                and any(k.startswith("QUNBOT_KEY_") for k in candidate.settings.credential_refs)
            ),
        )

    @app.post("/api/config/apply")
    async def apply(request: Request):
        data = await body(request)
        if not data.get("draft_revision"):
            raise ConfigError("请先保存草稿")
        return await apply_source(
            service.root / "draft.toml", data.get("expected"), data["draft_revision"]
        )

    @app.post("/api/config/rollback")
    async def rollback(request: Request):
        data = await body(request)
        source = service.version_path(data.get("revision"))
        load_bundle(source).settings.credentials.check_references()
        return await apply_source(source, data.get("expected"), rollback_of=data["revision"])

    @app.get("/api/config/versions")
    async def versions():
        paths = sorted(
            (service.root / "versions").glob("*/revision.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:50]
        return [json.loads(p.read_text("utf-8")) for p in paths]

    @app.post("/api/gateway/check")
    async def check_gateway():
        from ..gateway import GatewayError
        from ..milky import MilkyGateway
        import asyncio
        import websockets

        if demo:
            raise ConfigError("模拟模式下无法连接网关")
        draft = service.root / "draft.toml"
        settings = load_bundle(draft if draft.is_file() else service.root).settings
        if settings.gateway_protocol != "milky":
            raise ConfigError("请先保存 Milky 协议配置")
        creds = load_gateway_credentials(settings)
        gateway = MilkyGateway(creds.ws_url, creds.token, bot_id=settings.bot_id)
        try:
            async with asyncio.timeout(10):
                return await gateway.probe()
        except (GatewayError, OSError, TimeoutError, websockets.WebSocketException):
            if gateway.login_error == "account_mismatch":
                raise ConfigError("登录账号与机器人账号不匹配") from None
            raise ConfigError("Milky 连接失败，请检查网关地址、令牌和登录状态") from None

    @app.post("/api/credentials/reload")
    async def reload_credentials():
        return await controller.apply_config(active().settings, reload_credentials=True)

    @app.post("/api/credentials")
    async def credentials(request: Request):
        data = await body(request)
        settings = active().settings
        credential_store(settings).update(data.get("name"), data.get("action"), data.get("value"))
        if str(data.get("name", "")).startswith(("SNOWLUMA_", "MILKY_")):
            return {"state": "pending_maintenance"}
        try:
            return await controller.apply_config(settings, reload_credentials=True)
        except Exception as exc:
            return {"state": "pending_credentials", "error": type(exc).__name__}

    @contextmanager
    def database():
        path = controller.settings.serve_db
        if not path.is_file():
            yield None
            return
        con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            yield con
        finally:
            con.close()

    @app.get("/api/groups")
    def groups(named: bool = False):
        with database() as con:
            if con is None:
                return []
            ids = [
                r[0]
                for r in con.execute(
                    f"SELECT group_id FROM runs UNION SELECT group_id FROM {monitor.ledger(con)} ORDER BY 1"
                )
                if r[0] is not None
            ]
            if not named:
                return ids
            directory = monitor.names(con, controller.settings.bot_id)
            return [dict(id=g, name=monitor.group_title(g, directory)) for g in ids]

    @app.get("/api/requests")
    def requests(
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=51),
        state: str = "",
        group_id: str | None = None,
        period: monitor.Period | None = None,
    ):
        with database() as con:
            return monitor.requests(
                con,
                offset=offset,
                limit=limit,
                state=state,
                gid=group_id,
                bounds=monitor.window(period, time.time()) if period else None,
            )

    @app.get("/api/requests/{run_id}")
    def request_detail(run_id: str):
        with database() as con:
            rows = monitor.requests(con, run_id=run_id)
            return rows[0] if rows else JSONResponse({"error": "请求不存在"}, status_code=404)

    @app.get("/api/usage")
    def usage(
        group_id: str | None = None,
        period: monitor.Period = "30d",
        dimension: monitor.Dimension = "total",
    ):
        with database() as con:
            return monitor.usage(
                con, controller.settings.bot_id, period, dimension, group_id, time.time()
            )

    def storage_paths():
        s = controller.settings
        paths = {
            "messages": s.serve_db,
            "knowledge": s.knowledge_db,
            "memory": s.memory.db_path,
            "billing": s.billing.db_path,
        }
        automation = automation_path(controller)
        if automation.is_file():
            paths["automation"] = automation
        return paths

    @contextmanager
    def open_memory():
        live_mem = getattr(controller.session, "memory", None) if controller.session else None
        if live_mem is not None:
            yield live_mem
            return
        store = MemoryStore(controller.settings.memory.db_path)
        try:
            yield store
        finally:
            store.close()

    @app.get("/api/memory/groups")
    def memory_groups():
        s = controller.settings
        ids: set[str] = set(s.group_profiles.keys())
        directory: dict[str, str] = {}
        with database() as con:
            if con is not None:
                directory = monitor.names(con, s.bot_id)
                for q in (
                    "SELECT DISTINCT group_id FROM runs WHERE group_id IS NOT NULL",
                    "SELECT DISTINCT group_id FROM messages WHERE bot_id=?",
                    "SELECT DISTINCT group_id FROM archive WHERE bot_id=?",
                ):
                    try:
                        args = () if "runs" in q else (s.bot_id,)
                        for row in con.execute(q, args).fetchall():
                            if row[0]:
                                ids.add(str(row[0]))
                    except sqlite3.Error:
                        pass
        with open_memory() as ms:
            ids.update(ms.known_groups())
            if demo and not ids:
                ids.add("DEMO")
            blocked = s.blocked_users
            out = []
            for gid in sorted(ids - s.blocked_groups):
                out.append(
                    {
                        "group_id": gid,
                        "name": monitor.group_title(gid, directory),
                        "enabled": s.memory_for_group(gid).enabled,
                        "extraction": ms.extraction_status(gid),
                        "member_count": len(ms.list_member_profiles(gid, blocked_users=blocked)),
                        "fact_count": len(ms.list_facts(gid, blocked_users=blocked)),
                    }
                )
            return out

    def brief_settings():
        session = controller.session
        return session.orchestrator.settings if session else controller.settings

    def brief_action(gid, action, data):
        s = brief_settings()
        if not s.serve_db.is_file():
            raise ConfigError("暂无归档库。")
        mode = "rw" if action in {"draft", "topics"} else "ro"
        with closing(sqlite3.connect(s.serve_db.resolve().as_uri() + "?mode=" + mode, uri=True)) as con:
            con.row_factory = sqlite3.Row
            now = time.time()
            index = ArchiveEvidence(con, brief_settings, gid)
            index.policy(now)
            if action == "topics":
                topics = TopicIndex(index)
                topics.prepare(now)
                topics.refresh(now)
                scope = SnapshotScope(s.bot_id, gid, "admin_preview")
                return topics.snapshot(now, scope=scope).value.model_dump(mode="json")
            with open_memory() as ms:
                review = GroupReview(ms, index)
                if action == "draft":
                    sample = review.prepare(now, instance / "backups")
                    coverage = {
                        "total": sample.total, "days": sample.days, "speakers": sample.speakers,
                        "sampled": len(sample.items), "cost_cny": 0,
                    }
                    try:
                        ident = review.propose(sample, now)
                    except ConfigError as exc:
                        return {"coverage": coverage, "reason": str(exc)}
                    return {"coverage": coverage, "id": ident}
                if not installed(ms.con):
                    raise ConfigError("尚未生成群简介草稿。")
                review.decide(data.get("id"), action, now, data.get("summary"))
                return {"ok": True}

    @app.post("/api/memory/{gid}/brief/{action}")
    async def memory_review(gid: str, action: str, request: Request):
        if action not in {"draft", "approve", "reject", "withdraw", "restore", "topics", "share", "unshare"}:
            raise ConfigError("未知的简介操作。")
        data = await body(request)
        async with controller.lock:
            try:
                return await run_in_threadpool(brief_action, gid, action, data)
            except PermissionError:
                raise ConfigError("请检查本群记忆、归档和采集权限。") from None
            except sqlite3.Error:
                raise ConfigError("简介数据库不可用，请检查存储和归档状态。") from None

    @app.get("/api/memory/{gid}")
    def memory_detail(gid: str):
        s = controller.settings
        blocked = s.blocked_users
        known_members = []
        with database() as con:
            if con is not None:
                try:
                    mrows = con.execute(
                        "SELECT user_id, name FROM member_names WHERE bot_id=? AND group_id=? ORDER BY updated_at DESC",
                        (s.bot_id, gid),
                    ).fetchall()
                    known_members = [
                        {"user_id": str(r[0]), "name": str(r[1])}
                        for r in mrows
                        if str(r[0]) not in blocked and r[1]
                    ]
                except sqlite3.Error:
                    known_members = []
        with open_memory() as ms, database() as source:
            brief = None
            if source is not None:
                try:
                    brief = GroupReview(ms, ArchiveEvidence(source, brief_settings, gid)).detail(time.time())
                except (PermissionError, sqlite3.Error):
                    brief = None
            return {
                "group_id": gid,
                "brief": brief,
                "enabled": s.memory_for_group(gid).enabled,
                "engine_running": bool(controller.session),
                "profile": ms.get_group_profile(gid),
                "members": ms.list_member_profiles(gid, blocked_users=blocked),
                "facts": ms.list_facts(gid, blocked_users=blocked),
                "extraction": ms.extraction_status(gid),
                "known_members": known_members,
            }

    @app.post("/api/memory/{gid}/profile")
    async def memory_save_profile(gid: str, request: Request):
        data = await body(request)
        with open_memory() as ms:
            ms.upsert_group_profile(
                gid,
                summary=str(data.get("summary", "")),
                topics=str(data.get("topics", "")),
                style_notes=str(data.get("style_notes", "")),
                manual_notes=str(data.get("manual_notes", "")),
                locked=bool(data.get("locked", False)),
                source="manual",
            )
            return {"ok": True, "profile": ms.get_group_profile(gid)}

    @app.post("/api/memory/{gid}/members")
    async def memory_save_member(gid: str, request: Request):
        data = await body(request)
        uid = str(data.get("user_id", "")).strip()[:64]
        if not uid:
            raise ConfigError("请填写或选择成员账号")
        with open_memory() as ms:
            ms.upsert_member_profile(
                gid,
                uid,
                display_name=str(data.get("display_name", "")),
                summary=str(data.get("summary", "")),
                tags=str(data.get("tags", "")),
                manual_notes=str(data.get("manual_notes", "")),
                locked=bool(data.get("locked", False)),
                source="manual",
            )
            return {"ok": True}

    @app.post("/api/memory/{gid}/members/delete")
    async def memory_delete_member(gid: str, request: Request):
        data = await body(request)
        uid = str(data.get("user_id", "")).strip()
        if not uid:
            raise ConfigError("缺少成员账号")
        with open_memory() as ms:
            return {"ok": ms.delete_member_profile(gid, uid)}

    @app.post("/api/memory/{gid}/facts")
    async def memory_save_fact(gid: str, request: Request):
        data = await body(request)
        content = str(data.get("content", "")).strip()
        if not content:
            raise ConfigError("请填写记忆内容")
        raw_fid = data.get("fact_id")
        fact_id = int(raw_fid) if raw_fid not in (None, "") else None
        subj_uid = str(data.get("subject_user_id") or "").strip() or None
        with open_memory() as ms:
            fid = ms.save_fact(
                gid,
                content=content,
                category=str(data.get("category", "event")),
                subject_user_id=subj_uid,
                subject_name=str(data.get("subject_name", "")),
                fact_id=fact_id,
                locked=bool(data.get("locked", True)),
                source="manual",
                max_facts=controller.settings.memory.max_facts_per_group,
            )
            if fid is None:
                raise ConfigError("记忆内容无效或目标不存在")
            return {"ok": True, "fact_id": fid}

    @app.post("/api/memory/{gid}/facts/delete")
    async def memory_delete_fact(gid: str, request: Request):
        data = await body(request)
        if data.get("fact_id") is None:
            raise ConfigError("缺少记忆编号")
        with open_memory() as ms:
            return {"ok": ms.delete_fact(gid, int(data["fact_id"]))}

    @app.post("/api/memory/{gid}/extract")
    async def memory_extract(gid: str):
        extractor = getattr(controller.session, "memory_extractor", None) if controller.session else None
        if extractor is None:
            raise ConfigError("请先启动引擎再初始化群简介")
        return await extractor.extract_group(gid, manual=True)

    @app.get("/api/storage")
    async def storage():
        return [
            {
                "name": name,
                "path": str(path) if path else None,
                "bytes": path.stat().st_size if path and path.exists() else 0,
            }
            for name, path in storage_paths().items()
        ]

    @app.post("/api/storage/preview")
    async def cleanup_preview():
        if not controller.session:
            raise ConfigError("请先启动引擎以预览清理")
        return controller.session.cleanup(dry_run=True)

    @app.post("/api/storage/backup")
    async def backup():
        async with controller.lock:
            if controller.session or controller.state in {"starting", "draining"}:
                raise ConfigError("请先停止引擎再创建一致备份")
            folder = instance / "backups" / uuid4().hex
            folder.mkdir(parents=True)
            for name, path in storage_paths().items():
                if path and path.is_file():
                    with closing(
                        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
                    ) as source:
                        target = sqlite3.connect(folder / f"{name}.sqlite3")
                        try:
                            source.backup(target)
                        finally:
                            target.close()
            return {"path": str(folder), "kind": "database_snapshot"}

    @app.post("/api/demo/request")
    async def demo_request(request: Request):
        if not demo or not controller.session:
            raise ConfigError("模拟请求需要启动模拟引擎")
        data = await body(request)
        text = data.get("text", "你好")
        if not isinstance(text, str) or not 1 <= len(text) <= 4000:
            raise ConfigError("模拟输入需为 1–4000 字符")
        group = data.get("group_id", "DEMO")
        if not isinstance(group, str) or not group.strip() or len(group) > 64:
            raise ConfigError("模拟群号需为 1–64 字符")
        s = controller.settings
        event = {
            "post_type": "message",
            "message_type": "group",
            "self_id": s.bot_id,
            "group_id": group,
            "user_id": "DEMO_USER",
            "sender": {"nickname": "模拟成员"},
            "message_id": uuid4().hex,
            "time": int(time.time()),
            "message": [
                {"type": "at", "data": {"qq": s.bot_id}},
                {"type": "text", "data": {"text": text}},
            ],
        }
        result = controller.session.holder["intake"].intake(event)
        return {"status": result.status}

    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("text/css", ".css")
    static = Path(__file__).with_name("static")
    app.mount("/assets", StaticFiles(directory=static), name="assets")

    @app.get("/")
    async def index():
        return FileResponse(static / "index.html")

    return app
