"""Search ranking: recall() and recall_batch() order FTS5 matches by BM25 x confidence only (v5.23.0).

The SQL each path sends is captured and run against a local SQLite FTS5 table built
like the production one, so these tests check the ordering itself, not a string:

- an old memory that matches the query better outranks a new one that matches it worse
  (the removed recency factor reversed this; oaustegard/experiments recall-ranking/)
- priority does not move a weaker match above a stronger one
- a memory whose `t` holds text does not sort first (the removed recency factor made
  its composite NULL, and ORDER BY ... ASC puts NULL first)
- higher confidence still breaks a tie between equal matches
"""

import os
import sqlite3
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts import memory, turso

ROWS = [
    # id, t, summary, priority, confidence
    ("old-strong", "2026-01-05T10:00:00", "turso replica sync latency after the move", 0, 0.5),
    ("new-weak", "2026-12-18T10:00:00", "replica sync notes for a new service", 2, 0.5),
    ("junk-t", "SOME TEXT WRITTEN INTO THE TIMESTAMP COLUMN", "replica mentioned once in passing among many other words here", 0, 0.5),
    ("tie-low-conf", "2026-06-01T10:00:00", "embedding cache warmup", 0, 0.1),
    ("tie-high-conf", "2026-06-01T10:00:00", "embedding cache warmup", 0, 0.9),
]


def _db():
    con = sqlite3.connect(":memory:")
    con.execute("""CREATE TABLE memories (id TEXT PRIMARY KEY, type TEXT, t TEXT, summary TEXT, tags TEXT,
                   priority INTEGER, confidence REAL, access_count INTEGER, session_id TEXT,
                   deleted_at TEXT, is_superseded INTEGER DEFAULT 0)""")
    con.execute("CREATE VIRTUAL TABLE memory_fts USING fts5(id UNINDEXED, summary, tags, tokenize='porter unicode61')")
    for mid, t, summary, prio, conf in ROWS:
        con.execute("INSERT INTO memories VALUES (?, 'world', ?, ?, '[]', ?, ?, 0, NULL, NULL, 0)",
                    (mid, t, summary, prio, conf))
        con.execute("INSERT INTO memory_fts (id, summary, tags) VALUES (?, ?, '[]')", (mid, summary))
    return con


def _run(con, sql, params):
    cur = con.execute(sql, params)
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _fts5_ids(query):
    con = _db()
    with patch.object(turso, "_exec", side_effect=lambda sql, params=None: _run(con, sql, params or [])):
        return [r["id"] for r in turso._fts5_search(query, n=10)]


def _batch_ids(query):
    con = _db()

    def fake_batch(statements):
        return [_run(con, sql, params) for sql, params in statements]

    with patch.object(memory, "_exec_batch", side_effect=fake_batch):
        out = memory.recall_batch([query], n=10, raw=True)
    rows = out[0]
    return [r["id"] if isinstance(r, dict) else r.id for r in rows]


def _check(ids, label):
    assert ids, f"{label}: no results"
    assert ids.index("old-strong") < ids.index("new-weak"), \
        f"{label}: an older, better match must outrank a newer priority-2 weaker match: {ids}"
    assert ids[0] != "junk-t", f"{label}: a row with text in t sorted first: {ids}"


def test_fts5_search_ranks_by_match_not_age_or_priority():
    _check(_fts5_ids("turso replica sync"), "_fts5_search")


def test_recall_batch_ranks_by_match_not_age_or_priority():
    _check(_batch_ids("turso replica sync"), "recall_batch")


def test_confidence_breaks_ties():
    ids = _fts5_ids("embedding cache warmup")
    assert ids.index("tie-high-conf") < ids.index("tie-low-conf"), ids


def test_ranking_sql_has_no_recency_or_priority_factor():
    sqls = []
    with patch.object(turso, "_exec", side_effect=lambda sql, params=None: sqls.append(sql) or []):
        turso._fts5_search("anything", n=5)
        turso._fts5_search("anything", n=5, episodic=True)
    for sql in sqls:
        score = sql.split("AS composite_score")[0]
        assert "julianday" not in score and "priority" not in score, score


if __name__ == "__main__":
    for fn in (test_fts5_search_ranks_by_match_not_age_or_priority,
               test_recall_batch_ranks_by_match_not_age_or_priority,
               test_confidence_breaks_ties,
               test_ranking_sql_has_no_recency_or_priority_factor):
        fn()
        print("PASS:", fn.__name__)
