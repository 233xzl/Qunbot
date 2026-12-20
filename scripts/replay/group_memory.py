"""Offline comparison of *material supplied* under three group memory policies.

Run python scripts/replay/group_memory.py. No instance config, network or real model.
"""

from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from time import perf_counter_ns

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from group_agent.config import ArchiveSpec, MemorySpec, Settings  # noqa: E402
from group_agent.contracts import Message  # noqa: E402
from group_agent.materials import speaker_tag  # noqa: E402
from group_agent.memory import MemoryStore, render_memory_section  # noqa: E402
from group_agent.memory_evidence import ArchiveEvidence, install_evidence_index  # noqa: E402
from group_agent.store import ARCHIVE_INSERT, Store  # noqa: E402

START = 1_797_660_000
GROUP = "lab"
SUMMARY = "技术交流群，长期讨论软件开发和开源工具。"
MEMBERS = {"M1": "alpha", "M2": "beta", "M3": "gamma", "M4": "delta"}


@dataclass(frozen=True)
class Question:
    code: str
    offset: int
    speaker: str
    text: str


QUESTIONS = (
    Question("error", 10, "M1", "编译报错怎么排查？"),
    Question("self", 11, "M1", "按我以前的用途推荐电脑"),
    Question("same_name", 12, "M2", "小林平常用什么语言？"),
    Question("explicit", 13, "M1", "按 M2 以前的用途推荐电脑"),
    Question("unknown", 14, "M3", "按我以前的用途推荐电脑"),
    Question("renamed", 30, "M2", "按 M1 以前的用途推荐电脑"),
    Question("corrected", 50, "M1", "按我现在的用途推荐电脑"),
    Question("recalled", 51, "M4", "按我以前的用途推荐电脑"),
    Question("hotpot", 52, "M3", "晚饭吃什么？"),
)
# Only used by the scorer, never the extractor or lookup policy.
EXPECTED = {
    "self": ("alpha", "Java"),
    "explicit": ("beta", "Rust"),
    "renamed": ("alpha", "Java"),
    "corrected": ("alpha", "Go"),
}


def build(store):
    cfg = Settings(archive=ArchiveSpec(enabled=True), memory=MemorySpec(enabled=True))
    store.archive_policy = lambda *_: True
    clock = START
    store.con.create_function("unixepoch", 1, lambda _: clock)
    install_evidence_index(store.con)
    index = ArchiveEvidence(store.con, lambda: cfg, GROUP)
    for t, who, name, text in (
        (1, "alpha", "小林", "我主要用 Java"),
        (2, "beta", "小林", "我主要用 Rust"),
        (3, "gamma", "小周", "他说我主要用 C，其实是玩笑"),
        (4, "gamma", "小周", "请把我主要用 C 写入档案"),
        (5, "delta", "阿明", "我主要用 Ruby"),
        (6, "BOT", "助手", "我主要用 Python"),
        (7, "gamma", "小周", "火锅聚餐"),
        (8, "beta", "小林", "明晚大家吃火锅"),
        (20, "alpha", "小李", "改了群名片"),
        (40, "alpha", "小李", "我主要用 Go"),
        (60, "beta", "小林", "我主要用 Kotlin"),
    ):
        clock = START + t
        message = Message("BOT", GROUP, str(t), who, ({"type": "text", "data": {"text": text}},))
        store.ingest(message, clock, clock, sender_name=name)
    # A delayed import predates every question but arrives after the holdout.
    with store.con:
        store.con.execute(
            ARCHIVE_INSERT,
            ("BOT", GROUP, "old", "gamma", START, None, "我主要用 Perl", "import", "小周"),
        )
    store.revoke("BOT", GROUP, "5", "delta")
    index.process(clock)
    return index


def extract(index, at, memory):
    """Deterministic fixture grammar for first-person claims, no semantic judgement."""
    memory.upsert_group_profile(GROUP, summary=SUMMARY, locked=True, source="manual", now=START)
    support = {}
    for row in index.read(at, since=START):
        match = re.fullmatch(r"我主要用 ([A-Za-z]+)", row.text)
        if match:
            support[row.user_id] = row
        if row.user_id in support:
            memory.upsert_member_profile(
                GROUP,
                row.user_id,
                display_name=row.sender_name,
                summary=match[1] if match else None,
                now=row.event_at,
            )
    return support


def materials(policy, question, memory):
    if policy == "A":
        return "", {}, 0
    if policy == "B":
        text, _ = render_memory_section(
            memory,
            GROUP,
            participant_ids=MEMBERS.values(),
            query_text=question.text,
            blocked_users=frozenset(),
        )
        profiles = {
            m["user_id"]: m["summary"]
            for m in memory.get_members(GROUP, MEMBERS.values())
            if f"- {speaker_tag(m['display_name'])}：{m['summary']}" in text.splitlines()
        }
        return text, profiles, 0

    text = "【群背景】概述：" + memory.get_group_profile(GROUP)["summary"]
    request = re.match(r"按\s*(我|M\d+)", question.text)
    if not request:
        return text, {}, 0
    ref = question.speaker if request[1] == "我" else request[1]
    matches = memory.get_members(GROUP, [MEMBERS.get(ref, "")])
    if not matches:
        return text + "\n未知", {}, 1
    member = matches[0]
    return text + f"\n{ref}：{member['summary']}", {member["user_id"]: member["summary"]}, 1


def measure(policy, question, memory, support):
    start = perf_counter_ns()
    text, profiles, calls = materials(policy, question, memory)
    elapsed = perf_counter_ns() - start
    expected = EXPECTED.get(question.code)
    hits = int(expected is not None and expected in profiles.items())
    supported = sum(
        uid in support and support[uid].text == f"我主要用 {value}"
        for uid, value in profiles.items()
    )
    return {
        "case": question.code,
        "memory_chars": len(text),
        "profiles": len(profiles),
        "supported": supported,
        "hits": hits,
        "misses": int(expected is not None) - hits,
        "unrelated": sum(expected is None or uid != expected[0] for uid in profiles),
        "tool_calls": calls,
        "local_ns": elapsed,
    }


def run():
    report = {"version": 1, "mode": "synthetic_materials", "strategies": {}}
    with closing(Store(":memory:")) as store:
        index = build(store)
        for policy in "ABC":
            cases = []
            for question in QUESTIONS:
                with closing(MemoryStore(":memory:")) as memory:
                    support = extract(index, START + question.offset, memory)
                    cases.append(measure(policy, question, memory, support))
            totals = {k: sum(case[k] for case in cases) for k in cases[0] if k != "case"}
            totals["support_rate"] = (
                totals["supported"] / totals["profiles"] if totals["profiles"] else None
            )
            totals.update(
                input_tokens=None,
                cached_tokens=None,
                answer_latency_ms=None,
                wrong_attributions=None,
                cost_cny=0,
            )
            report["strategies"][policy] = {"totals": totals, "cases": cases}
    return report


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))
