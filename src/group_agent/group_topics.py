"""Local topic index with optional batch annotations. Snapshot reads never call models."""

from collections import defaultdict
from datetime import datetime, timedelta
import hashlib
import json
import re
import unicodedata

from .group_snapshot import GroupSnapshotV2, ScopedSnapshot, SnapshotScope, TopicSignal
from .memory import CN_TZ
from .memory_evidence import ArchiveEvidence, install_evidence_index
from .topic_terms import ALIASES, topic_matches

HOUR = 3600
HALF_LIFE = 6 * HOUR
LIFETIME = 72 * HOUR
# Bump on vocabulary or normalization changes. The next refresh reclassifies old rows.
TERMS_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS archive_topic_scopes (
    bot_id TEXT NOT NULL, group_id TEXT NOT NULL,
    PRIMARY KEY(bot_id,group_id)
);
CREATE TABLE IF NOT EXISTS archive_topic_hits (
    arrival INTEGER PRIMARY KEY, version INTEGER NOT NULL,
    fingerprint BLOB NOT NULL, topics TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS expire_topic_hits AFTER DELETE ON archive_evidence BEGIN
    DELETE FROM archive_topic_hits WHERE arrival=OLD.arrival;
END;
"""
# Include bot messages only for excluding direct copies. Missing parent messages
# cannot establish that a reply is independent of a push.
_SOURCE = """
FROM archive_evidence e JOIN archive a USING(bot_id,group_id,message_id)
LEFT JOIN archive parent ON parent.bot_id=a.bot_id AND parent.group_id=a.group_id
    AND parent.message_id=a.reply_to
LEFT JOIN archive_evidence p ON p.bot_id=parent.bot_id AND p.group_id=parent.group_id
    AND p.message_id=parent.message_id
LEFT JOIN archive_topic_hits h ON h.arrival=e.arrival AND h.version=?
WHERE e.bot_id=? AND e.group_id=? AND a.time>=? AND a.time<=? AND e.visible_at<=?
    AND (a.user_id=a.bot_id OR (
        e.eligible=1 AND a.source='live' AND
        (a.reply_to IS NULL OR (parent.user_id!=a.bot_id AND parent.time<=a.time
            AND p.visible_at<=e.visible_at))
    ))
    AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.bot_id=a.bot_id
        AND m.group_id=a.group_id AND m.message_id=a.message_id AND m.revoked=1)
"""


def _fingerprint(text):
    normalized = re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())
    return hashlib.blake2s(normalized.encode(), digest_size=16).digest()


class TopicIndex:
    """Bound to a single ArchiveEvidence. Prepare only after explicit authorization."""

    def __init__(self, evidence: ArchiveEvidence):
        self.evidence = evidence
        self.con = evidence.con

    def prepared(self) -> bool:
        return bool(
            self.con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_topic_scopes'"
            ).fetchone()
            and self.con.execute(
                "SELECT 1 FROM archive_topic_scopes WHERE bot_id=? AND group_id=?",
                (self.evidence.bot, self.evidence.group),
            ).fetchone()
        )

    def prepare(self, at: float):
        self.evidence.policy(at)
        if self.prepared():
            return
        install_evidence_index(self.con, scope=(self.evidence.bot, self.evidence.group))
        with self.con:
            self.con.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
            self.con.execute(
                "INSERT OR IGNORE INTO archive_topic_scopes VALUES(?,?)",
                (self.evidence.bot, self.evidence.group),
            )

    def _bounds(self, at):
        cfg, cutoff = self.evidence.policy(at)
        midnight = datetime.fromtimestamp(at, CN_TZ).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        start = max(cutoff, (midnight - timedelta(days=30)).timestamp())
        args = (TERMS_VERSION, self.evidence.bot, self.evidence.group, start, at, at)
        return cfg, midnight, args

    def record(self, at, candidates, evidence) -> int:
        """Attach only approved vocabulary to existing live evidence, never raw model prose."""
        if not self.prepared():
            return 0
        requested = defaultdict(set)
        for candidate in candidates[:12]:
            if candidate.topic not in ALIASES:
                continue
            for ref in candidate.evidence_refs:
                if ref in evidence:
                    row = evidence[ref]
                    requested[row["message_id"], row["user_id"]].add(candidate.topic)
        if not requested:
            return 0
        self.refresh(at)
        cfg, _, args = self._bounds(at)
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            rows = self.con.execute(
                "SELECT e.arrival,a.message_id,a.user_id,h.topics "
                + _SOURCE
                + " AND a.time>? AND a.user_id!=a.bot_id AND h.arrival IS NOT NULL "
                "AND a.message_id IN (SELECT value FROM json_each(?))",
                (*args, at - LIFETIME, json.dumps([mid for mid, uid in requested])),
            )
            additions = [
                (row["arrival"], name, at)
                for row in rows
                if row["user_id"] not in cfg.blocked_users
                for name in requested.get((row["message_id"], row["user_id"]), ())
                if name not in json.loads(row["topics"])
            ]
            if not additions:
                return 0
            self.con.execute(
                "CREATE TABLE IF NOT EXISTS archive_topic_annotations("
                "arrival INTEGER, topic TEXT, recorded_at REAL, PRIMARY KEY(arrival,topic))"
            )
            self.con.execute(
                "CREATE TRIGGER IF NOT EXISTS expire_annotations AFTER DELETE ON archive_evidence "
                "BEGIN DELETE FROM archive_topic_annotations WHERE arrival=OLD.arrival; END"
            )
            inserted = self.con.executemany(
                "INSERT OR IGNORE INTO archive_topic_annotations VALUES(?,?,?)", additions
            ).rowcount
            if self._bounds(at)[0] != cfg:
                raise PermissionError("topic policy changed")
            return inserted

    def _annotations(self, at):
        result = defaultdict(set)
        if self.con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_topic_annotations'"
        ).fetchone():
            for row in self.con.execute(
                "SELECT t.arrival,t.topic FROM archive_topic_annotations t "
                "JOIN archive_evidence e USING(arrival) WHERE e.bot_id=? AND e.group_id=? "
                "AND t.recorded_at>? AND t.recorded_at<=?",
                (self.evidence.bot, self.evidence.group, at - LIFETIME, at),
            ):
                if row["topic"] in ALIASES:
                    result[row["arrival"]].add(row["topic"])
        return result

    def refresh(self, at: float) -> int:
        """Classify each newly eligible arrival once. An empty hit is also a result."""
        cfg, _, args = self._bounds(at)
        while self.evidence.process(at, limit=1000).scanned == 1000:
            pass
        count = 0
        after = 0
        while True:
            with self.con:
                self.con.execute("BEGIN IMMEDIATE")
                rows = self.con.execute(
                    "SELECT e.arrival,a.text,a.user_id "
                    + _SOURCE
                    + " AND h.arrival IS NULL AND e.arrival>? ORDER BY e.arrival LIMIT 500",
                    (*args, after),
                ).fetchall()
                if not rows:
                    return count
                after = rows[-1]["arrival"]
                visible = [r for r in rows if r["user_id"] not in cfg.blocked_users]
                self.con.executemany(
                    "INSERT OR REPLACE INTO archive_topic_hits VALUES(?,?,?,?)",
                    [
                        (
                            r["arrival"],
                            TERMS_VERSION,
                            _fingerprint(r["text"]),
                            json.dumps(
                                topic_matches(r["text"]) if r["user_id"] != cfg.bot_id else ()
                            ),
                        )
                        for r in visible
                    ],
                )
                if self._bounds(at)[0] != cfg:
                    raise PermissionError("topic policy changed")
                count += len(visible)
            if len(rows) < 500:
                return count

    def snapshot(
        self,
        at: float,
        *,
        scope: SnapshotScope,
        shared_summary: str = "",
        summary_expiry: float | None = None,
    ) -> ScopedSnapshot:
        """Host supplies a separately approved summary, default private. Recheck sources on read."""
        if (scope.bot_id, scope.group_id) != (self.evidence.bot, self.evidence.group):
            raise PermissionError("topic scope mismatch")
        cfg, midnight, args = self._bounds(at)
        annotations = self._annotations(at)
        rows = (
            self.con.execute(
                "SELECT e.arrival,a.time,a.user_id,h.fingerprint,h.topics "
                + _SOURCE
                + " AND h.arrival IS NOT NULL AND (h.topics!='[]' OR a.user_id=a.bot_id "
                "OR e.arrival IN (SELECT value FROM json_each(?)))"
                " ORDER BY a.time,e.arrival",
                (*args, json.dumps(list(annotations))),
            ).fetchall()
            if self.prepared()
            else []
        )
        seen = set()
        days = defaultdict(set)
        speakers = defaultdict(set)
        latest = defaultdict(dict)
        expires = min(at + 300, (midnight + timedelta(days=1)).timestamp())
        if summary_expiry is not None:
            expires = min(expires, summary_expiry)
        retention = cfg.archive_for_group(scope.group_id).retention_days * 86400
        for row in rows:
            user, t, fp = row["user_id"], row["time"], row["fingerprint"]
            if t + retention <= at or user in cfg.blocked_users:
                continue
            if fp in seen:
                continue
            seen.add(fp)
            if user == scope.bot_id:
                continue
            expires = min(expires, t + retention)
            literal = set(json.loads(row["topics"]))
            for name in literal | annotations.get(row["arrival"], set()):
                if name in literal and t < midnight.timestamp():
                    speakers[name].add(user)
                    days[name].add(datetime.fromtimestamp(t, CN_TZ).date())
                if at - t < LIFETIME:
                    latest[name][user] = t
                    expires = min(expires, t + LIFETIME)
        long_term = tuple(
            sorted(
                (
                    name
                    for name, users in speakers.items()
                    if len(users) >= 3 and len(days[name]) >= 3
                ),
                key=lambda name: (-len(days[name]), -len(speakers[name]), name),
            )
        )
        signals = []
        for name, by_user in latest.items():
            if len(by_user) < 2:
                continue
            top = sorted(by_user.values(), reverse=True)[:3]
            strength = sum(2 ** ((t - at) / HALF_LIFE) for t in top) / 3
            signals.append(TopicSignal(topic=name, strength=round(strength, 8)))
        signals.sort(key=lambda s: (-s.strength, s.topic))
        if self._bounds(at)[0] != cfg:
            raise PermissionError("topic policy changed")
        # A content revision also changes as a topic cools, even with no new messages.
        payload = (shared_summary, long_term, [(s.topic, s.strength) for s in signals])
        revision = (
            int.from_bytes(hashlib.blake2s(json.dumps(payload).encode(), digest_size=6).digest())
            or 1
        )
        return ScopedSnapshot(
            scope,
            GroupSnapshotV2(
                schema_version=2,
                revision=revision,
                as_of=datetime.fromtimestamp(at, CN_TZ),
                expires_at=datetime.fromtimestamp(expires, CN_TZ),
                group_summary=shared_summary,
                dynamic_topics=tuple(signals),
                long_term_topics=long_term,
            ),
        )
