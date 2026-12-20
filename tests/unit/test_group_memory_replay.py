from contextlib import closing
import json
from pathlib import Path
import runpy
import socket
import sqlite3

import pytest

from group_agent.memory import MemoryStore
from group_agent.store import Store


@pytest.fixture
def replay(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("offline replay attempted network access")

    connect = sqlite3.connect

    def only_memory(path, *args, **kwargs):
        assert path == ":memory:"
        return connect(path, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(sqlite3, "connect", only_memory)
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "src"))
    return runpy.run_path(str(Path(__file__).parents[2] / "scripts/replay/group_memory.py"))


def test_material_report(replay):
    report = replay["run"]()
    payload = json.dumps(report, ensure_ascii=False)
    for private in ("alpha", "小林", "我主要用", "小李", "技术交流群", "推荐电脑"):
        assert private not in payload
    policies = report["strategies"]
    a, b, c = [policies[p]["totals"] for p in "ABC"]
    assert a["support_rate"] is None and a["misses"] == 4
    assert b["hits"] == c["hits"] == 4
    assert b["unrelated"] == 14 and c["unrelated"] == 0
    assert b["support_rate"] == c["support_rate"] == 1
    assert 0 == a["memory_chars"] < c["memory_chars"] < b["memory_chars"]
    assert c["tool_calls"] == 6
    assert c["input_tokens"] is None and c["cost_cny"] == 0
    cases = {row["case"]: row for row in policies["C"]["cases"]}
    for key in ("error", "same_name", "hotpot"):
        assert cases[key]["profiles"] == cases[key]["tool_calls"] == 0
    for key in ("recalled", "unknown"):
        assert cases[key]["profiles"] == 0 and cases[key]["tool_calls"] == 1
    assert cases["corrected"]["hits"] == cases["renamed"]["hits"] == 1


def test_time_split_identity_and_locked_group(replay):
    with closing(Store()) as store:
        index = replay["build"](store)
        start = replay["START"]
        group = replay["GROUP"]
        for offset, name, language in [
            (12, "小林", "Java"),
            (30, "小李", "Java"),
            (50, "小李", "Go"),
        ]:
            with closing(MemoryStore()) as memory:
                support = replay["extract"](index, start + offset, memory)
                assert set(support) == {"alpha", "beta"}
                first, second = memory.get_members(group, ["alpha", "beta"])
                assert (first["display_name"], first["summary"]) == (name, language)
                assert (second["display_name"], second["summary"]) == ("小林", "Rust")
                assert not memory.upsert_group_profile(group, summary="火锅群", now=start + offset)
                assert memory.get_group_profile(group)["summary"] == replay["SUMMARY"]

        def current_members(at):
            return {r.user_id for r in index.read(at, since=at - 1800) if "火锅" in r.text}

        assert current_members(start + 52) == {"beta", "gamma"}
        assert not current_members(start + 1900)
        assert not any(r.source == "import" for r in index.read(start + 60, since=start))
        assert all(r.user_id != "BOT" for r in index.read(start + 60, since=start, initialize=True))
