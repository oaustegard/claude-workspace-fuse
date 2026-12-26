"""Bytte the packrat: what it may touch, what it forgets, and that it lives a varied life."""
import copy
import json
import random
import zlib
from datetime import date, timedelta

import numpy as np
import pytest

from muninn_utils import bytte as B

TODAY = date(2026, 12, 22)
WORDS = [
    "harbour", "lantern", "gravel", "violin", "thunder", "herring", "moss", "copper", "saddle", "glacier",
    "pepper", "anchor", "orchard", "telegram", "walnut", "granite", "ferry", "whistle", "marrow", "juniper",
]


def embed(texts):
    """Deterministic bag-of-words vectors, so alike sentences get alike vectors."""
    out = []
    for t in texts:
        v = np.zeros(32)
        for w in t.lower().split():
            v += np.random.default_rng(zlib.crc32(w.encode())).normal(size=32)
        out.append(v / np.linalg.norm(v))
    return np.array(out)


def row(i, *, age=100, tags=(), type_="world", summary=None):
    rng = random.Random(i)
    a, b, c = rng.sample(WORDS, 3)
    return {"id": f"{i:08d}-0000", "type": type_, "tags": json.dumps(list(tags)),
            "created_at": (TODAY - timedelta(days=age)).isoformat() + "T10:00:00Z",
            "summary": summary or f"The {a} beside the {b} reminded somebody of {c} that evening."}


def store(n=200):
    return [row(i, age=(i * 7) % 300) for i in range(n)]


def live(state, rows, nights):
    did, doors = [], []
    for k in range(nights):
        did.append(B.wake(state, rows, TODAY + timedelta(days=k), embed))
        if state["door"]:
            doors.append(copy.deepcopy(state["door"]))
    return did, doors


@pytest.mark.parametrize("bad", [
    {"tags": ["confidential"]}, {"tags": ["cycling", "biography"]}, {"tags": ["Health"]},
    {"tags": ["correction"]}, {"tags": ["audited-2026-10-09"]}, {"tags": ["codex-2026-10-11"]},
    {"type_": "procedure"},
])
def test_off_limits_memories_are_never_carried(bad):
    secret = "Nobody should ever find this particular sentence lying at the door."
    rows = store(60) + [row(900 + k, age=k % 5, summary=secret, **bad) for k in range(40)]
    state = B.birth(rows, TODAY, embed, seed=3)
    _, doors = live(state, rows, 40)
    assert doors
    assert secret not in json.dumps([state, doors])


def test_every_off_limits_tag_is_refused():
    for tag in [*B.OFF_LIMITS, *(p + "x" for p in B.OFF_LIMITS_PREFIXES)]:
        assert not B.allowed(row(1, tags=[tag])), tag
    assert B.allowed(row(1, tags=["cycling"]))


def test_a_forgotten_memory_leaves_the_nest_at_the_next_wake():
    rows = store()
    state = B.birth(rows, TODAY, embed, seed=1)
    gone = state["midden"][0]
    rows = [r for r in rows if r["id"] != gone["id"]]
    B.wake(state, rows, TODAY, embed)
    assert gone["id"] not in {i["id"] for i in state["midden"]}
    assert "threw out 1" in state["diary"][-1]["did"]


def test_a_memory_made_confidential_leaves_the_nest_too():
    rows = store()
    state = B.birth(rows, TODAY, embed, seed=1)
    target = state["midden"][0]["id"]
    for r in rows:
        if r["id"] == target:
            r["tags"] = '["confidential"]'
    B.wake(state, rows, TODAY, embed)
    assert target not in {i["id"] for i in state["midden"]}


def test_it_wakes_once_per_date():
    rows = store()
    state = B.birth(rows, TODAY, embed, seed=1)
    B.wake(state, rows, TODAY, embed)
    before = copy.deepcopy(state)
    assert B.wake(state, rows, TODAY, embed) == "already up tonight"
    assert state == before


def test_nights_vary_and_most_doors_are_empty():
    rows = store(600)
    did, doors = live(B.birth(rows, TODAY, embed, seed=5), rows, 120)
    assert {"slept in", "made a swap", "carried something home and kept everything"} <= set(did)
    assert 0.1 < len(doors) / 120 < 0.6


def test_a_swap_leaves_an_old_scrap_and_removes_it_from_the_nest():
    rows = store(600)
    state = B.birth(rows, TODAY, embed, seed=5)
    for k in range(60):
        nest = {i["id"]: i for i in state["midden"]}
        day = TODAY + timedelta(days=k)
        if B.wake(state, rows, day, embed) == "made a swap":
            left, took = state["door"]["ids"]
            assert left in nest and left not in {i["id"] for i in state["midden"]}
            assert took in {i["id"] for i in state["midden"]}
            assert (day - date.fromisoformat(nest[left]["stored"])).days >= B.OLD_DAYS
            assert nest[left]["scrap"] in state["door"]["line"]
            return
    pytest.fail("no swap in 60 nights")


def test_the_deed_never_quotes_a_memory():
    rows = store()
    did, _ = live(B.birth(rows, TODAY, embed, seed=2), rows, 40)
    assert not any("reminded somebody" in d for d in did)


def test_two_seeds_give_two_characters():
    a, b = (B.birth(store(), TODAY, embed, seed=s) for s in (1, 2))
    assert a["nature"] != b["nature"] and a["midden"] != b["midden"]


def test_offers_are_sometimes_taken_and_sometimes_ignored():
    rows = store()
    answers = set()
    for k in range(40):
        state = B.birth(rows, TODAY, embed, seed=k)
        text = "A brass key for a door that was bricked up."
        took = B.consider(state, text, rows, TODAY, embed, random.Random(k))
        assert took == (text in {i["scrap"] for i in state["midden"]})
        answers.add(took)
    assert answers == {True, False}


def test_an_offer_survives_tidying_and_a_long_one_is_refused():
    rows = store()
    state = B.birth(rows, TODAY, embed, seed=1)
    state["midden"].append({"id": None, "scrap": "x", "stored": "2026-12-22", "taken": "2026-12-22"})
    B.tidy(state, rows)
    assert state["midden"][-1]["scrap"] == "x"
    with pytest.raises(ValueError):
        B.consider(state, "y" * 201, rows, TODAY, embed, random.Random(0))


def test_scraps_are_plain_sentences():
    text = ("Short one.\n- **The raven kept the button for a whole winter without knowing why.**\n"
            "Run `pip install foo` from the root of the repository before anything else happens.\n"
            "See https://example.com for the full story of the raven and its winter button.\n"
            "This line has no ending because somebody cut it off in the middle of")
    assert B.scraps(text) == ["The raven kept the button for a whole winter without knowing why."]


def test_an_empty_store_answer_cannot_empty_the_nest(monkeypatch):
    memory = pytest.importorskip("scripts.memory")
    monkeypatch.setattr(memory, "_exec", lambda *a, **k: [])
    with pytest.raises(RuntimeError):
        B._rows()


def test_visit_reads_like_a_visit():
    rows = store()
    state = B.birth(rows, TODAY, embed, seed=1)
    live(state, rows, 5)
    out = B.visit(state, TODAY + timedelta(days=5))
    assert "Bytte, 5 nights old" in out and "At the door:" in out


def page(i, day, text):
    return {**row(i, tags=["bytte", B.DIARY_TAG], type_="experience", summary=text),
            "created_at": f"{day}T10:00:00Z"}


def test_diary_reads_in_order_and_marks_the_pages_bytte_has_been_into():
    first, second = page(901, "2026-12-22", "Page one."), page(902, "2026-12-24", "Page two.")
    rows = [second, *store(20), first]
    out = B.diary({"known": [second["id"]]}, rows)
    assert out.index("Page one.") < out.index("Page two.") < out.index("🐾")
    assert out.count("🐾") == 1
    assert B.diary(None, store(5)) == "No pages yet."


def test_bytte_may_steal_from_the_diary():
    assert B.allowed(page(901, "2026-12-22", "Page one."))
