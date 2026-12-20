import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from group_agent.admin.cli import initialize
from group_agent.admin.server import create_app
from group_agent.config_service import ConfigService, load_bundle, materialize
from group_agent.runtime import RuntimeController


def instance(root, *, enabled=True, interval=3600):
    key = initialize(root)
    service = ConfigService(root / "config-history")
    if enabled:
        draft = load_bundle(service.root / "draft.toml")
        data = materialize(draft)
        data["automation"] = {
            "enabled": True,
            "plugins": {"scheduled_message": {"enabled": True}},
            "tasks": {
                "notice": {
                    "plugin": "scheduled_message",
                    "enabled": True,
                    "groups": ["g1", "g2"],
                    "trigger": {"kind": "interval", "every_seconds": interval},
                    "options": {"text": "only in preview"},
                },
            },
        }
        saved = service.save_draft(data, expected=draft.revision)
        service.publish(saved.path, service.status()["revision"])
    return key, load_bundle(service.root).settings


def test_authenticated_preview_history_pause_and_backup(tmp_path):
    key, _ = instance(tmp_path)
    app = create_app(tmp_path, demo=True, allowed_hosts={"testserver"})
    prefix = "/api/automation"
    headers = {"X-Qunbot-Request": "1"}
    with TestClient(app) as client:
        assert client.get(prefix + "/tasks").status_code == 401
        client.post("/api/login", json={"key": key}, headers=headers).raise_for_status()
        assert client.post(prefix + "/pause").status_code == 403
        client.headers.update(headers)
        assert client.get(prefix + "/executions").json() == []
        assert client.get(prefix + "/status").json()["state"] == "stopped"
        assert not (tmp_path / "demo/automation").exists()
        assert client.post("/api/runtime/start").json()["state"] == "running"
        assert client.get(prefix + "/status").json()["state"] == "running"
        assert client.get(prefix + "/plugins").json()[0]["enabled"]
        task = client.get(prefix + "/tasks").json()[0]
        assert task["next_run_at"] is not None and "options" not in task
        preview = prefix + "/tasks/notice/preview"
        assert client.post(prefix + "/tasks/missing/preview").status_code == 404
        result = client.post(preview, json={"target": "other", "mode": "live"}).json()
        assert result["execution"]["status"] == "succeeded"
        assert result["execution"]["trigger_key"].startswith("manual:")
        assert {row["group_id"] for row in result["deliveries"]} == {"g1", "g2"}
        assert all(row["state"] == "preview" for row in result["deliveries"])
        assert client.get(prefix + "/tasks").json()[0] == task
        assert client.get(prefix + "/deliveries?task_id=other").json() == []
        assert len(client.get(prefix + "/deliveries?limit=1&offset=1").json()) == 1
        assert client.get(prefix + "/deliveries?limit=101").status_code == 422
        assert client.post(prefix + "/pause").json()["state"] == "paused"
        assert client.post(preview).status_code == 400
        assert client.get("/api/status").json()["state"] == "running"
        assert client.post("/api/runtime/stop").json()["state"] == "stopped"
        assert client.get(prefix + "/executions").json() == [result["execution"]]
        backup = Path(client.post("/api/storage/backup").json()["path"])
        assert (backup / "automation.sqlite3").is_file()
        assert not (tmp_path / "automation").exists()
        client.post("/api/runtime/start").raise_for_status()
        assert client.get(prefix + "/status").json()["paused"]
        client.post("/api/runtime/pause").raise_for_status()
        assert client.post(prefix + "/resume").json()["state"] == "paused"
        assert client.post(preview).status_code == 400
        client.post("/api/runtime/resume").raise_for_status()
        assert client.post(preview).json()["execution"]["status"] == "succeeded"
        assert len(client.get(prefix + "/deliveries").json()) == 4


def test_admin_can_publish_demo_task_but_not_an_arbitrary_group(tmp_path):
    key, _ = instance(tmp_path, enabled=False)
    app = create_app(tmp_path, demo=True, allowed_hosts={"testserver"})
    with TestClient(app, headers={"X-Qunbot-Request": "1"}) as client:
        client.post("/api/login", json={"key": key}).raise_for_status()
        assert "/assets/automation.js" in client.get("/").text
        assert client.get("/assets/automation.js").is_success
        config = client.get("/api/config").json()
        assert "scheduled_message" in config["automation_plugins"]
        task = {
            "plugin": "scheduled_message",
            "enabled": True,
            "groups": ["UNKNOWN"],
            "trigger": {"kind": "daily", "at": "08:00"},
            "options": {"text": "早上好"},
        }
        config["data"]["automation"] = {
            "enabled": True,
            "plugins": {"scheduled_message": {"enabled": True}},
            "tasks": {"morning": task},
        }
        draft = {
            "data": config["data"],
            "prompts": config["prompts"],
            "expected": config["draft_revision"],
        }
        assert client.post("/api/config/draft", json=draft).status_code == 400
        task["groups"] = ["DEMO"]
        saved = client.post("/api/config/draft", json=draft)
        saved.raise_for_status()
        assert not client.get("/api/automation/status").json()["enabled"]
        published = client.post(
            "/api/config/apply",
            json={
                "draft_revision": saved.json()["draft_revision"],
                "expected": config["published_revision"],
            },
        )
        published.raise_for_status()
        assert client.post("/api/runtime/start").json()["state"] == "running"
        result = client.post("/api/automation/tasks/morning/preview")
        assert result.json()["deliveries"][0]["text"] == "早上好"


async def test_agent_drives_scheduled_preview_and_releases_worker(tmp_path):
    _, settings = instance(tmp_path, interval=1)
    controller = RuntimeController(settings, dry_models=True, offline=True, cleanup=False)
    try:
        assert (await controller.start())["state"] == "running"
        service = controller.session.automation
        worker = service.worker
        async with asyncio.timeout(5):
            while not service.store.preview_rows():
                await asyncio.sleep(0.05)
        assert len(service.store.preview_rows()) == 2
        assert controller.status()["active"] == 0
    finally:
        await controller.stop()
    assert worker.done()
    assert service.store is None and service.host is None


async def test_disabled_does_not_create_store(tmp_path):
    _, settings = instance(tmp_path, enabled=False)
    controller = RuntimeController(settings, dry_models=True, offline=True, cleanup=False)
    try:
        assert (await controller.start())["state"] == "running"
        assert controller.session.automation is None
    finally:
        await controller.stop()
    assert not list(tmp_path.rglob("automation.sqlite3"))


def test_broken_store_isolated_from_question_answering(tmp_path):
    key, _ = instance(tmp_path)
    path = tmp_path / "demo/automation/automation.sqlite3"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not a sqlite database")
    app = create_app(tmp_path, demo=True, allowed_hosts={"testserver"})
    with TestClient(app, headers={"X-Qunbot-Request": "1"}) as client:
        client.post("/api/login", json={"key": key}).raise_for_status()
        assert client.post("/api/runtime/start").json()["state"] == "running"
        assert client.get("/api/automation/status").json()["state"] == "failed"
        assert client.get("/api/automation/deliveries").status_code == 503
        assert client.post("/api/demo/request", json={"text": "你好"}).status_code == 200
