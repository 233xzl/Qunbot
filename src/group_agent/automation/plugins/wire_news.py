"""Offline wire-news replay and deterministic first-pass relevance scoring."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any, Iterable, Mapping

from ...group_snapshot import GroupSnapshotV2, Snapshot, TopicSignal
from ...topic_terms import ALIASES, topic_matches


@dataclass(frozen=True)
class WireItem:
    id: int
    track: str
    source: str
    lang: str
    category: str
    title: str
    summary: str
    url: str
    importance: float
    published_at: str | None = None
    published_iso: str | None = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "WireItem":
        try:
            item_id = int(value["id"])
            title = str(value["title"]).strip()
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("wire item needs integer id and nonempty title") from exc
        if not title:
            raise ValueError("wire item needs integer id and nonempty title")
        return cls(
            id=item_id,
            track=str(value.get("track", "")).strip(),
            source=str(value.get("source", "")).strip(),
            lang=str(value.get("lang", "")).strip(),
            category=str(value.get("category", "")).strip(),
            title=title,
            summary=str(value.get("summary", "")).strip(),
            url=str(value.get("url", "")).strip(),
            importance=float(value.get("importance", 0) or 0),
            published_at=value.get("published_at"),
            published_iso=value.get("published_iso"),
        )


class WireReplay: 
    """A deterministic replacement for the remote wire endpoint in offline tests."""

    def __init__(self, items: Iterable[WireItem]):
        unique: dict[int, WireItem] = {}
        for item in items:
            unique.setdefault(item.id, item)
        self._items = tuple(sorted(unique.values(), key=lambda item: item.id))

    @classmethod
    def from_json(cls, path: Path | str) -> "WireReplay":
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(payload, list):
            raw_items = payload
        elif isinstance(payload, dict):
            raw_items = payload.get("items", payload.get("data", []))
        else:
            raise ValueError("wire fixture must be a list or an object with items/data")
        if not isinstance(raw_items, list):
            raise ValueError("wire fixture items/data must be a list")
        return cls(WireItem.from_mapping(item) for item in raw_items)

    def fetch(self, *, since_id: int | None = None, limit: int = 100) -> tuple[list[WireItem], int | None]:
        if limit <= 0 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        items = [item for item in self._items if since_id is None or item.id > since_id]
        batch = items[:limit]
        next_since_id = batch[-1].id if batch else since_id
        return batch, next_since_id


@dataclass(frozen=True)
class WireFilterContext:
    active_topics: tuple[str, ...] = ()
    recent_topics: tuple[str, ...] = ()
    long_term_topics: tuple[str, ...] = ()
    manual_terms: tuple[str, ...] = ()
    blocked_terms: tuple[str, ...] = ()
    dynamic_topics: tuple[TopicSignal, ...] | None = None

    @classmethod
    def from_snapshot(
        cls,
        snapshot: Snapshot | None,
        *,
        manual_terms: tuple[str, ...] = (),
        blocked_terms: tuple[str, ...] = (),
    ) -> WireFilterContext:
        if isinstance(snapshot, GroupSnapshotV2):
            return cls(
                dynamic_topics=snapshot.dynamic_topics,
                long_term_topics=snapshot.long_term_topics,
                manual_terms=manual_terms,
                blocked_terms=blocked_terms,
            )
        return cls(
            active_topics=snapshot.active_topics if snapshot else (),
            recent_topics=snapshot.recent_topics if snapshot else (),
            long_term_topics=snapshot.long_term_topics if snapshot else (),
            manual_terms=manual_terms,
            blocked_terms=blocked_terms,
        )


@dataclass(frozen=True)
class ScoredWireItem:
    item: WireItem
    score: float
    tier: str
    reasons: tuple[str, ...]


_WEIGHTS = (
    ("active", 0.35),
    ("recent", 0.25),
    ("long_term", 0.20),
    ("manual", 0.10),
)


def _normalise(value: str) -> str:
    return re.sub(r"[\W_]+", "", value.casefold())


def _matched(terms: tuple[str, ...], text: str) -> tuple[str, ...]:
    normalised_text = _normalise(text)
    return tuple(term for term in terms if _normalise(term) and _normalise(term) in normalised_text)


class WireNewsFilter:
    """Rule-only scorer used before model-assisted selection is introduced."""

    def score(self, item: WireItem, context: WireFilterContext) -> ScoredWireItem:
        text = f"{item.title} {item.summary}"
        blocked = _matched(context.blocked_terms, text)
        if blocked:
            return ScoredWireItem(item, 0.0, "blocked", tuple(f"blocked:{term}" for term in blocked))

        score = 0.0
        reasons: list[str] = []
        weights = _WEIGHTS
        if context.dynamic_topics is not None:
            labels = set(topic_matches(text))

            def matches(topic):
                return topic in labels or (topic not in ALIASES and bool(_matched((topic,), text)))

            # A single strongest group signal, even when many names or aliases hit.
            hits = [
                (0.60 * signal.strength, "dynamic", signal.topic)
                for signal in context.dynamic_topics if matches(signal.topic)
            ]
            hits.extend((0.40, "long_term", t) for t in context.long_term_topics if matches(t))
            if hits:
                score, kind, topic = max(hits)
                reasons.append(f"{kind}:{topic}")
            weights = (("manual", 0.10),)
        for name, weight in weights:
            matched = _matched(getattr(context, f"{name}_topics" if name != "manual" else "manual_terms"), text)
            if matched:
                score += weight
                reasons.append(f"{name}:{','.join(matched)}")

        importance = max(0.0, min(4.0, item.importance)) / 4.0
        score += 0.10 * importance
        if item.importance > 0:
            reasons.append(f"importance:{item.importance:g}")

        if score >= 0.55:
            tier = "strong"
        elif score >= 0.25:
            tier = "medium"
        else:
            tier = "weak"
        return ScoredWireItem(item, round(score, 6), tier, tuple(reasons))

    def rank(self, items: Iterable[WireItem], context: WireFilterContext) -> list[ScoredWireItem]:
        scored = [self.score(item, context) for item in items]
        return sorted(scored, key=lambda result: (-result.score, -result.item.importance, -result.item.id))

    def immediate(self, items: Iterable[WireItem], context: WireFilterContext) -> list[ScoredWireItem]:
        return [result for result in self.rank(items, context) if result.tier == "strong"]

    def digest(self, items: Iterable[WireItem], context: WireFilterContext) -> list[ScoredWireItem]:
        return [result for result in self.rank(items, context) if result.tier in {"strong", "medium"}]
