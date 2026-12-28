"""One-time background initialization. No external calls."""

from contextlib import closing
from dataclasses import replace
import json

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.usage import RequestUsage
import pytest

from group_agent.config import Collection, MemorySpec, ModelCredentials
from group_agent.group_topics import HOUR
from group_agent.memory import MemoryExtractor, MemoryStore, _cn_day
from group_agent.models import Ledger
from group_agent.store import Store
from test_group_review import seed
from test_memory import _model_spec
from test_memory_evidence import Lab, NOW
from test_session import prompt_text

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
        self.calls = []
        self.before_return = lambda: None
        self.output = {
            "group_summary": "长期讨论编程与开源工具",
            "group_topics": "软件开发、开源",
            "group_style_notes": "交流技术经验",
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

    seed(lab.con, "BOT", NOW, group="G")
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
    assert result[0]["group_changed"]
    model.client.aio.aclose.assert_awaited_once()


async def test_provider_init_failure_records_status_and_keeps_cursor(lab, monkeypatch):
    seed(lab.con, "BOT", NOW, group="G")
    lab.extractor.model_builder = None

    def fail(*args):
        raise ValueError("private details")

    monkeypatch.setattr("group_agent.memory.load_model_credentials", fail)
    result = await lab.run()
    assert result["status"] == "init_error:setup"
    state = lab.memory.extraction_status("G")
    assert state["last_status"] == "init_error:setup"
    assert state["last_seq"] == 0
    lab.now += 2 * 86400
    assert (await lab.run())["status"] == "manual_retry"


@pytest.mark.parametrize("failure", ["format", "timeout", "provider", "budget"])
async def test_initialization_has_one_request_and_safe_failure_status(lab, failure):
    seed(lab.con, "BOT", NOW, group="G")
    seen = []

    async def respond(messages, info):
        seen.append([tool.name for tool in info.output_tools])
        if failure == "timeout":
            raise TimeoutError("private details")
        if failure == "provider":
            raise RuntimeError("private details")
        return ModelResponse(parts=[ToolCallPart("submit_memory", {"group_summary": "不完整"})])

    lab.extractor.model_builder = lambda *_: FunctionModel(respond)
    if failure == "budget":
        lab.extractor.ledger = Ledger(0.0000001)
    result = await lab.run(manual=True)
    assert result["status"] == f"init_error:{failure}"
    assert lab.memory.extraction_status("G")["last_status"] == result["status"]
    assert not lab.memory.get_group_profile("G")
    assert (await lab.run())["status"] == "manual_retry"
    assert seen == ([] if failure == "budget" else [["submit_memory"]])


async def test_initialization_is_once_even_with_manual_extraction(lab):
    seed(lab.con, "BOT", NOW, group="G")
    lab.burst()
    lab.output["new_facts"] = [{"content": "不应新增"}]
    lab.output["recent_topics"] = [{"topic": "Gemini", "evidence_refs": ["E1"]}]
    lab.memory.upsert_member_profile("G", "p0", summary="原有印象")
    first = await lab.run()
    assert first["group_changed"] and first["processed"] == 120
    assert "<initial_sample>" in lab.calls[0]
    assert all(s not in lab.calls[0] for s in ("敏感昵称", "原有印象", "<chat_batch>", "近期话题词表"))
    assert lab.memory.get_members("G", ["p0"])[0]["summary"] == "原有印象"
    assert not lab.memory.list_facts("G")
    original = lab.memory.get_group_profile("G")
    assert original["summary"] == lab.output["group_summary"]
    lab.now += 10 * 86400
    lab.burst("later")
    assert (await lab.run())["status"] == "already_initialized"
    assert (await lab.run(manual=True))["status"] == "already_initialized"
    assert lab.memory.get_group_profile("G") == original
    assert lab.memory.upsert_group_profile("G", summary="管理员更新", source="manual")
    assert (await lab.extractor.run_once())[0]["status"] == "already_initialized"
    assert len(lab.calls) == 1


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
    assert not result.get("group_changed")
    assert (lab.memory.get_group_profile("G") or {}).get("summary", "") == (
        "人工" if reason == "edited" else ""
    )
    assert not lab.memory.list_member_profiles("G")
    assert len(lab.calls) == int(reason == "edited")


@pytest.mark.parametrize("case", ["recalled", "collection", "block", "archive", "memory"])
async def test_policy_and_source_rechecked_before_applying(lab, case):
    seed(lab.con, "BOT", NOW, group="G")

    def change():
        if case == "recalled":
            lab.con.execute("DELETE FROM archive WHERE group_id='G'")
        elif case == "collection":
            lab.cfg = replace(lab.cfg, collection=Collection(disabled_groups=frozenset({"G"})))
        elif case == "block":
            lab.cfg = replace(lab.cfg, blocked_users=frozenset({"member0"}))
        elif case == "archive":
            lab.cfg = replace(lab.cfg, archive=replace(lab.cfg.archive, enabled=False))
        else:
            lab.cfg = replace(lab.cfg, memory=MemorySpec(enabled=False))

    lab.before_return = change
    assert (await lab.run())["status"] == "init_changed"
    assert not lab.memory.get_group_profile("G")
    assert not lab.memory.list_member_profiles("G")


async def test_coverage_checks_are_local_and_manual_initialization_respects_budget(lab):
    lab.burst()
    assert (await lab.run())["status"] == "insufficient_sample"
    seed(lab.con, "BOT", NOW, group="G")
    assert (await lab.run())["status"] == "interval_wait"
    lab.con.execute(
        "INSERT INTO usage_ledger(day, created_at, provider, model, task, cost_cny) "
        "VALUES (?, ?, 'test', 'test', 'memory_extract', 2.0)", (_cn_day(NOW), NOW)
    )
    assert (await lab.run(manual=True))["status"] == "budget_capped"
    assert not lab.calls
    lab.now += 24 * HOUR
    assert (await lab.run())["status"] == "ok"
    assert len(lab.calls) == 1


async def test_empty_response_waits_for_explicit_retry(lab):
    seed(lab.con, "BOT", NOW, group="G")
    lab.output["group_summary"] = ""
    assert (await lab.run())["status"] == "init_empty"
    lab.now += 24 * HOUR
    assert (await lab.run())["status"] == "manual_retry"
    lab.output["group_summary"] = "开发群"
    assert (await lab.run(manual=True))["status"] == "ok"
    assert len(lab.calls) == 2


async def test_only_opted_in_groups_initialize_and_restarts_are_free(lab):
    for group in ("G", "other"):
        seed(lab.con, "BOT", NOW, group=group)
    lab.cfg = replace(
        lab.cfg, memory=MemorySpec(enabled=False),
        group_profiles={"G": {"enabled": True, "memory": {"enabled": True}}},
    )
    first = await lab.extractor.run_once()
    assert len(first) == 1 and first[0]["group_id"] == "G" and first[0]["group_changed"]
    assert not lab.memory.get_group_profile("other")
    lab.now += 7 * 86400
    restarted = MemoryExtractor(
        store=lab.store, memory=lab.memory, settings_getter=lambda: lab.cfg,
        ledger=Ledger(10), clock=lambda: lab.now,
        model_builder=lambda *_: pytest.fail("initialized groups must not call the model again"),
    )
    assert (await restarted.run_once())[0]["status"] == "already_initialized"
    assert len(lab.calls) == 1
