from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from group_agent.automation.plugins.wire_news import WireFilterContext, WireItem, WireNewsFilter
from group_agent.group_snapshot import GroupSnapshot, ScopedSnapshot, SnapshotScope, select_snapshot

FIXTURE = Path(__file__).parents[1] / "replay" / "group_snapshot.json"
SCOPE = SnapshotScope("bot", "group", "wire_news")


@pytest.fixture
def snapshot():
    return GroupSnapshot.model_validate_json(FIXTURE.read_bytes())


def select(value, **kwargs):
    params = dict(authorized=SCOPE, requested_group="group", revision=12, now=value.as_of)
    return select_snapshot(ScopedSnapshot(SCOPE, value), **(params | kwargs))


def test_snapshot_to_wire_filter(snapshot):
    value = select(snapshot)
    assert set(value.model_dump()) == {
        "schema_version",
        "revision",
        "as_of",
        "expires_at",
        "group_summary",
        "active_topics",
        "recent_topics",
        "long_term_topics",
    }
    ctx = WireFilterContext.from_snapshot(value)
    item = WireItem.from_mapping({"id": 1, "title": "编程助手支持模型工具调用"})
    hit = WireNewsFilter().score(item, ctx)
    assert (hit.score, hit.tier) == (0.60, "strong")
    assert ctx.long_term_topics == ("软件开发", "开源工具")
    assert (
        WireNewsFilter()
        .score(item, WireFilterContext.from_snapshot(value, blocked_terms=("助手",)))
        .tier
        == "blocked"
    )


def test_expiry_empty_revoked_and_missing(snapshot):
    assert select(snapshot, now=snapshot.as_of - timedelta(seconds=1)) is None
    assert select(snapshot, now=snapshot.expires_at) is None
    assert select(snapshot, revision=None) is None
    assert select(snapshot, revision=13) is None
    empty = GroupSnapshot.model_validate(
        snapshot.model_dump()
        | {
            "group_summary": "",
            "active_topics": [],
            "recent_topics": [],
            "long_term_topics": [],
        }
    )
    assert select(empty) is None
    missing = select_snapshot(
        None, authorized=SCOPE, requested_group="group", revision=None, now=snapshot.as_of
    )
    ctx = WireFilterContext.from_snapshot(missing, manual_terms=("开源",), blocked_terms=("营销",))
    assert ctx == WireFilterContext(manual_terms=("开源",), blocked_terms=("营销",))
    assert not WireNewsFilter().immediate(
        [WireItem.from_mapping({"id": 1, "title": "编程助手支持模型工具调用"})], ctx
    )


def test_refuse_foreign_scope_even_when_cache_is_empty(snapshot):
    for field in ("bot_id", "group_id", "purpose"):
        with pytest.raises(PermissionError):
            select(snapshot, authorized=replace(SCOPE, **{field: "elsewhere"}))
    with pytest.raises(PermissionError):
        select_snapshot(
            None, authorized=SCOPE, requested_group="other", revision=None, now=snapshot.as_of
        )


@pytest.mark.parametrize(
    "change",
    [
        {"manual_notes": "private"},
        {"member_profiles": []},
        {"evidence_refs": []},
        {"schema_version": 2},
        {"as_of": "2026-12-19T14:00:00"},
        {"expires_at": "2026-12-19T13:59:59+08:00"},
        {"active_topics": [" "]},
    ],
)
def test_invalid_payload(snapshot, change):
    with pytest.raises(ValidationError):
        GroupSnapshot.model_validate(snapshot.model_dump() | change)
