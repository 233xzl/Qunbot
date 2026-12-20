"""Real Store writes, deterministic SQLite clock and no local instance data."""

from collections import Counter
from dataclasses import replace
from datetime import datetime
import sqlite3

import pytest

from group_agent.config import ArchiveSpec, Collection, MemorySpec, Settings
from group_agent.contracts import Message
from group_agent.memory_evidence import (
    ArchiveEvidence,
    Batch,
    initial_sample,
    install_evidence_index,
)
from group_agent.milky import MessageIds
from group_agent.store import ARCHIVE_INSERT, Store

NOW = int(datetime.fromisoformat("2026-12-19T14:00:00+08:00").timestamp())


class Lab:
    def __init__(self, store):
        self.store = store
        self.con = store.con
        self.now = NOW
        self.con.create_function("unixepoch", 1, lambda _: self.now)
        store.archive_policy = lambda *_: True
        self.cfg = Settings(archive=ArchiveSpec(enabled=True), memory=MemorySpec(enabled=True))
        self.index = ArchiveEvidence(self.con, lambda: self.cfg, "G")

    def add(self, mid, text="技术分享", user="U", *, bot="BOT", group="G", t=NOW, source="live"):
        if source == "import":
            with self.con:
                self.con.execute(
                    ARCHIVE_INSERT, (bot, group, mid, user, t, None, text, source, None)
                )
        else:
            msg = Message(bot, group, mid, user, ({"type": "text", "data": {"text": text}},))
            self.store.ingest(msg, t, self.now, source)

    def read(self, at=NOW, **kwargs):
        return self.index.read(at, since=NOW - 86400, **kwargs)


@pytest.fixture
def lab():
    env = Lab(Store())
    try:
        install_evidence_index(env.con)
        yield env
    finally:
        env.store.close()


def test_legacy_rows_initialization_only_and_restart(tmp_path):
    path = tmp_path / "lab.db"
    lab = Lab(Store(path))
    try:
        lab.add("legacy")
        install_evidence_index(lab.con)
        lab.add("fresh")
        assert lab.index.process(NOW).accepted == 2
    finally:
        lab.store.close()
    lab = Lab(Store(path))
    try:
        install_evidence_index(lab.con)
        assert lab.index.process(NOW) == Batch(0, 0, None)
        assert [r.visible_at for r in lab.read(initialize=True)] == [None, NOW]
        assert [r.ref.message_id for r in lab.read()] == ["fresh"]
    finally:
        lab.store.close()


def test_delayed_arrivals_holes_and_event_time(lab):
    lab.add("future_event", t=NOW + 30)
    lab.add("visible")
    lab.now += 10
    lab.add("late", t=NOW - 100)
    lab.add("history", t=NOW - 100, source="import")
    lab.add("lookup", t=NOW - 100, source="backfill")
    assert lab.index.process(NOW).scanned == 1
    assert lab.index.process(NOW + 10).scanned == 3
    assert lab.index.process(NOW + 30).scanned == 1
    assert [r.ref.message_id for r in lab.read(initialize=True)] == ["visible"]
    assert [r.ref.message_id for r in lab.read(NOW + 10)] == ["late", "visible"]
    assert len(lab.read(NOW + 10, initialize=True)) == 4
    assert len(lab.read(NOW + 30)) == 3
    assert len(lab.index.read(NOW + 30, since=NOW)) == 2


def test_milky_aliases_and_scope(lab):
    lab.con.executescript("""
        CREATE TABLE milky_message_ids(bot_id TEXT,group_id TEXT,seq INTEGER,message_id TEXT);
        INSERT INTO milky_message_ids VALUES('BOT','G',1,'-31');
    """)
    ids = MessageIds("BOT", lab.con)
    lab.add("-31")
    lab.add(ids.local("G", 1))
    lab.add(ids.local("G", 2))
    lab.add("-31", group="B")
    lab.add("-31", bot="B")
    assert lab.index.process(NOW).accepted == 2
    refs = [r.ref for r in lab.read()]
    assert [r.message_id for r in refs] == ["-31", "m:2"]
    for field in ("bot_id", "group_id"):
        with pytest.raises(PermissionError):
            lab.read(ref=replace(refs[0], **{field: "B"}))
    assert ArchiveEvidence(lab.con, lambda: lab.cfg, "B").process(NOW).accepted == 1
    lab.cfg = replace(lab.cfg, bot_id="B")
    with pytest.raises(PermissionError):
        lab.read()
    assert ArchiveEvidence(lab.con, lambda: lab.cfg, "G").process(NOW).accepted == 1


def test_crash_retry_duplicates_and_all_filtered(lab):
    lab.add("a")
    lab.add("b")
    lab.add("b")
    lab.con.executescript("""
        CREATE TRIGGER fail BEFORE UPDATE ON archive_evidence WHEN NEW.message_id='b'
        BEGIN SELECT RAISE(ABORT,'interrupted'); END;
    """)
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        lab.index.process(NOW)
    assert lab.read() == []
    lab.con.execute("DROP TRIGGER fail")
    assert lab.index.process(NOW) == Batch(2, 2, 2)
    lab.add("bot", user="BOT")
    lab.add("sync", source="self_sync")
    lab.add("empty", " [表情][卡片：快讯]@{22} [图片][转发] ")
    lab.add("disabled", user="blocked")
    lab.add("expired", t=NOW - 181 * 86400)
    lab.cfg = replace(lab.cfg, blocked_users=frozenset({"blocked"}))
    assert lab.index.process(NOW, limit=3) == Batch(3, 0, 5)
    assert lab.index.process(NOW) == Batch(2, 0, 7)
    assert lab.index.process(NOW) == Batch(0, 0, None)
    assert len(lab.read(initialize=True)) == 2


def test_recall_clear_replacement_and_reimport_cannot_reuse_reference(lab):
    lab.add("1")
    lab.index.process(NOW)
    ref = lab.read()[0].ref
    lab.store.revoke("BOT", "G", "1", "U")
    assert lab.read(ref=ref) == []
    lab.add("1", source="import")
    lab.index.process(NOW)
    assert not lab.read(initialize=True)
    lab.add("2", source="import")
    lab.index.process(NOW)
    ref = lab.read(initialize=True)[0].ref
    with lab.con:
        lab.con.execute("DELETE FROM archive")
    lab.add("2", source="import")
    lab.index.process(NOW)
    assert not lab.read(ref=ref, initialize=True)
    new_ref = lab.read(initialize=True)[0].ref
    with lab.con:
        lab.con.execute("UPDATE archive SET text='modified'")
    lab.index.process(NOW)
    assert not lab.read(ref=new_ref, initialize=True)


@pytest.mark.parametrize(
    "changes",
    [
        {"blocked_groups": frozenset({"G"})},
        {"collection": Collection(disabled_groups=frozenset({"G"}))},
        {"group_profiles": {"G": {"enabled": True, "archive": {"enabled": False}}}},
        {"memory": MemorySpec(enabled=False)},
    ],
)
def test_policy_rechecked_before_read_and_processing(lab, changes):
    lab.add("1")
    lab.index.process(NOW)
    ref = lab.read()[0].ref
    lab.cfg = replace(lab.cfg, blocked_users=frozenset({"U"}))
    assert not lab.read(ref=ref)
    lab.cfg = replace(lab.cfg, blocked_users=frozenset(), **changes)
    with pytest.raises(PermissionError):
        lab.read(ref=ref)
    with pytest.raises(PermissionError):
        lab.index.process(NOW)


def test_policy_changed_before_commit(lab):
    lab.add("1")
    configs = iter([lab.cfg, lab.cfg, replace(lab.cfg, blocked_users=frozenset({"U"}))])
    index = ArchiveEvidence(lab.con, lambda: next(configs), "G")
    with pytest.raises(PermissionError):
        index.process(NOW)
    assert lab.index.process(NOW).scanned == 1


def test_coverage_dedup_and_balancing(lab):
    lab.add("old", t=NOW - 31 * 86400)
    for i in range(300):
        lab.add(str(i), f"主题{i}", str(i % 5), t=NOW - (i % 3) * 86400 - (i % 2) * 21600)
    lab.add("repeat", " 主题 0 ", "0")
    for i in range(200):
        lab.add(f"s{i}", f"刷屏{i}", "0")
    lab.index.process(NOW, limit=300)
    assert not initial_sample(lab.index, NOW).ready
    lab.index.process(NOW, limit=300)
    sample = initial_sample(lab.index, NOW)
    assert sample.ready and (sample.total, sample.days, sample.speakers) == (500, 3, 5)
    assert sample == initial_sample(lab.index, NOW)
    assert len(sample.items) == 120
    assert max(Counter(r.user_id for r in sample.items).values()) <= 30
    assert max(Counter((NOW - r.event_at) // 86400 for r in sample.items).values()) <= 48


def test_local_midnight_and_repeated_text_does_not_inflate_coverage(lab):
    midnight = NOW - 14 * 3600
    for i, t in enumerate([midnight - 1, midnight, midnight - 86401]):
        lab.add(str(i), "同一条" if i else "不同", t=t)
    lab.index.process(NOW)
    sample = initial_sample(lab.index, NOW)
    assert (sample.total, sample.days, sample.speakers) == (2, 2, 1)
