"""M5 to M7 to the rule-only scorer, with deterministic archive arrivals."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3

import pytest
from pydantic import ValidationError

from group_agent.automation.plugins.wire_news import WireFilterContext, WireItem, WireNewsFilter
from group_agent.config import Collection
from group_agent.group_snapshot import GroupSnapshotV2, SnapshotScope, select_snapshot
from group_agent.group_topics import TopicIndex, HOUR
from group_agent.store import ARCHIVE_INSERT, Store
from group_agent.topic_terms import topic_matches
from test_memory_evidence import Lab, NOW

SCOPE = SnapshotScope("BOT", "G", "wire_news")
DAY = 24 * HOUR


def test_v2_fixture_scores():
    fixture = Path(__file__).parents[1] / "replay" / "group_snapshot_v2.json"
    value = GroupSnapshotV2.model_validate_json(fixture.read_bytes())
    assert score(value, "Gemini API 更新").score == 0.60
    assert score(value, "余震通报").score == 0.30
    assert score(value, "GitHub 发布新工具").score == 0.40
    assert score(value, "国际原油价格").score == 0


def test_failed_index_batch_retries_without_losing_pending_work(lab):
    burst(lab)
    lab.con.executescript("""
        CREATE TRIGGER interrupt_hits BEFORE INSERT ON archive_topic_hits
        WHEN NEW.arrival=2 BEGIN SELECT RAISE(ABORT,'interrupted'); END;
    """)
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        lab.topics.refresh(NOW)
    assert not lab.con.execute("SELECT 1 FROM archive_topic_hits").fetchone()
    lab.con.execute("DROP TRIGGER interrupt_hits")
    assert lab.topics.refresh(NOW) == 3
    assert lab.topics.refresh(NOW) == 0


@pytest.fixture
def lab():
    with closing(Store()) as store:
        env = Lab(store)
        env.topics = TopicIndex(env.index)
        env.topics.prepare(NOW)
        yield env


def snapshot(lab, at=NOW):
    lab.topics.refresh(at)
    return lab.topics.snapshot(at, scope=SCOPE).value


def chat(lab, mid, user, text, at=NOW, *, source="live", reply=None):
    with lab.con:
        lab.con.execute(
            ARCHIVE_INSERT, ("BOT", "G", mid, user, at, reply, text, source, "私有昵称")
        )


def burst(lab, topic="Gemini", at=NOW):
    for i in range(3):
        chat(lab, f"{topic}{at}{i}", f"person{i}", f"{topic}发布消息 {i}", at)


def score(value, title, **kwargs):
    return WireNewsFilter().score(
        WireItem.from_mapping({"id": 1, "title": title}),
        WireFilterContext.from_snapshot(value, **kwargs),
    )


def test_decay_aliases_reheat_and_expiry(lab):
    burst(lab)
    first = snapshot(lab)
    assert first.dynamic_topics[0].strength == 1
    assert not first.long_term_topics
    assert score(first, "Google DeepMind 更新").score == 0.60
    assert score(first, "Google DeepMind 更新", blocked_terms=("更新",)).tier == "blocked"
    for age in (1, 6, 12, 24, 48, 71):
        value = snapshot(lab, NOW + age * HOUR)
        assert value.dynamic_topics[0].strength == pytest.approx(2 ** (-age / 6), abs=1e-8)
        assert value.revision != first.revision
    cooled = snapshot(lab, NOW + 6 * HOUR)
    assert score(cooled, "Gemini 新功能").score == 0.30
    expiring = snapshot(lab, NOW + 72 * HOUR - 10)
    assert expiring.expires_at.timestamp() == NOW + 72 * HOUR
    assert not snapshot(lab, NOW + 72 * HOUR).dynamic_topics
    lab.now = NOW + 6 * HOUR
    chat(lab, "new", "person0", "Gemini 更新了", lab.now)
    assert snapshot(lab, lab.now).dynamic_topics[0].strength == pytest.approx(2 / 3)
    assert topic_matches("trust, copilotXYZ, abcGemini") == ()
    assert topic_matches("ＧＰＵ、英伟达和NVIDIA") == ("NVIDIA", "显卡")


def test_one_group_score_when_long_and_dynamic_overlap(lab):
    for i in (4, 5, 6):
        lab.now = NOW - i * DAY
        chat(lab, str(i), f"user{i}", f"Gemini 版本 {i}", lab.now)
    lab.now = NOW
    burst(lab)
    burst(lab, "Claude")
    value = snapshot(lab)
    assert value.long_term_topics == ("Gemini",)
    hit = score(value, "Claude 与 Gemini 同日更新")
    assert hit.score == 0.60 and len(hit.reasons) == 1
    assert score(snapshot(lab, NOW + 6 * HOUR), "Gemini").score == 0.40
    assert score(value, "Gemini", manual_terms=("Gemini",)).score == 0.70
    assert not snapshot(lab, NOW + 31 * DAY).long_term_topics


def test_daily_rollover_and_day_threshold(lab):
    midnight = NOW - 14 * HOUR
    for i in range(3):
        lab.now = midnight - i * DAY
        chat(lab, str(i), f"user{i}", f"地震预警 {i}", lab.now)
    before = snapshot(lab, midnight + DAY - 1)
    assert before.expires_at.timestamp() == midnight + DAY
    assert not before.long_term_topics
    assert snapshot(lab, midnight + DAY).long_term_topics == ("地震",)


def test_spam_copies_self_replies_and_cross_group(lab):
    for i in range(510):
        chat(lab, str(i), "one", f"火锅第 {i} 次")
    chat(lab, "copy", "two", "火锅第 1 次！！！")
    chat(lab, "bot", "BOT", "新闻 火锅店开业")
    chat(lab, "echo", "three", "新闻，火锅店开业！")
    chat(lab, "reply", "four", "火锅是哪家", reply="bot")
    chat(lab, "missing", "five", "火锅怎么了", reply="lost")
    lab.add("foreign", "火锅", "out", group="B")
    assert lab.topics.refresh(NOW) == 513
    assert lab.topics.refresh(NOW) == 0
    assert not snapshot(lab).dynamic_topics
    chat(lab, "another", "two", "火锅还是烧烤")
    assert snapshot(lab).dynamic_topics[0].strength == pytest.approx(2 / 3)
    assert not snapshot(lab).long_term_topics


def test_unknown_and_late_sources_do_not_generate_heat(tmp_path):
    path = tmp_path / "archive.sqlite3"
    with closing(Store(path)) as store:
        lab = Lab(store)
        burst(lab, "旧消息 Gemini")
        lab.topics = TopicIndex(lab.index)
        lab.topics.prepare(NOW)
        for source in ("import", "self_sync", "backfill"):
            for i in range(3):
                chat(lab, source + str(i), str(i), f"Gemini {source} {i}", source=source)
        lab.now = NOW + 10
        burst(lab, "Claude", NOW - 6 * HOUR)
        burst(lab, "地震", NOW + 40)
        assert not snapshot(lab).dynamic_topics
        value = snapshot(lab, NOW + 10)
        assert [(s.topic, s.strength) for s in value.dynamic_topics] == [
            ("Claude", pytest.approx(2 ** (-(6 * HOUR + 10) / (6 * HOUR))))
        ]
    with closing(Store(path)) as store:
        lab = Lab(store)
        lab.topics = TopicIndex(lab.index)
        lab.topics.prepare(NOW + 10)
        assert lab.topics.refresh(NOW + 10) == 0
        assert snapshot(lab, NOW + 10) == value
        assert len(snapshot(lab, NOW + 40).dynamic_topics) == 2
        assert not snapshot(lab).dynamic_topics


def test_scope_revocation_and_no_member_fields(lab):
    burst(lab)
    before = snapshot(lab)
    assert before.group_summary == ""
    payload = before.model_dump_json()
    for private in ("person", "私有昵称", "发布消息", "BOT", "archive", "message_id"):
        assert private not in payload
    assert GroupSnapshotV2.model_validate_json(payload) == before
    with pytest.raises(PermissionError):
        lab.topics.snapshot(NOW, scope=replace(SCOPE, bot_id="another"))
    with pytest.raises(PermissionError):
        lab.topics.snapshot(NOW, scope=replace(SCOPE, group_id="elsewhere"))
    scoped = lab.topics.snapshot(NOW, scope=SCOPE)
    assert (
        select_snapshot(
            scoped,
            authorized=SCOPE,
            requested_group="G",
            revision=before.revision,
            now=before.as_of,
        )
        == before
    )
    assert (
        select_snapshot(
            scoped,
            authorized=SCOPE,
            requested_group="G",
            revision=before.revision,
            now=before.expires_at,
        )
        is None
    )
    lab.store.revoke("BOT", "G", f"Gemini{NOW}0", "person0")
    assert lab.con.execute("SELECT count(*) FROM archive_topic_hits").fetchone()[0] == 2
    after = snapshot(lab)
    assert (
        select_snapshot(
            scoped, authorized=SCOPE, requested_group="G", revision=after.revision, now=before.as_of
        )
        is None
    )
    lab.cfg = replace(lab.cfg, blocked_users=frozenset({"person1"}))
    assert not snapshot(lab).dynamic_topics
    lab.cfg = replace(lab.cfg, collection=Collection(disabled_groups=frozenset({"G"})))
    with pytest.raises(PermissionError):
        lab.topics.snapshot(NOW, scope=SCOPE)


def test_schema_guards(lab):
    burst(lab)
    payload = snapshot(lab).model_dump()
    for strength in (0, 1.01, float("nan"), "0.5"):
        with pytest.raises(ValidationError):
            GroupSnapshotV2.model_validate(
                payload | {"dynamic_topics": [{"topic": "a", "strength": strength}]}
            )
    with pytest.raises(ValidationError):
        GroupSnapshotV2.model_validate(payload | {"dynamic_topics": payload["dynamic_topics"] * 2})
    with pytest.raises(ValidationError):
        GroupSnapshotV2.model_validate(payload | {"user_id": "hidden"})
