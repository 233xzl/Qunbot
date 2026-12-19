from pathlib import Path

import pytest

from group_agent.automation.plugins import WireFilterContext, WireNewsFilter, WireReplay


def test_replay_deduplicates_and_advances_since_id():
    replay = WireReplay.from_json(Path(__file__).parents[1] / "fixtures" / "wire_replay.json")

    first, cursor = replay.fetch(limit=2)
    assert [item.id for item in first] == [101, 102]
    assert cursor == 102

    second, cursor = replay.fetch(since_id=cursor)
    assert [item.id for item in second] == [103]
    assert cursor == 103

    empty, cursor = replay.fetch(since_id=cursor)
    assert empty == []
    assert cursor == 103


def test_replay_rejects_invalid_limit():
    replay = WireReplay([])
    with pytest.raises(ValueError):
        replay.fetch(limit=0)
    with pytest.raises(ValueError):
        replay.fetch(limit=101)


def test_filter_keeps_strong_and_digest_items_separate():
    replay = WireReplay.from_json(Path(__file__).parents[1] / "fixtures" / "wire_replay.json")
    items, _ = replay.fetch()
    context = WireFilterContext(
        active_topics=("OpenAI",),
        recent_topics=("利率",),
        long_term_topics=("代理",),
        manual_terms=("游戏",),
        blocked_terms=("某游戏",),
    )
    scored = WireNewsFilter().rank(items, context)

    assert [(result.item.id, result.tier) for result in scored] == [
        (101, "strong"),
        (102, "medium"),
        (103, "blocked"),
    ]
    assert [result.item.id for result in WireNewsFilter().immediate(items, context)] == [101]
    assert [result.item.id for result in WireNewsFilter().digest(items, context)] == [101, 102]


def test_filter_uses_importance_as_a_small_tiebreaking_signal():
    replay = WireReplay.from_json(Path(__file__).parents[1] / "fixtures" / "wire_replay.json")
    items, _ = replay.fetch()
    context = WireFilterContext(manual_terms=("央行",))
    result = WireNewsFilter().score(items[1], context)
    assert result.score == pytest.approx(0.1875)
    assert result.tier == "weak"
    assert "manual:央行" in result.reasons
