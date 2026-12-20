"""Synthetic periodic memory updates. No external calls."""

from contextlib import closing
from dataclasses import replace
import json

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.usage import RequestUsage
import pytest

from group_agent.config import Collection, MemorySpec, ModelCredentials
from group_agent.group_snapshot import SnapshotScope
from group_agent.group_topics import HOUR, TopicIndex
from group_agent.contracts import Message
from group_agent.memory import MemoryExtractor, MemoryStore, MemoryTools
from group_agent.models import Ledger
from group_agent.store import Store
from test_group_review import seed
from test_memory import _model_spec
from test_memory_evidence import Lab, NOW
from test_session import prompt_text

SCOPE = SnapshotScope("BOT", "G", "test")


class Updates(Lab):
    def __init__(self, store, memory):
        super().__init__(store)
        self.cfg = replace(
            self.cfg,
            models={"gemini": _model_spec()},
            model_roles={"memory": "gemini"},
            memory=MemorySpec(enabled=True, min_messages=5),
        )
        self.memory = memory
        self.topics = TopicIndex(self.index)
        self.calls = []
        self.before_return = lambda: None
        self.output = {
            "group_summary": "长期讨论编程与开源工具",
            "members": [
                {
                    "member_ref": "M1",
                    "summary": "似乎喜欢摄影",
                    "tags": "摄影",
                    "basis": "observation",
                    "evidence_refs": ["E1"],
                }
            ],
        }
        self.extractor = MemoryExtractor(
            store=store,
            memory=memory,
            settings_getter=lambda: self.cfg,
            ledger=Ledger(10),
            clock=lambda: self.now,
            model_builder=lambda *_: FunctionModel(
                self.respond, profile=ModelProfile(supports_json_schema_output=True)
            ),
        )

    async def respond(self, messages, info):
        self.calls.append(prompt_text(messages[-1]))
        self.before_return()
        if info.output_tools and info.model_request_parameters.output_mode == "tool":
            part = ToolCallPart(info.output_tools[0].name, self.output)
        else:
            part = TextPart(json.dumps(self.output, ensure_ascii=False))
        return ModelResponse(parts=[part], usage=RequestUsage(input_tokens=100, output_tokens=30))

    def burst(self, prefix="m"):
        for i, text in enumerate(["在研究拍照", "这代画质好多了", "我也试了下", "在吗", "谢谢"]):
            self.add(f"{prefix}{i}", text, user=f"p{i}", t=self.now)

    async def run(self, manual=False):
        return await self.extractor.extract_group("G", manual=manual)


@pytest.fixture
def lab():
    with closing(Store(":memory:")) as store, closing(MemoryStore()) as memory:
        yield Updates(store, memory)


async def test_provider_factory_returns_one_model_and_batch_closes_client(lab, monkeypatch):
    from unittest.mock import AsyncMock

    lab.burst()
    lab.extractor.model_builder = None
    creds = ModelCredentials("https://example.invalid", "test")
    monkeypatch.setattr("group_agent.memory.load_model_credentials", lambda *_: creds)
    model = FunctionModel(lab.respond, profile=ModelProfile(supports_json_schema_output=True))
    model.client = AsyncMock()

    def build(spec, credentials):
        assert spec == lab.cfg.models["gemini"] and credentials is creds
        return model

    monkeypatch.setattr("group_agent.memory.build_pai_model", build)
    result = await lab.extractor.run_once()
    assert result[0]["members_changed"] == 1
    model.client.aio.aclose.assert_awaited_once()


async def test_provider_init_failure_records_status_and_keeps_cursor(lab, monkeypatch):
    lab.burst()
    lab.extractor.model_builder = None

    def fail(*args):
        raise ValueError("private details")

    monkeypatch.setattr("group_agent.memory.load_model_credentials", fail)
    result = await lab.run()
    assert result["error"] == "ModelCallError"
    state = lab.memory.extraction_status("G")
    assert state["last_status"] == "error:ModelCallError"
    assert state["last_seq"] == 0
    assert (await lab.run())["status"] == "interval_wait"


async def test_initialization_is_once_even_with_manual_extraction(lab):
    seed(lab.con, "BOT", NOW, group="G")
    lab.burst()
    first = await lab.run()
    assert first["group_changed"] and first["members_changed"] == 1
    assert "<initial_sample>" in lab.calls[0]
    assert "敏感昵称" not in lab.calls[0]
    original = lab.memory.get_group_profile("G")
    assert original["summary"] == lab.output["group_summary"]
    lab.output["group_summary"] = "一次热点"
    lab.now += 10 * 86400
    lab.burst("later")
    assert not (await lab.run())["group_changed"]
    assert "<initial_sample>" not in lab.calls[-1]
    lab.burst("manual")
    assert not (await lab.run(manual=True))["group_changed"]
    assert lab.memory.get_group_profile("G") == original
    assert lab.memory.upsert_group_profile("G", summary="管理员更新", source="manual")
    assert lab.memory.get_group_profile("G")["summary"] == "管理员更新"
    assert (await lab.run(manual=True))["status"] == "no_new_messages"
    assert len(lab.calls) == 3


@pytest.mark.parametrize("reason", ["too_few", "blocked", "saved", "archive_off", "edited"])
async def test_cannot_initialize_against_policy_or_admin_intent(lab, reason):
    seed(lab.con, "BOT", NOW, group="G", count=290 if reason == "too_few" else 310)
    lab.burst()
    if reason == "blocked":
        lab.cfg = replace(lab.cfg, blocked_users=frozenset(f"member{i}" for i in range(5)))
    if reason == "saved":
        lab.memory.upsert_group_profile("G", summary="", source="manual")
    if reason == "archive_off":
        lab.cfg = replace(lab.cfg, archive=replace(lab.cfg.archive, enabled=False))
    if reason == "edited":
        lab.before_return = lambda: lab.memory.upsert_group_profile(
            "G", summary="人工", source="manual"
        )
    result = await lab.run()
    assert not result["group_changed"]
    assert (lab.memory.get_group_profile("G") or {}).get("summary", "") == (
        "人工" if reason == "edited" else ""
    )
    assert result["members_changed"] == 1


async def test_model_impression_correction_and_noop(lab):
    lab.burst()
    assert (await lab.run())["members_changed"] == 1
    first = lab.memory.get_members("G", ["p0"])[0]
    assert first["tags"] == "摄影"
    lab.burst("dup")
    assert (await lab.run())["status"] == "interval_wait"
    lab.now += 4 * HOUR
    assert (await lab.run())["members_changed"] == 0
    assert lab.memory.get_members("G", ["p0"])[0] == first
    lab.add("correct", "其实我只是借用相机，平时画画", user="p0", t=lab.now)
    lab.output["members"][0].update(basis="correction", summary="平时画画", tags="")
    assert (await lab.run(True))["members_changed"] == 1
    row = lab.memory.get_members("G", ["p0"])[0]
    assert row["summary"] == "平时画画" and row["tags"] == ""
    assert "成员更新 1 人" in lab.memory.extraction_status("G")["last_summary"]


@pytest.mark.parametrize("case", ["conflict", "unknown", "other", "uncertain", "locked", "edit"])
async def test_unsupported_updates_do_not_create_admin_work(lab, case):
    lab.burst()
    candidate = lab.output["members"][0]
    if case == "conflict":
        lab.output["members"].append(dict(candidate, summary="不喜欢摄影"))
    if case == "unknown":
        candidate["evidence_refs"] = ["E99"]
    if case == "other":
        candidate["evidence_refs"] = ["E2"]
    if case == "uncertain":
        candidate["basis"] = "uncertain"
    if case == "locked":
        lab.memory.upsert_member_profile("G", "p0", summary="锁定", locked=True)
    if case == "edit":
        lab.before_return = lambda: lab.memory.upsert_member_profile("G", "p0", summary="手改")
    lab.output["new_facts"] = [
        {"category": "preference", "content": "偏好", "evidence_refs": ["E1"]},
        {"member_ref": "M99", "content": "错误指代", "evidence_refs": ["E1"]},
    ]
    result = await lab.run()
    assert result["skipped"] == (4 if case == "conflict" else 3)
    assert not result["members_changed"]
    assert not lab.memory.list_facts("G")
    assert all(row["summary"] in ("手改", "锁定") for row in lab.memory.list_member_profiles("G"))
    assert len(lab.calls) == 1


@pytest.mark.parametrize("case", ["recalled", "collection", "block"])
async def test_policy_and_source_rechecked_before_applying(lab, case):
    lab.burst()

    def change():
        if case == "recalled":
            lab.store.revoke("BOT", "G", "m0", "p0")
        elif case == "collection":
            lab.cfg = replace(lab.cfg, collection=Collection(disabled_groups=frozenset({"G"})))
        else:
            lab.cfg = replace(lab.cfg, blocked_users=frozenset({"p0"}))

    lab.before_return = change
    assert (await lab.run())["status"] == "batch_changed"
    assert not lab.memory.list_member_profiles("G")
    assert lab.memory.extraction_status("G")["last_seq"] == 0


async def test_model_topics_use_source_time_not_extraction_time(lab):
    lab.topics.prepare(NOW)
    lab.burst()
    lab.output["recent_topics"] = [
        {"topic": "Gemini", "evidence_refs": ["E1", "E2", "E3", "E3", "E404"]},
        {"topic": "私有昵称", "evidence_refs": ["E1", "E2"]},
    ]
    lab.now += 6 * HOUR
    assert (await lab.run())["topics_added"] == 3
    assert len(lab.calls) == 1

    def snap(at):
        return lab.topics.snapshot(at, scope=SCOPE).value

    assert not snap(lab.now - 1).dynamic_topics
    current = snap(lab.now)
    assert [(s.topic, s.strength) for s in current.dynamic_topics] == [("Gemini", 0.5)]
    assert not current.long_term_topics and "私有" not in current.model_dump_json()
    assert not snap(NOW + 72 * HOUR).dynamic_topics
    lab.store.revoke("BOT", "G", "m0", "p0")
    lab.store.revoke("BOT", "G", "m1", "p1")
    assert not snap(lab.now).dynamic_topics
    assert lab.con.execute("SELECT count(*) FROM archive_topic_annotations").fetchone()[0] == 1


async def test_unprepared_topics_are_not_enabled_by_extraction(lab):
    lab.burst()
    lab.output["recent_topics"] = [{"topic": "Gemini", "evidence_refs": ["E1", "E2"]}]
    assert (await lab.run())["topics_added"] == 0
    assert not lab.topics.prepared()
    assert "近期话题词表" not in lab.calls[0]


@pytest.mark.parametrize("during_call", [True, False])
async def test_old_extraction_cannot_overwrite_live_correction(lab, during_call, monkeypatch):
    monkeypatch.setattr("group_agent.memory.time.time", lambda: NOW + 1)
    lab.burst()
    lab.memory.upsert_member_profile("G", "p0", summary="在学摄影", now=NOW - 10)
    question = Message(
        "BOT", "G", "correction", "p0", ({"type": "text", "data": {"text": "我现在只画画了"}},)
    )

    def correct():
        tools = MemoryTools(lab.memory, "G", request=question, can_update=lambda: True)
        tools.bind({"p0": "提问人"}, "p0")
        tools.get_member_profile("M1")
        assert "已更新" in tools.update_member_profile("只画画了", "现在画画", "在学摄影")

    if during_call:
        lab.before_return = correct
    else:
        correct()
    assert (await lab.run())["members_changed"] == 0
    assert lab.memory.get_members("G", ["p0"])[0]["summary"] == "现在画画"
