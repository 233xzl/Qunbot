"""Keep unit tests away from the repository's local instance databases."""

import os
from pathlib import Path
import sqlite3
from urllib.request import url2pathname

import pytest


_DATA = (Path(__file__).resolve().parents[2] / "data").resolve()


@pytest.fixture(autouse=True, scope="session")
def protect_instance_databases():
    connect = sqlite3.connect

    def checked_connect(database, *args, **kwargs):
        name = os.fsdecode(database)
        if name.startswith("file:"):
            name = url2pathname(name[5:].split("?", 1)[0])
        if name and name != ":memory:" and Path(name).resolve().is_relative_to(_DATA):
            pytest.fail("Use a temporary SQLite database instead of the instance data directory")
        return connect(database, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sqlite3, "connect", checked_connect)
        yield
