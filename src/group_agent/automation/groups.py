"""Host-only adapter between task execution and the local evidence index."""

import asyncio
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sqlite3

from ..config import Settings
from ..group_review import GroupReview
from ..group_snapshot import GroupSnapshotV2, ScopedSnapshot, SnapshotScope
from ..group_topics import TopicIndex
from ..memory import MemoryStore
from ..memory_evidence import ArchiveEvidence


class ArchiveGroupSource:
    """Use one short-lived connection per read, never the intake thread's connection."""

    def __init__(self, path: Path, memory: MemoryStore, settings: Callable[[], Settings]):
        self.path = path
        self.memory = memory
        self.settings = settings
        self.bot_id = settings().bot_id
        self.summary_scopes = frozenset()

    def allow_summaries(self, grants):
        """Local opt-in per bot, group and task. No topic or member fields."""
        self.summary_scopes = frozenset(
            SnapshotScope(row["bot"], row["group"], row["purpose"]) for row in grants
        )

    def _summary_only(self, scope, index, at):
        cutoff = datetime.fromtimestamp(at, UTC)
        expires = cutoff + timedelta(minutes=5)
        with self.memory._lock:
            if self.memory.has_brief_history(scope.bot_id, scope.group_id):
                review = GroupReview(self.memory, index)
                summary, expiry = review.shared_summary(at)
                if not summary:
                    return None
                expires = min(expires, datetime.fromtimestamp(expiry, UTC))
                row = self.memory.con.execute(
                    "SELECT id FROM group_briefs WHERE bot_id=? AND group_id=? AND status='active'",
                    (scope.bot_id, scope.group_id),
                ).fetchone()
                if row is None:
                    return None
                revision = row[0]
            else:
                profile = self.memory.get_group_profile(scope.group_id)
                if not profile or not profile["summary"].strip():
                    return None
                revision, summary = profile["revision"], profile["summary"]
        return ScopedSnapshot(
            scope,
            GroupSnapshotV2(
                schema_version=2,
                revision=revision,
                as_of=cutoff,
                expires_at=expires,
                group_summary=summary[:300],
                dynamic_topics=(),
                long_term_topics=(),
            ),
        )

    def _authorized(self, con, scope):
        cfg = self.settings()
        if (
            cfg.bot_id != self.bot_id
            or scope.bot_id != self.bot_id
            or scope.group_id in cfg.blocked_groups
            or scope.group_id in cfg.collection.disabled_groups
            or not cfg.archive_for_group(scope.group_id).enabled
            or not cfg.memory_for_group(scope.group_id).enabled
            or not con.execute(
                "SELECT 1 FROM received_groups WHERE bot_id=? AND group_id=? "
                "AND enabled=1 AND membership='present'",
                (self.bot_id, scope.group_id),
            ).fetchone()
        ):
            raise PermissionError("group context not authorized")
        return cfg

    async def check_policy(self, scope):
        """Validate membership and policy without loading the group's data."""

        def check():
            with closing(
                sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
            ) as con:
                self._authorized(con, scope)

        try:
            await asyncio.to_thread(check)
        except sqlite3.Error:
            raise PermissionError("group state unavailable") from None

    def _read(self, scope, at):
        with closing(
            sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True, timeout=0.25)
        ) as con:
            con.row_factory = sqlite3.Row
            cfg = self._authorized(con, scope)
            if scope in self.summary_scopes:
                index = ArchiveEvidence(con, self.settings, scope.group_id)
                result = self._summary_only(scope, index, at)
                if cfg != self._authorized(con, scope):
                    raise PermissionError("group policy changed during read")
                return result
            if (
                not con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_evidence_scopes'"
                ).fetchone()
                or not con.execute(
                    "SELECT 1 FROM archive_evidence_scopes WHERE bot_id=? AND group_id=?",
                    (self.bot_id, scope.group_id),
                ).fetchone()
            ):
                return None
            index = ArchiveEvidence(con, self.settings, scope.group_id)
            topics = TopicIndex(index)
            # Never enable collection, prepare a new scope or initialize a database here.
            if topics.prepared():
                topics.refresh(at)
            review = GroupReview(self.memory, index)
            summary, expiry = review.shared_summary(at)
            result = topics.snapshot(at, scope=scope, shared_summary=summary, summary_expiry=expiry)
            if summary and review.shared_summary(at) != (summary, expiry):
                raise PermissionError("summary changed during read")
            if cfg != self._authorized(con, scope):
                raise PermissionError("group policy changed during read")
            return result

    async def read(self, scope: SnapshotScope, at: float) -> ScopedSnapshot | None:
        try:
            return await asyncio.to_thread(self._read, scope, at)
        except sqlite3.Error:
            # Missing/unavailable data must never fall back to another group's context.
            return None
