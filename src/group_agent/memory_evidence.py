"""Opt-in archive evidence for replay and administrator-requested group drafts."""

from collections import Counter, defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import re
import sqlite3

from .config import Settings
from .memory import CN_TZ

# Keep the arrival and its processing marker beside the source. No copy of chat
# text, no dependence on short-lived messages.seq or a reusable archive.rowid.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS archive_evidence_scopes (
    bot_id TEXT NOT NULL, group_id TEXT NOT NULL,
    generation TEXT NOT NULL DEFAULT (lower(hex(randomblob(16)))),
    PRIMARY KEY(bot_id,group_id)
);
CREATE TABLE IF NOT EXISTS archive_evidence (
    arrival INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL, group_id TEXT NOT NULL, message_id TEXT NOT NULL,
    visible_at REAL, batch INTEGER, eligible INTEGER CHECK(eligible IN (0,1)),
    UNIQUE(bot_id,group_id,message_id)
);
CREATE INDEX IF NOT EXISTS pending_evidence
    ON archive_evidence(bot_id,group_id,arrival) WHERE batch IS NULL;
CREATE TRIGGER IF NOT EXISTS evidence_added AFTER INSERT ON archive
WHEN EXISTS (SELECT 1 FROM archive_evidence_scopes WHERE
    (bot_id=NEW.bot_id AND group_id=NEW.group_id) OR (bot_id='' AND group_id='')) BEGIN
    INSERT INTO archive_evidence(bot_id,group_id,message_id,visible_at)
    VALUES(NEW.bot_id,NEW.group_id,NEW.message_id,unixepoch('subsec'));
END;
CREATE TRIGGER IF NOT EXISTS evidence_removed AFTER DELETE ON archive BEGIN
    DELETE FROM archive_evidence WHERE bot_id=OLD.bot_id AND group_id=OLD.group_id
        AND message_id=OLD.message_id;
END;
CREATE TRIGGER IF NOT EXISTS evidence_revised AFTER UPDATE ON archive BEGIN
    DELETE FROM archive_evidence WHERE bot_id=OLD.bot_id AND group_id=OLD.group_id
        AND message_id=OLD.message_id;
    INSERT INTO archive_evidence(bot_id,group_id,message_id,visible_at)
    SELECT NEW.bot_id,NEW.group_id,NEW.message_id,unixepoch('subsec')
    WHERE EXISTS (SELECT 1 FROM archive_evidence_scopes WHERE
        (bot_id=NEW.bot_id AND group_id=NEW.group_id) OR (bot_id='' AND group_id=''));
END;
"""
_JOIN = """
FROM archive_evidence e JOIN archive a USING(bot_id,group_id,message_id)
WHERE e.bot_id=? AND e.group_id=? AND a.time<=?
    AND (e.visible_at IS NULL OR e.visible_at<=?)
"""
_REVOKED = """EXISTS (SELECT 1 FROM messages m WHERE m.bot_id=a.bot_id
        AND m.group_id=a.group_id AND m.message_id=a.message_id AND m.revoked=1)"""
_PLACEHOLDER = re.compile(
    r"\[(?:图片|表情|卡片(?:：[^]]*)?|转发|视频/语音/文件)\]|@(?:全体成员|\{[^}]*\})"
)


def install_evidence_index(
    con: sqlite3.Connection, *, scope: tuple[str, str] | None = None
) -> None:
    """Initialize one group. Unscoped mode is reserved for synthetic replay stores."""
    if scope is not None and not all(scope):
        raise ValueError("missing account or group")
    if con.in_transaction:
        raise RuntimeError("install outside a transaction")
    if con.execute("SELECT unixepoch('subsec')").fetchone()[0] is None:
        raise RuntimeError("SQLite 3.42 or newer required for arrival timestamps")
    with con:
        con.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
        con.execute(
            "INSERT OR IGNORE INTO archive_evidence_scopes(bot_id,group_id) VALUES(?,?)",
            scope or ("", ""),
        )
        con.execute(
            "INSERT INTO archive_evidence(bot_id,group_id,message_id) "
            "SELECT a.bot_id,a.group_id,a.message_id FROM archive a WHERE "
            + ("a.bot_id=? AND a.group_id=? AND " if scope else "")
            + "NOT EXISTS "
            "(SELECT 1 FROM archive_evidence e WHERE e.bot_id=a.bot_id "
            "AND e.group_id=a.group_id AND e.message_id=a.message_id) ORDER BY a.rowid",
            scope or (),
        )


@dataclass(frozen=True)
class EvidenceRef:
    bot_id: str
    group_id: str
    message_id: str
    arrival: int


@dataclass(frozen=True)
class Evidence:
    ref: EvidenceRef
    user_id: str
    event_at: int
    visible_at: float | None
    source: str
    text: str
    sender_name: str


@dataclass(frozen=True)
class Batch:
    scanned: int
    accepted: int
    batch: int | None


def _eligible(row: sqlite3.Row, settings: Settings, since: float) -> bool:
    return (
        row["time"] >= since
        and row["user_id"] != settings.bot_id
        and row["user_id"] not in settings.blocked_users
        and row["source"] != "self_sync"
        and any(c.isalnum() for c in _PLACEHOLDER.sub("", row["text"]))
    )


class ArchiveEvidence:
    """Bound to one account and group. Recheck policy and source on every read."""

    def __init__(self, con: sqlite3.Connection, settings: Callable[[], Settings], group_id: str):
        self.con = con
        self.settings = settings
        self.bot = settings().bot_id
        self.group = group_id

    def policy(self, at: float) -> tuple[Settings, float]:
        cfg = self.settings()
        spec = cfg.archive_for_group(self.group)
        if (
            self.bot != cfg.bot_id
            or self.group in cfg.blocked_groups
            or self.group in cfg.collection.disabled_groups
            or not spec.enabled
            or not cfg.memory_for_group(self.group).enabled
        ):
            raise PermissionError("archive evidence unavailable")
        return cfg, at - spec.retention_days * 86400

    def process(self, at: float, *, limit: int = 200) -> Batch:
        """Claim only visible rows. Per-arrival markers allow holes for future events."""
        if not 1 <= limit <= 1000:
            raise ValueError("invalid batch limit")
        if self.con.in_transaction:
            raise RuntimeError("process outside a transaction")
        cfg, since = self.policy(at)
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            rows = self.con.execute(
                f"SELECT e.arrival,a.*, {_REVOKED} AS revoked "
                + _JOIN
                + " AND e.batch IS NULL ORDER BY e.arrival LIMIT ?",
                (self.bot, self.group, at, at, limit),
            ).fetchall()
            if not rows:
                return Batch(0, 0, None)
            batch = rows[-1]["arrival"]
            updates = [
                (batch, int(not r["revoked"] and _eligible(r, cfg, since)), r["arrival"])
                for r in rows
            ]
            self.con.executemany(
                "UPDATE archive_evidence SET batch=?,eligible=? WHERE arrival=?", updates
            )
            if self.policy(at) != (cfg, since):
                raise PermissionError("policy changed during evidence processing")
        return Batch(len(rows), sum(item[1] for item in updates), batch)

    def read(
        self,
        at: float,
        *,
        since: float,
        initialize: bool = False,
        ref: EvidenceRef | None = None,
        arrivals: tuple[int, ...] | None = None,
    ) -> list[Evidence]:
        """By default only contemporaneous live chat is available for topic windows."""
        cfg, cutoff = self.policy(at)
        query = (
            "SELECT e.arrival,e.visible_at,a.* "
            + _JOIN
            + f" AND e.eligible=1 AND a.time>=? AND NOT {_REVOKED}"
        )
        args = [self.bot, self.group, at, at, max(since, cutoff)]
        if not initialize:
            query += " AND e.visible_at IS NOT NULL AND a.source='live'"
        if arrivals is not None:
            if not arrivals or len(arrivals) > 120:
                raise ValueError("invalid evidence count")
            query += " AND e.arrival IN (" + ",".join("?" * len(arrivals)) + ")"
            args.extend(arrivals)
        if ref is not None:
            if (ref.bot_id, ref.group_id) != (self.bot, self.group):
                raise PermissionError("foreign evidence reference")
            query += " AND e.arrival=? AND e.message_id=?"
            args.extend((ref.arrival, ref.message_id))
        rows = self.con.execute(query + " ORDER BY a.time,e.arrival", args)
        return [
            Evidence(
                EvidenceRef(self.bot, self.group, r["message_id"], r["arrival"]),
                r["user_id"],
                r["time"],
                r["visible_at"],
                r["source"],
                r["text"],
                r["sender_name"] or "",
            )
            for r in rows
            if _eligible(r, cfg, cutoff)
        ]


@dataclass(frozen=True)
class Sample:
    total: int
    days: int
    speakers: int
    items: tuple[Evidence, ...]

    @property
    def ready(self) -> bool:
        return self.total >= 300 and self.days >= 3 and self.speakers >= 5


def initial_sample(index: ArchiveEvidence, at: float, *, limit: int = 120) -> Sample:
    """Deduplicate per speaker and balance dates, six-hour periods and speakers."""
    if limit <= 0:
        raise ValueError("invalid sample limit")
    rows = index.read(at, since=at - 30 * 86400, initialize=True)
    return _stratify(rows, limit)


def live_background_sample(index: ArchiveEvidence, at: float) -> Sample:
    """Sample live archive text without enabling any index or opt-in sharing."""
    cfg, cutoff = index.policy(at)
    since = max(cutoff, at - 30 * 86400)
    rows = index.con.execute(
        "SELECT a.* FROM archive a WHERE a.bot_id=? AND a.group_id=? "
        "AND a.source='live' AND a.time BETWEEN ? AND ? AND NOT "
        + _REVOKED
        + " ORDER BY a.time,a.message_id",
        (index.bot, index.group, since, at),
    )
    usable = [
        Evidence(
            EvidenceRef(index.bot, index.group, row["message_id"], 0),
            row["user_id"],
            row["time"],
            None,
            "live",
            row["text"],
            "",
        )
        for row in rows
        if _eligible(row, cfg, since)
    ]
    return _stratify(usable, 120)


def _stratify(rows: list[Evidence], limit: int) -> Sample:
    buckets = defaultdict(deque)
    seen = set()
    for row in rows:
        key = row.user_id, "".join(row.text.casefold().split())
        if key in seen:
            continue
        seen.add(key)
        local = datetime.fromtimestamp(row.event_at, CN_TZ)
        buckets[local.date(), local.hour // 6, row.user_id].append(row)

    coverage = len({day for day, _, _ in buckets})
    days = Counter()
    users = Counter()
    periods = Counter()
    chosen = []
    # Hard caps of 40% per day and 25% per speaker, even on sparse archives.
    day_cap, user_cap = max(1, limit * 2 // 5), max(1, limit // 4)

    def priority(key):
        day, period, user = key
        return days[day], users[user], periods[day, period], -day.toordinal(), period, user

    while buckets and len(chosen) < limit:
        key = min(buckets, key=priority)
        day, period, user = key
        chosen.append(buckets[key].pop())
        days[day] += 1
        users[user] += 1
        periods[day, period] += 1
        if not buckets[key]:
            del buckets[key]
        if days[day] == day_cap or users[user] == user_cap:
            for d, p, u in list(buckets):
                if days[d] >= day_cap or users[u] >= user_cap:
                    del buckets[d, p, u]
    return Sample(len(seen), coverage, len({uid for uid, _ in seen}), tuple(chosen))
