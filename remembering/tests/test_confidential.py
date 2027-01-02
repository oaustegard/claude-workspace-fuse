"""recall() and its siblings leave out memories tagged 'confidential'.

A tiny in-memory SQLite store stands in for Turso, so the SQL itself runs.
"""

import inspect
import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scripts.boot  # noqa: F401 - loaded so sys.modules holds the module

from scripts import memory, turso

# `scripts.boot` the attribute is the boot() function; the module is here.
boot_mod = sys.modules["scripts.boot"]

ROWS = [("pub-1", ["raven"], ["sec-1"]), ("sec-1", ["raven", "confidential"], []),
        ("pub-2", ["raven", "confidential-ish"], []), ("pub-3", None, [])]


@pytest.fixture
def store(monkeypatch):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.create_function("ln", 1, lambda x: 0.0)
    db.execute("CREATE TABLE memories (id, type, t, created_at, summary, confidence, tags, refs, priority,"
               " access_count, session_id, valid_from, deleted_at, is_superseded DEFAULT 0)")
    db.execute("CREATE VIRTUAL TABLE memory_fts USING fts5(id, summary, tags)")
    now = db.execute("SELECT datetime('now')").fetchone()[0]
    for i, (mid, tags, refs) in enumerate(ROWS):
        tags = None if tags is None else json.dumps(tags)
        db.execute("INSERT INTO memories (id,type,t,created_at,summary,tags,refs) VALUES (?,?,?,?,?,?,?)",
                   (mid, "decision", f"2026-01-0{i + 1}T00:00:00Z", now, "raven note", tags, json.dumps(refs)))
        db.execute("INSERT INTO memory_fts VALUES (?,?,?)", (mid, "raven note", tags or ""))

    calls = []

    def run(sql, params=()):
        calls.append(sql)
        return [dict(r) for r in db.execute(sql, params).fetchall()]

    for mod in (memory, turso, boot_mod):
        monkeypatch.setattr(mod, "_exec", run)
    monkeypatch.setattr(memory, "_exec_batch", lambda sts: [run(*s) for s in sts])
    monkeypatch.setattr(memory, "_update_access_tracking", lambda ids: None)
    monkeypatch.setattr(memory, "_cooccurrence_expand", lambda *a, **k: [])
    return calls


SEARCHES = {
    "fts": lambda **k: memory.recall("raven", **k),
    "expansion": lambda **k: memory.recall("raven", expansion_threshold=9, **k),
    "strict": lambda **k: memory.recall("raven", strict=True, **k),
    "no_text": lambda **k: memory.recall(**k),
    "since": lambda **k: memory.recall_since("2025-01-01T00:00:00Z", **k),
    "between": lambda **k: memory.recall_between("2025-01-01T00:00:00Z", "2027-01-01T00:00:00Z", **k),
    "batch": lambda **k: memory.recall_batch(["raven"], **k)[0],
}


def test_every_search_function_is_covered():
    public = {n for n, f in inspect.getmembers(memory, inspect.isfunction)
              if n.startswith("recall") and f.__module__ == memory.__name__}
    assert public == {"recall", "recall_since", "recall_between", "recall_batch"}


@pytest.mark.parametrize("name", SEARCHES)
def test_withheld_by_default_and_reported(store, capsys, name):
    got = SEARCHES[name]()
    assert {m["id"] for m in got} == {"pub-1", "pub-2", "pub-3"}
    assert got.withheld == 1
    assert "1 confidential withheld" in repr(got)
    assert "1 matching memories withheld" in capsys.readouterr().err


@pytest.mark.parametrize("name", SEARCHES)
def test_flag_includes(store, capsys, name):
    got = SEARCHES[name](confidential=True)
    assert "sec-1" in {m["id"] for m in got}
    assert got.withheld == 0
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("kw", [{"tags": ["confidential"]}, {"tags_all": ["raven", "confidential"]},
                                {"tags_any": ["confidential"]}])
def test_naming_the_tag_includes(store, kw):
    assert [m["id"] for m in memory.recall("raven", **kw)] == ["sec-1"]


def test_page_is_refilled(store):
    # The newest-first page of 3 holds sec-1; a filtered second query replaces it.
    assert len(memory.recall(n=3)) == 3


def test_no_second_query_when_nothing_is_withheld(store):
    memory.recall("raven", tags=["confidential-ish"], expansion_threshold=0)
    assert len(store) == 1


def test_raw_is_filtered_too(store):
    got = memory.recall("raven", raw=True)
    assert type(got) is list
    assert "sec-1" not in {m["id"] for m in got}


def test_chain_stops_at_confidential_unless_it_is_the_root(store):
    assert [m["id"] for m in memory.get_chain("pub-1")] == ["pub-1"]
    assert [m["id"] for m in memory.get_chain("pub-1", confidential=True)] == ["pub-1", "sec-1"]
    assert [m["id"] for m in memory.get_chain("sec-1")] == ["sec-1"]


def test_boot_recent_activity_skips_confidential(store):
    assert {m["id"] for m in boot_mod._load_recent_activity()} == {"pub-1", "pub-2", "pub-3"}


def test_mark_confidential_hides_a_stored_memory(store):
    assert memory.mark_confidential(["pub-2"], "family") == 1
    assert memory.mark_confidential(["pub-2"], "family") == 0
    assert "pub-2" not in {m["id"] for m in memory.recall("raven")}
    (row,) = [m for m in memory.recall("raven", confidential=True) if m["id"] == "pub-2"]
    assert json.loads(row["tags"]) == ["raven", "confidential-ish", "confidential", "family"]
