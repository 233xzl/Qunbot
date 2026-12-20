"""Versioned, administrator-approved group summaries. No model or gateway access."""

from collections import Counter
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from .config import ConfigError
from .memory import CN_TZ, MemoryStore, _clean_text
from .memory_evidence import (
    ArchiveEvidence,
    Evidence,
    Sample,
    initial_sample,
    install_evidence_index,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS group_briefs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL, group_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','active','past','invalid','rejected','removed')),
    base INTEGER NOT NULL, legacy_revision INTEGER NOT NULL,
    summary TEXT NOT NULL, generation TEXT NOT NULL, arrivals TEXT NOT NULL,
    created_at REAL NOT NULL, reviewed_at REAL, origin INTEGER,
    actor TEXT NOT NULL DEFAULT 'admin'
);
CREATE UNIQUE INDEX IF NOT EXISTS one_current_brief
    ON group_briefs(bot_id,group_id,status) WHERE status IN ('pending','active');
CREATE INDEX IF NOT EXISTS brief_history ON group_briefs(bot_id,group_id,id);
"""


def installed(con: sqlite3.Connection) -> bool:
    return (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='group_briefs'"
        ).fetchone()
        is not None
    )


def prepare_memory(memory: MemoryStore, backups: Path) -> None:
    """Only an explicit draft request upgrades an existing memory database."""
    with memory._lock, memory.con as con:
        if installed(con):
            return
        if con.in_transaction:
            raise RuntimeError("prepare outside transaction")
        if con.execute("PRAGMA database_list").fetchone()[2]:
            folder = backups / ("before-group-briefs-" + uuid4().hex)
            folder.mkdir(parents=True)
            with closing(sqlite3.connect(folder / "memory.sqlite3")) as backup:
                con.backup(backup)
        con.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)


# Conservative local vocabulary. Only approved topic names can appear in a draft.
_TOPICS = {
    "软件开发": r"编程|代码|编译|调试|python|rust|javascript|git\b",
    "开源项目": r"开源|github|gitlab",
    "人工智能": r"大模型|模型推理|机器学习|gemini|chatgpt|claude",
    "硬件装机": r"显卡|主板|处理器|装机|内存条",
    "游戏": r"游戏|攻略|联机|通关",
    "影视": r"电影|电视剧|导演|票房",
    "美食": r"火锅|餐厅|菜谱|美食",
    "出行": r"旅游|行程|景点|机票",
}


def local_draft(rows: tuple[Evidence, ...]) -> str:
    """Use only cross-day group-level signals. No names, quotes or arbitrary labels."""
    counts = Counter()
    coverage = {}
    periods = Counter()
    dates = set()
    participants = set()
    questions = 0
    for row in rows:
        dt = datetime.fromtimestamp(row.event_at, CN_TZ)
        periods[dt.hour // 6] += 1
        dates.add(dt.date())
        participants.add(row.user_id)
        questions += bool(re.search(r"[?？]|怎么|如何|请问", row.text))
    for topic, pattern in _TOPICS.items():
        hits = [r for r in rows if re.search(pattern, r.text, re.I)]
        speakers = len({r.user_id for r in hits})
        days = len({datetime.fromtimestamp(r.event_at, CN_TZ).date() for r in hits})
        if speakers >= 3 and days >= 3:
            counts[topic] = len(hits)
            coverage[topic] = (speakers, days)
    if not counts:
        raise ConfigError("抽样中缺少跨三天、三人共同讨论的已知话题，可在下方手填群背景。")
    topics = "、".join(t for t, _ in counts.most_common(4))
    first, mentions = counts.most_common(1)[0]
    speakers, days = coverage[first]
    hours = ("凌晨", "上午", "下午", "晚间")
    activity = "和".join(hours[i] for i, _ in periods.most_common(2))
    return (
        f"群里反复讨论的话题包括{topics}。样本中最常出现的是{first}，"
        f"有{speakers}位群友在{days}个不同日期提过，共涉及{mentions}条消息。"
        f"从{min(dates):%Y年%m月%d日}到{max(dates):%m月%d日}的抽样覆盖{len(dates)}个自然日、{len(participants)}位发言者，"
        f"共{len(rows)}条去重文字。按北京时间分段，样本中{activity}的消息较多。"
        f"其中{questions}条带有问号或常见提问用语，约占{questions / len(rows):.0%}。"
    )


class GroupReview:
    """One scoped archive and one memory store. Keep original manual fields separate."""

    def __init__(self, memory: MemoryStore, index: ArchiveEvidence):
        self.memory = memory
        self.index = index
        self.scope = (index.bot, index.group)
        self.con = memory.con

    def _generation(self):
        if not self.index.con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_evidence_scopes'"
        ).fetchone():
            return None
        row = self.index.con.execute(
            "SELECT generation FROM archive_evidence_scopes WHERE bot_id=? AND group_id=?",
            self.scope,
        ).fetchone()
        return row[0] if row else None

    def _row(self, status):
        return self.con.execute(
            "SELECT * FROM group_briefs WHERE bot_id=? AND group_id=? AND status=?",
            (*self.scope, status),
        ).fetchone()

    def _legacy(self):
        return self.memory.get_group_profile(self.index.group) or {}

    def _sources(self, row, now):
        ids = tuple(json.loads(row["arrivals"]))
        if row["created_at"] > now or not ids or self._generation() != row["generation"]:
            return []
        rows = self.index.read(now, since=0, initialize=True, arrivals=ids)
        if len(rows) != len(ids) or any(
            max(r.event_at, r.visible_at or 0) > row["created_at"] for r in rows
        ):
            return []
        return rows

    def _retire(self, row, status, now):
        self.con.execute(
            "UPDATE group_briefs SET status=?,summary='',arrivals='[]',reviewed_at=? WHERE id=?",
            (status, now, row["id"]),
        )

    def _valid(self, row, now):
        if row is None or row["created_at"] > now or (row["reviewed_at"] or 0) > now:
            return None
        try:
            sources = self._sources(row, now)
        except PermissionError:
            sources = []
        if not sources:
            self._retire(row, "invalid", now)
            return None
        return row

    def active(self, now):
        """Return (id, summary) only after rechecking every supporting row."""
        with self.memory._lock, self.con:
            if not installed(self.con):
                return None
            row = self._valid(self._row("active"), now)
            return (row["id"], row["summary"]) if row else None

    def _shared(self, ident, now):
        if not self.con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='brief_sharing'"
        ).fetchone():
            return False
        return bool(
            self.con.execute(
                "SELECT 1 FROM brief_sharing WHERE brief_id=? AND shared_at<=?", (ident, now)
            ).fetchone()
        )

    def shared_summary(self, now):
        """Read only the approved version opted into automation, never legacy notes."""
        with self.memory._lock:
            if not installed(self.con):
                return "", None
            row = self._row("active")
            if not row or row["reviewed_at"] > now or not self._shared(row["id"], now):
                return "", None
            sources = self._sources(row, now)
            if not sources:
                return "", None
            retention = self.index.settings().archive_for_group(self.index.group).retention_days
            expiry = min(r.event_at for r in sources) + retention * 86400
            return (row["summary"], expiry) if expiry > now else ("", None)

    def prepare(self, now, backups: Path) -> Sample:
        self.index.policy(now)
        if self._legacy().get("locked"):
            raise ConfigError("群画像已锁定，请先解除锁定。")
        prepare_memory(self.memory, backups)
        install_evidence_index(self.index.con, scope=self.scope)
        while self.index.process(now, limit=1000).scanned == 1000:
            pass
        return initial_sample(self.index, now)

    def propose(self, sample: Sample, now):
        if not sample.ready or not sample.items:
            raise ConfigError("归档覆盖不足，可先手填群背景。")
        if any((r.ref.bot_id, r.ref.group_id) != self.scope for r in sample.items):
            raise PermissionError("foreign sample")
        return self._stage(sample.items, local_draft(sample.items), now, None)

    def _stage(self, rows, summary, now, origin):
        self.index.policy(now)
        arrivals = json.dumps(sorted(r.ref.arrival for r in rows))
        with self.memory._lock, self.con:
            self.con.execute("BEGIN IMMEDIATE")
            legacy = self._legacy()
            if legacy.get("locked"):
                raise ConfigError("群画像已锁定。")
            active = self._row("active")
            base = active["id"] if active else 0
            pending = self._row("pending")
            generation = self._generation()
            if not generation or set(rows) != set(
                self.index.read(now, since=0, initialize=True, arrivals=tuple(json.loads(arrivals)))
            ):
                raise ConfigError("证据已变化，请重新抽样。")
            if pending:
                if (
                    pending["arrivals"] == arrivals
                    and pending["base"] == base
                    and pending["legacy_revision"] == legacy.get("revision", 0)
                    and pending["generation"] == generation
                    and pending["origin"] == origin
                ):
                    return pending["id"]
                raise ConfigError("已有待审草稿，请先处理。")
            if (
                active
                and active["arrivals"] == arrivals
                and active["generation"] == generation
                and not origin
            ):
                raise ConfigError("抽样依据没有变化。")
            return self.con.execute(
                "INSERT INTO group_briefs(bot_id,group_id,status,base,legacy_revision,summary,"
                "generation,arrivals,created_at,origin) VALUES(?,?,'pending',?,?,?,?,?,?,?)",
                (
                    *self.scope,
                    base,
                    legacy.get("revision", 0),
                    summary,
                    generation,
                    arrivals,
                    now,
                    origin,
                ),
            ).lastrowid

    def decide(self, ident: int, action: str, now: float, summary: str | None = None):
        if type(ident) is not int or ident <= 0:
            raise ConfigError("缺少有效版本号。")
        with self.memory._lock, self.con:
            self.con.execute("BEGIN IMMEDIATE")
            row = self.con.execute(
                "SELECT * FROM group_briefs WHERE bot_id=? AND group_id=? AND id=?",
                (*self.scope, ident),
            ).fetchone()
            expected = {
                "approve": "pending",
                "reject": "pending",
                "withdraw": "active",
                "restore": "past",
                "share": "active",
                "unshare": "active",
            }
            if not row or row["status"] != expected.get(action):
                raise ConfigError("版本状态已变化，请刷新。")
            if action in ("reject", "withdraw"):
                self._retire(row, "rejected" if action == "reject" else "removed", now)
                return
            if action in ("share", "unshare"):
                self.con.execute(
                    "CREATE TABLE IF NOT EXISTS brief_sharing("
                    "brief_id INTEGER PRIMARY KEY,shared_at REAL NOT NULL)"
                )
                if action == "unshare":
                    self.con.execute("DELETE FROM brief_sharing WHERE brief_id=?", (ident,))
                else:
                    if row["reviewed_at"] > now or not self._sources(row, now):
                        raise ConfigError("简介依据已失效，无法共享。")
                    self.con.execute(
                        "INSERT OR IGNORE INTO brief_sharing VALUES(?,?)", (ident, now)
                    )
                return
            legacy = self._legacy()
            if legacy.get("locked"):
                raise ConfigError("群画像已锁定。")
            sources = self._sources(row, now)
            if not sources:
                self._retire(row, "invalid", now)
            elif action == "approve":
                active = self._row("active")
                if (active["id"] if active else 0) != row["base"] or legacy.get(
                    "revision", 0
                ) != row["legacy_revision"]:
                    raise ConfigError("基准版本已变化，请拒绝旧草稿后重新生成。")
                if summary is not None and (not isinstance(summary, str) or len(summary) > 300):
                    raise ConfigError("简介最多 300 字。")
                text = _clean_text(row["summary"] if summary is None else summary, limit=300)
                if not text:
                    raise ConfigError("简介不能为空。")
                if active:
                    self.con.execute(
                        "UPDATE group_briefs SET status='past' WHERE id=?", (active["id"],)
                    )
                self.con.execute(
                    "UPDATE group_briefs SET status='active',summary=?,reviewed_at=? WHERE id=?",
                    (text, now, ident),
                )
                return
        if not sources:
            raise ConfigError("证据已失效，请重新抽样。")
        return self._stage(sources, row["summary"], now, ident)

    def detail(self, now):
        self.index.policy(now)
        with self.memory._lock, self.con:
            if not installed(self.con):
                return {}
            result = {}
            for status in ("active", "pending"):
                row = self._valid(self._row(status), now)
                if row:
                    result[status] = {
                        key: row[key]
                        for key in ("id", "summary", "created_at", "reviewed_at", "base", "origin")
                    }
                    if status == "active":
                        result[status]["shared"] = self._shared(row["id"], now)
                    if status == "pending":
                        sources = self._sources(row, now)
                        result[status]["evidence"] = [
                            {"time": r.event_at, "excerpt": _clean_text(r.text, limit=100)}
                            for r in sources
                        ]
            result["past"] = [
                {"id": r["id"], "reviewed_at": r["reviewed_at"]}
                for r in self.con.execute(
                    "SELECT id,reviewed_at FROM group_briefs WHERE bot_id=? AND group_id=? "
                    "AND status='past' ORDER BY id DESC LIMIT 10",
                    self.scope,
                )
            ]
            return result
