import json

import pytest

from group_agent.automation import AutomationHost, AutomationStore
from group_agent.automation.plugins import ScheduledMessagePlugin
from group_agent.config import ConfigError, load_settings
from group_agent.config_service import ConfigService, build_bundle, effective, materialize, schema
from group_agent.runtime import application_plan


def example():
    return {
        "schema_version": 1,
        "automation": {
            "enabled": True,
            "live_send": False,
            "plugins": {"scheduled_message": {"enabled": True}},
            "tasks": {
                "notice": {
                    "plugin": "scheduled_message",
                    "enabled": True,
                    "groups": ["private-target"],
                    "trigger": {"kind": "daily", "at": "08:01"},
                    "options": {"text": "private-preview"},
                },
            },
        },
    }


async def test_draft_publish_preview_and_rollback(tmp_path):
    service = ConfigService(tmp_path / "config")
    old = service.save_draft({"schema_version": 1})
    assert not old.settings.automation.enabled
    assert "automation" not in materialize(old)
    first = service.publish(old.path, None)
    draft = service.save_editor(example(), {}, expected=old.revision)
    assert not load_settings(service.root).automation.enabled
    assert application_plan(old.settings, draft.settings)["maintenance"]
    assert schema()["automation"]["enabled"]["default"] is False
    diff = service.diff(draft.path)
    assert diff["automation.enabled"]["after"] is True
    assert diff["automation.tasks.notice.groups"]["after"] == "[redacted]"
    assert diff["automation.tasks.notice.options.text"]["after"] == "[redacted]"
    assert "private-target" not in json.dumps(effective(draft))
    assert "private-preview" not in json.dumps(effective(draft))
    second = service.publish(draft.path, first["revision"])
    settings = load_settings(service.root)
    assert settings.automation.tasks["notice"].mode == "preview"
    with pytest.raises(TypeError):
        settings.automation.tasks["notice"].options["text"] = "changed"
    assert not list(tmp_path.rglob("*.sqlite3"))

    now = 0.0

    def clock():
        return now

    store = AutomationStore(tmp_path / "automation.sqlite3", clock=clock)
    host = AutomationHost(store, clock=clock)
    host.register_plugin(ScheduledMessagePlugin())
    await host.start(settings.automation)
    now = 60.0
    assert await host.run_due() == 1
    assert store.preview_rows()[0]["text"] == "private-preview"
    await host.stop()
    service.rollback(first["revision"], second["revision"])
    await host.start(load_settings(service.root).automation)
    now += 86400
    assert await host.run_due() == 0
    assert store.task_rows()[0]["next_run_at"] is None
    assert len(store.preview_rows()) == 1
    await host.stop()
    store.close()


@pytest.mark.parametrize("level", ["global", "plugin", "task"])
async def test_all_three_switches_default_off(tmp_path, level):
    data = example()
    config = data["automation"]
    {
        "global": config,
        "plugin": config["plugins"]["scheduled_message"],
        "task": config["tasks"]["notice"],
    }[level].pop("enabled")
    settings = build_bundle(data, tmp_path / "settings.toml").settings
    store = AutomationStore(tmp_path / "automation.sqlite3")
    host = AutomationHost(store, clock=lambda: 0)
    plugin = ScheduledMessagePlugin()
    host.register_plugin(plugin)
    await host.start(settings.automation)
    assert getattr(plugin, "started", False) == (level == "task")
    assert await host.run_due(now=60) == 0
    await host.stop()
    store.close()


async def test_missing_plugin_preserved_and_isolated(tmp_path):
    data = example()
    config = data["automation"]
    config["plugins"]["missing"] = {"enabled": True}
    config["tasks"]["other"] = {**config["tasks"]["notice"], "plugin": "missing"}
    draft = ConfigService(tmp_path).save_draft(data)
    settings = load_settings(draft.path)
    assert settings.automation.tasks["other"].plugin_id == "missing"
    store = AutomationStore(tmp_path / "automation.sqlite3")
    host = AutomationHost(store, clock=lambda: 0)
    host.register_plugin(ScheduledMessagePlugin())
    await host.start(settings.automation)
    assert host.plugin_errors == {"missing": "MissingPlugin"}
    assert await host.run_due(now=60) == 1
    assert [r["task_id"] for r in store.preview_rows()] == ["notice"]
    await host.stop()
    store.close()


@pytest.mark.parametrize(
    "key, value",
    [
        ("live_send", "yes"),
        ("enabled", "false"),
        ("plugins.scheduled_message.enabled", 1),
        ("plugins.scheduled_message.entrypoint", "some.module"),
        ("tasks.notice.plugin", "undeclared"),
        ("tasks.notice.enabled", 1),
        ("tasks.notice.mode", "invalid"),
        ("tasks.notice.groups", []),
        ("tasks.notice.groups", "group"),
        ("tasks.notice.groups", ["group", "group"]),
        ("tasks.notice.trigger.at", "25:10"),
        ("tasks.notice.trigger.timezone", "../invalid"),
        ("tasks.notice.trigger.every_seconds", 2),
        ("tasks.notice.trigger.invalid", False),
        ("tasks.notice.options.text", " "),
        ("tasks.notice.options.token", "private-value"),
    ],
)
def test_reject_invalid_draft_before_write(tmp_path, key, value):
    data = example()
    node = data["automation"]
    *parents, leaf = key.split(".")
    for parent in parents:
        node = node[parent]
    node[leaf] = value
    with pytest.raises(ConfigError, match="automation") as error:
        ConfigService(tmp_path).save_draft(data)
    assert "private-value" not in str(error.value)
    assert not (tmp_path / "draft.toml").exists()
