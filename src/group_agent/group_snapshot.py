"""Group-only snapshot contract. The host keeps scope metadata out of plugin input."""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

Topic = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Topics = Annotated[tuple[Topic, ...], Field(max_length=32)]


class _Snapshot(BaseModel):
    """Only approved, shareable group fields belong here."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    revision: int = Field(strict=True, ge=1)
    as_of: AwareDatetime
    expires_at: AwareDatetime
    group_summary: str = Field(max_length=300)

    @model_validator(mode="after")
    def check_expiry(self):
        if self.expires_at <= self.as_of:
            raise ValueError("snapshot expiry must follow its evidence cutoff")
        return self


class GroupSnapshot(_Snapshot):
    """Original fixture contract for comparison with the old scorer."""

    schema_version: Literal[1]
    active_topics: Topics
    recent_topics: Topics
    long_term_topics: Topics


class TopicSignal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    topic: Topic
    strength: float = Field(strict=True, gt=0, le=1, allow_inf_nan=False)


class GroupSnapshotV2(_Snapshot):
    schema_version: Literal[2]
    dynamic_topics: tuple[TopicSignal, ...] = Field(max_length=32)
    long_term_topics: Topics

    @model_validator(mode="after")
    def unique_topics(self):
        for names in (self.long_term_topics, tuple(s.topic for s in self.dynamic_topics)):
            if len({name.casefold() for name in names}) != len(names):
                raise ValueError("duplicate topic")
        return self


type Snapshot = GroupSnapshot | GroupSnapshotV2


@dataclass(frozen=True)
class SnapshotScope:
    bot_id: str
    group_id: str
    purpose: str


@dataclass(frozen=True)
class ScopedSnapshot:
    scope: SnapshotScope
    value: Snapshot


def select_snapshot(
    cached: ScopedSnapshot | None,
    *,
    authorized: SnapshotScope,
    requested_group: str,
    revision: int | None,
    now: datetime,
) -> Snapshot | None:
    """Host-only check. A missing current revision means sharing is unavailable."""
    if requested_group != authorized.group_id or (cached and cached.scope != authorized):
        raise PermissionError("snapshot scope mismatch")
    if cached is None or cached.value.revision != revision:
        return None
    value = cached.value
    if not value.as_of <= now < value.expires_at:
        return None
    dynamic = (
        value.dynamic_topics
        if isinstance(value, GroupSnapshotV2)
        else value.active_topics or value.recent_topics
    )
    if not (value.group_summary.strip() or dynamic or value.long_term_topics):
        return None
    return value
