"""
Memory CRUD and query operations for remembering skill.

This module handles:
- Memory creation (remember, remember_bg)
- Memory querying (recall, recall_since, recall_between)
- Memory updates (supersede, reprioritize)
- Memory deletion (forget)
- Access tracking

Imports from: state, turso, config

v5.4.0: Enhanced retrieval with tag co-occurrence expansion and boost-aware scoring (#383).
v5.0.0: Removed local cache dependency. All queries go through Turso FTS5.
"""

import json
import re
import sys
import uuid
import threading
import time
import atexit
import warnings
from datetime import datetime, UTC

from . import state
from .provenance import write_source
from .state import TYPES, get_session_id
from .turso import (
    _exec, _exec_batch, _fts5_search, _retry_with_backoff,
    _build_cooccurrence, _update_cooccurrence_add, _update_cooccurrence_remove,
    _cooccurrence_expand, _escape_like, CONFIDENTIAL_TAG, NOT_CONFIDENTIAL_SQL
)
# Import config_get and config_set for recall-triggers management
from .config import config_get, config_set
from .result import wrap_results, normalize_to_utc, MemoryResult, MemoryResultList
from .aliases import accept_aliases, MemoryWriteId

class ShellDamageWarning(UserWarning):
    """Memory text shows the marks of `$` eaten by shell expansion before it reached Python."""


warnings.simplefilter("always", ShellDamageWarning)

# Inside a double-quoted bash string or an unquoted heredoc, `$7` expands to
# nothing: "$7.2B" arrives here as ".2B", "$400B/yr" as "00B/yr", "$2,500" as
# ",500". Found in 24 stored memories by the 2026-10-11 codex reconciliation.
# The original is gone by the time Python sees the text, so this only warns:
# the caller can still re-issue the write through a quoted heredoc.
_SHELL_DAMAGE = re.compile(
    r"(?<![\w$€£¥.,])\.\d+\s?(?:B|M|K|T|bn|tn)\b"          # .2B
    r"|(?<![\w$€£¥.,])0\d+(?:\.\d+)?\s?(?:B|M|K|T|bn|k)\b"  # 00B, 03.5B
    r"|\(~?0[BMKT]\)"                                    # (~0B)
    r"|(?<![\w$€£¥\d.,]),\d{3}\b"                          # ,500
)


def _warn_shell_damage(summary: str) -> list:
    """Warn when `summary` looks like a shell ate its dollar amounts; return the suspect spans."""
    if not isinstance(summary, str):
        return []
    spans = [m.group(0) for m in _SHELL_DAMAGE.finditer(summary)]
    if spans:
        warnings.warn(
            f"memory text has {len(spans)} span(s) that look like shell expansion removed a "
            f"'$' and the digit after it: {spans[:5]}. Bash expands $1-$9 and $NAME inside "
            "double quotes and unquoted heredocs, so the write stored the damaged text. Re-issue "
            "it through a quoted heredoc (python3 - <<'EOF' ... EOF) or the Muninn remember tool, "
            "then forget or supersede this one.",
            ShellDamageWarning,
            stacklevel=3,
        )
    return spans


# v3.2.0: Register automatic flush on exit to prevent data loss from background writes
@atexit.register
def _auto_flush_on_exit():
    """Automatically flush pending background writes on process exit.

    This prevents data loss when background writes are pending and the process terminates.
    Registered with atexit to ensure it runs even on abnormal exits.
    """
    with state._pending_writes_lock:
        pending_count = len(state._pending_writes)

    if pending_count > 0:
        # Only print if there are actually pending writes
        result = flush(timeout=10.0)
        completed = result.get('completed', 0)
        timed_out = result.get('timed_out', 0)
        if completed > 0 or timed_out > 0:
            print(f"Muninn: Auto-flushed {completed} background writes on exit ({timed_out} timed out)")

    # Drain buffered access_count increments (v5.x.0, #issue-batch-access)
    try:
        _flush_access_tracking()
    except Exception as e:
        # Access tracking is advisory; never block exit on its failure
        print(f"Muninn: Access tracking flush on exit failed: {e}")



def _resolve_memory_id(memory_id: str) -> str:
    """Resolve a full or partial memory ID to a full UUID.

    Supports both full UUIDs (36 chars with hyphens) and unique prefixes.
    For full UUIDs, returns as-is without database lookup.
    For partial IDs, queries for active memories matching the prefix.

    Args:
        memory_id: Full UUID or unique prefix of a memory ID.

    Returns:
        Full UUID string.

    Raises:
        ValueError: If partial ID matches zero or multiple memories.

    v5.1.0: Added for partial ID support (#244).
    """
    # Full UUID — return as-is
    if len(memory_id) == 36 and memory_id.count('-') == 4:
        return memory_id

    # Partial ID — resolve via prefix match
    matches = _exec(
        "SELECT id FROM memories WHERE id LIKE ? AND deleted_at IS NULL",
        [f"{memory_id}%"]
    )
    if len(matches) == 0:
        raise ValueError(f"No active memory found matching prefix '{memory_id}'")
    if len(matches) > 1:
        ids = [m['id'][:12] + '...' for m in matches[:5]]
        raise ValueError(
            f"Partial id '{memory_id}' matches {len(matches)} memories: {ids}. "
            "Provide a longer prefix for a unique match."
        )
    return matches[0]['id']


def _expand_ref_id(ref_id: str) -> str:
    """Full id for a unique prefix, else the input unchanged.

    Matches retired rows too: a citation of a superseded memory is still a
    citation of that memory. 181 live refs were stored as 8-character prefixes
    before this existed, and exact-match readers saw each as a dead pointer.
    """
    from .integrity import is_full_id, MIN_PREFIX
    if not isinstance(ref_id, str) or is_full_id(ref_id) or len(ref_id) < MIN_PREFIX:
        return ref_id
    try:
        rows = _exec("SELECT id FROM memories WHERE id LIKE ? LIMIT 2", [f"{ref_id}%"])
    except Exception:  # noqa: BLE001 - never fail a write over a lookup
        return ref_id
    return rows[0]["id"] if len(rows) == 1 else ref_id


def _expand_refs(refs) -> list:
    """Drop None entries and expand id prefixes, leaving other shapes alone."""
    from .integrity import ref_id
    out = []
    for item in refs or []:
        if item is None:
            continue
        rid = ref_id(item)
        if rid is not None:
            full = _expand_ref_id(rid)
            if full != rid:
                item = full if isinstance(item, str) else {**item, "id": full}
        out.append(item)
    return out


_SUPERSEDED_BY_READY = False


def _ensure_superseded_by_ready() -> None:
    """Add the superseded_by column once per process before supersede() uses it.

    boot() does this too, but supersede() must not depend on boot having run:
    the pipeline below is not a transaction, and a failed UPDATE there still
    lets the INSERT land, leaving the original live beside its replacement.
    """
    global _SUPERSEDED_BY_READY
    if _SUPERSEDED_BY_READY:
        return
    from .integrity import ensure_superseded_by_column
    ensure_superseded_by_column(_exec)
    _SUPERSEDED_BY_READY = True


def _write_memory(mem_id: str, summary: str, type: str, now: str, conf: float,
                  tags: list, refs: list, priority: int, valid_from: str, session_id: str) -> None:
    """Internal helper: write memory to Turso (blocking).

    v2.0.0: Simplified schema - removed entities, importance, salience, memory_class, embedding. Added priority field.
    v3.2.0: Re-enabled session_id tracking.
    v5.x.0 (#issue-superseded-col): Maintain is_superseded flag on referenced memories.
    v5.7.0 (#issue-refs-no-auto-supersede): refs are citation/provenance edges, NOT supersede edges.
        Removed the implicit UPDATE that flagged every referenced memory is_superseded=1
        on insert. Two real-world callers (Phase 3 syntheses, boot.py reflection clusters)
        used refs as provenance and were silently corrupting their citations. The supersede
        flag now lives only on the explicit supersede() path; remember(refs=...) is
        side-effect-free with respect to the referenced rows.
    """
    clean_refs = _expand_refs(refs)
    _exec(
        """INSERT INTO memories (id, type, t, summary, confidence, tags, refs, priority,
           session_id, created_at, updated_at, valid_from, access_count, last_accessed, source)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)""",
        [mem_id, type, now, summary, conf,
         json.dumps(tags or []), json.dumps(clean_refs),
         priority, session_id, now, now, valid_from, write_source()]
    )

    # NOTE: previous versions auto-flagged referenced memories is_superseded=1 here.
    # That conflated supersede semantics ("this replaces the referenced rows") with
    # citation semantics ("this was derived from / cites the referenced rows"). Phase 3
    # tag syntheses and reflection clustering used refs as citations and got their
    # source memories silently flagged. Use supersede() when you want supersede
    # semantics — it is the single explicit path that sets is_superseded=1.


# @lat: [[memory#Core Operations]]
@accept_aliases
def remember(summary: str, type: str = None, *, tags: list = None, conf: float = None,
             refs: list = None, priority: int = 0, valid_from: str = None,
             sync: bool = True, session_id: str = None,
             alternatives: list = None,
             mem_type: str = None,
             idempotency_window: int = 60,
             # Deprecated parameters (ignored in v2.0.0, kept for backward compat)
             entities: list = None, importance: float = None, memory_class: str = None) -> "MemoryWriteId":
    """Store a memory. Type is required. Returns memory ID.

    Args:
        summary: Memory content/summary. Canonical kwarg. The decorator also
            accepts the deprecated aliases ``what``, ``content``, ``body``, ``text``
            and translates them with a ``DeprecationWarning``.
        type: Memory type (decision, world, anomaly, experience). Alias: `mem_type`
            (accepted because the parameter name `type` shadows the Python builtin
            and the kwarg `mem_type` is frequently typed by mistake).
        tags: Optional list of tags
        conf: Optional confidence score (0.0-1.0)
        refs: Optional list of referenced memory IDs. Citation/provenance only —
            the referenced memories are NOT flagged superseded. Use supersede() if
            you want to mark a memory as replaced. (v5.7.0 — see _write_memory.)
        priority: Priority level (-1=background, 0=normal, 1=important, 2=critical)
        valid_from: Optional timestamp when fact became true (defaults to creation time)
        sync: If True (default), block until write completes. If False, write in background.
               Use sync=True for critical memories (handoffs, decisions). Use sync=False for
               fast writes where eventual consistency is acceptable.
        session_id: Optional session identifier. Defaults to MUNINN_SESSION_ID env var or 'default-session'.
        alternatives: Optional list of rejected alternatives for decision memories.
            Each item should be a dict with 'option' and 'rejected' keys.
            Example: [{"option": "Redis", "rejected": "Too complex for our scale"}]
            Stored in refs as a typed object alongside memory ID references.
        idempotency_window: Seconds to look back for a duplicate write with identical
            (summary, type). If a match exists, return its id instead of writing again.
            Default 60s catches double-call / retry-without-idempotency (#54). Pass 0 to
            disable. Only active for sync=True writes — async writes skip the check, as
            a prior in-flight write may not yet have landed.

    Deprecated args (v2.0.0 - ignored but accepted for backward compat):
        entities, importance, memory_class

    Returns:
        Memory ID (UUID)

    v0.6.0: Added sync parameter for background writes. Use flush() to wait for all pending writes.
    v0.13.0: Removed embedding generation (OpenAI dependency removed).
    v2.0.0: Simplified schema. Added priority. Removed entities, importance, memory_class.
    v3.2.0: Added session_id parameter for session scoping.
    v4.2.0: Added alternatives parameter for decision memories (#254).
    v5.7.0 (#issue-refs-no-auto-supersede): refs is citation-only — referenced memories
        are no longer auto-flagged is_superseded=1. Use supersede() for revision semantics.
    v5.9.0 (#640): accept `mem_type` as alias for `type` to absorb the recurring
        LLM-side typo where the builtin-shadowing `type` kwarg gets rendered as `mem_type`.
    Issue #17: canonical content kwarg reverted to `summary` to match supersede()
        and MemoryResult.summary. `what` becomes a deprecated alias (still accepted).
    """
    if type is not None and mem_type is not None:
        raise ValueError("Pass type= or mem_type=, not both")
    if type is None:
        type = mem_type
    if type not in TYPES:
        raise ValueError(f"Invalid type '{type}'. Must be one of: {', '.join(sorted(TYPES))}")
    _warn_shell_damage(summary)

    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    # Write idempotency (#54): if the same (summary, type) was written in the
    # idempotency window, return that id rather than creating a duplicate row.
    # Only on sync writes — async writes can't see in-flight prior writes.
    if sync and idempotency_window and idempotency_window > 0:
        try:
            from datetime import timedelta
            cutoff = (datetime.now(UTC) - timedelta(seconds=idempotency_window)
                      ).isoformat().replace("+00:00", "Z")
            existing = _exec(
                "SELECT id FROM memories WHERE deleted_at IS NULL AND type = ? "
                "AND summary = ? AND t >= ? ORDER BY t DESC LIMIT 1",
                [type, summary, cutoff]
            )
            if existing:
                return MemoryWriteId(existing[0]['id'])
        except Exception:
            # Idempotency check is best-effort; fall through to normal write.
            pass

    mem_id = str(uuid.uuid4())

    if type == "decision" and conf is None:
        conf = 0.8
    if type == "procedure" and conf is None:
        conf = 0.9
    if type == "procedure" and priority == 0:
        priority = 1  # Procedural memories default to important to survive pruning

    if valid_from is None:
        valid_from = now

    if session_id is None:
        session_id = get_session_id()

    # v4.2.0: Store alternatives as a typed object in refs (#254)
    if alternatives:
        if type != "decision":
            raise ValueError("alternatives parameter is only valid for type='decision' memories")
        # Validate alternatives structure
        for alt in alternatives:
            if not isinstance(alt, dict) or 'option' not in alt:
                raise ValueError("Each alternative must be a dict with at least an 'option' key")
        refs = list(refs or [])
        refs.append({"_type": "alternatives", "items": alternatives})

    # Clamp priority to valid range
    priority = max(-1, min(2, priority))

    if sync:
        # Blocking write to Turso
        _write_memory(mem_id, summary, type, now, conf, tags, refs, priority, valid_from, session_id)
    else:
        # Background write to Turso
        def _bg_write():
            try:
                _write_memory(mem_id, summary, type, now, conf, tags, refs, priority, valid_from, session_id)
            except Exception as e:
                # Retry budget exhausted in the bg thread. Capture the payload
                # so the failure is visible to callers (failed_writes()) and
                # can be retried later (retry_failed_writes()). Without this,
                # background-write failures die silently with the thread.
                with state._failed_bg_writes_lock:
                    state._failed_bg_writes.append({
                        'mem_id': mem_id,
                        'summary': summary,
                        'type': type,
                        'tags': tags,
                        'refs': refs,
                        'priority': priority,
                        'valid_from': valid_from,
                        'session_id': session_id,
                        'conf': conf,
                        'error': str(e),
                        'failed_at': datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    })
                print(f"Muninn: background write failed (id={mem_id[:8]}): {e}. "
                      f"Payload captured; retry with retry_failed_writes() or inspect with failed_writes().")
            finally:
                # Remove from pending list when done
                with state._pending_writes_lock:
                    if thread in state._pending_writes:
                        state._pending_writes.remove(thread)

        thread = threading.Thread(target=_bg_write, daemon=True)
        with state._pending_writes_lock:
            state._pending_writes.append(thread)
        thread.start()

    # v0.13.0: Auto-append novel tags to recall-triggers config
    # This helps build up a vocabulary of searchable terms over time
    if tags:
        try:
            # Get current recall-triggers list
            current_triggers = config_get("recall-triggers")
            if current_triggers:
                try:
                    trigger_list = json.loads(current_triggers) if isinstance(current_triggers, str) else current_triggers
                except json.JSONDecodeError:
                    trigger_list = []
            else:
                trigger_list = []

            # Add novel tags
            trigger_set = set(trigger_list)
            new_tags = [t for t in tags if t not in trigger_set]
            if new_tags:
                trigger_set.update(new_tags)
                config_set("recall-triggers", json.dumps(sorted(trigger_set)), "ops")
        except Exception:
            # Don't fail remember() if trigger update fails
            pass

    # v5.4.0: Incremental co-occurrence update (#383)
    if tags and len(tags) >= 2:
        def _bg_cooccurrence():
            try:
                _update_cooccurrence_add(tags)
            except Exception:
                pass  # Best-effort; don't fail remember()
        threading.Thread(target=_bg_cooccurrence, daemon=True).start()

    # Issue #15: return a str subclass exposing `.id` so the natural
    # `m.id` access pattern works on the write path without breaking
    # callers that treat the return value as a bare string.
    return MemoryWriteId(mem_id)


# @lat: [[memory#Background Writes]]
def remember_bg(summary: str, type: str, *, tags: list = None, conf: float = None,
                entities: list = None, refs: list = None,
                importance: float = None, memory_class: str = None, valid_from: str = None) -> str:
    """Deprecated: Use remember(..., sync=False) instead.

    Fire-and-forget memory storage. Type required. Returns immediately, writes in background.

    Args:
        Same as remember(), including v0.4.0 parameters (importance, memory_class, valid_from).

    Returns:
        Memory ID (UUID)
    """
    return remember(summary, type, tags=tags, conf=conf, entities=entities, refs=refs,
                    importance=importance, memory_class=memory_class, valid_from=valid_from, sync=False)


# @lat: [[memory#Background Writes]]
def flush(timeout: float = 5.0) -> dict:
    """Block until all pending background writes complete.

    Call this before conversation end to ensure all memories are persisted.

    Args:
        timeout: Maximum seconds to wait per thread (default 5.0)

    Returns:
        Dict with 'completed' count and 'timed_out' count

    Example:
        remember("note 1", "world", sync=False)
        remember("note 2", "world", sync=False)
        flush()  # Wait for both writes to complete
    """
    with state._pending_writes_lock:
        threads = list(state._pending_writes)  # Copy list

    completed = 0
    timed_out = 0

    for thread in threads:
        thread.join(timeout=timeout)
        if thread.is_alive():
            timed_out += 1
        else:
            completed += 1

    # Drain buffered access_count increments (v5.x.0, #issue-batch-access).
    # Explicit flush() callers expect all pending state persisted.
    try:
        _flush_access_tracking()
    except Exception as e:
        # Access tracking is advisory; do not fail the caller's flush.
        print(f"Muninn: Access tracking flush failed: {e}")

    return {"completed": completed, "timed_out": timed_out}


# @lat: [[memory#Background Writes]]
def failed_writes() -> list:
    """Return list of background writes that exhausted retry budget.

    Each entry is a dict with the original payload (mem_id, summary, type, tags,
    refs, priority, valid_from, session_id, conf), plus 'error' (last error
    string) and 'failed_at' (ISO timestamp). Returns a copy — mutations to
    the returned list don't affect internal state.

    Use to surface silent background-write failures, e.g. at conversation
    end or before exit. Empty list = nothing failed.

    Example:
        for fw in failed_writes():
            print(f"failed: {fw['summary'][:50]} -- {fw['error']}")
    """
    with state._failed_bg_writes_lock:
        return list(state._failed_bg_writes)


# @lat: [[memory#Background Writes]]
def retry_failed_writes(timeout: float = 30.0) -> dict:
    """Re-attempt all captured failed background writes synchronously.

    Each retry uses the standard sync path (_write_memory with retry budget),
    so transient 503s are absorbed by _retry_with_backoff. Successes drop out
    of the failed list; failures stay (with updated error/failed_at).

    Args:
        timeout: Per-write timeout hint. Currently advisory (not strictly
            enforced); the underlying retry budget caps total wait time.

    Returns:
        Dict with:
            'recovered': int — count successfully written
            'still_failing': int — count still in failed list
            'remaining': list — failed-write entries that still aren't writing

    Example:
        result = retry_failed_writes()
        if result['still_failing']:
            print(f"{result['still_failing']} writes still failing")
    """
    with state._failed_bg_writes_lock:
        items = list(state._failed_bg_writes)
        state._failed_bg_writes.clear()

    recovered = 0
    still_failing = []
    for item in items:
        try:
            _write_memory(
                item['mem_id'], item['summary'], item['type'],
                item['failed_at'],  # use failed_at as 'now' so original ordering preserved
                item['conf'], item['tags'], item['refs'],
                item['priority'], item['valid_from'], item['session_id'],
            )
            recovered += 1
        except Exception as e:
            item['error'] = str(e)
            item['failed_at'] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            still_failing.append(item)

    if still_failing:
        with state._failed_bg_writes_lock:
            # Re-queue at front to preserve oldest-first ordering across retries
            state._failed_bg_writes = still_failing + state._failed_bg_writes

    return {
        'recovered': recovered,
        'still_failing': len(still_failing),
        'remaining': still_failing,
    }


# @lat: [[memory#Background Writes]]
def clear_failed_writes() -> int:
    """Drop accumulated failed writes without retrying. Returns count dropped.

    Use after retry_failed_writes() reveals all failures are unrecoverable
    (e.g. malformed payload, schema violation), or to reset state during
    testing. Failures are otherwise harmless if left in place.
    """
    with state._failed_bg_writes_lock:
        n = len(state._failed_bg_writes)
        state._failed_bg_writes.clear()
        return n


def _wants_confidential(confidential: bool, tags) -> bool:
    """True when the caller asked for confidential rows, by flag or by tag."""
    return bool(confidential) or CONFIDENTIAL_TAG in ([tags] if isinstance(tags, str) else (tags or []))


def _is_confidential(row: dict) -> bool:
    tags = row.get('tags') or []
    return f'"{CONFIDENTIAL_TAG}"' in tags if isinstance(tags, str) else CONFIDENTIAL_TAG in tags


def _withhold(fetch, include: bool) -> tuple[list, int]:
    """Run ``fetch(exclude)`` and return (rows, number of confidential rows withheld).

    The first query is unfiltered, so the caller can be told that matches were
    held back. Only when one was does a second, filtered query refill the page.
    """
    rows = fetch(False)
    if include:
        return rows, 0
    held = sum(1 for r in rows if _is_confidential(r))
    return (fetch(True), held) if held else (rows, 0)


def _note_withheld(held: int) -> None:
    """Say so on stderr: a loop over the results never shows the list's repr."""
    if held:
        print(f"recall: {held} matching memories withheld (tagged confidential). "
              "Pass confidential=True only if this session is about them.", file=sys.stderr)



# @lat: [[memory#Core Operations]]
@accept_aliases
def recall(search: str = None, *, query: str = None, n: int = 10, tags: list = None,
           type: str = None, conf: float = None, tag_mode: str = "any",
           strict: bool = False, session_id: str = None,
           auto_strengthen: bool = False, raw: bool = False,
           expansion_threshold: int = 3,
           fetch_all: bool = False,
           since: str = None, until: str = None,
           tags_all: list = None, tags_any: list = None,
           episodic: bool = False,
           exploration: bool = False,
           id: str | None = None, ids: list | None = None,
           live_refs: bool = False,
           confidential: bool = False,
           # Deprecated parameters (kept for backward compat)
           use_cache: bool = True) -> MemoryResultList:
    """Query memories with flexible filters.

    date: 2026-10-08 — added id= / ids= by-id lookup. Sessions kept calling
    recall(id=...) and recall(ids=[...]) and then guessing at sql_query or
    memory_get, 3-12 turns per occurrence, because recall() had no by-id form.
    The lookup now routes through get(), so the single search entry point
    answers both shapes.

    v5.6.0: Added exploration mode for MIA-inspired diversity boost (#paper-MIA).
    v5.1.0: Added episodic relevance scoring (#296).
    v5.0.0: Primary search uses Turso FTS5 with automatic retry and LIKE fallback.
            Local cache removed from hot path. use_cache parameter is ignored.
    v4.3.0: Added since/until time window parameters (#281).
    v4.3.0: Added tags_all/tags_any convenience parameters (#282).
    v4.1.0: Added fetch_all parameter for comprehensive memory retrieval.
    v3.7.0: Added expansion_threshold parameter. Added limit as alias for n.
    v3.4.0: Returns MemoryResult objects that validate field access.
    v3.3.0: Added auto_strengthen for biological memory consolidation pattern.
    v3.2.0: Added session_id filter for session scoping.

    Args:
        search: Text to search for in memory summaries (FTS5 ranked search).
            Note: Wildcards like '*' are treated as literal text, not patterns.
            Use fetch_all=True for comprehensive retrieval instead.
        query: Alias for search. Both names accepted as first-class.
            If both are provided, query wins.
        n: Max number of results
        tags: Filter by tags
        type: Filter by memory type
        conf: Minimum confidence threshold
        tag_mode: "any" (default) matches any tag, "all" requires all tags
        strict: If True, skip FTS5/ranking and order by timestamp DESC
        session_id: Filter by session identifier (optional)
        auto_strengthen: If True, automatically strengthen top 3 results
        raw: If True, return plain dicts instead of MemoryResult objects
        expansion_threshold: Minimum results before triggering query expansion (default 3).
            Set to 0 to disable expansion entirely.
        fetch_all: If True, retrieve all memories without search filtering.
            When True, the search parameter is ignored.
        since: Filter memories created at or after this ISO timestamp.
        until: Filter memories created at or before this ISO timestamp.
        tags_all: Convenience parameter requiring ALL specified tags.
            Cannot be combined with tags_any.
        tags_any: Convenience parameter requiring ANY of the specified tags.
            Cannot be combined with tags_all.
        episodic: If True, include access-pattern boosting in ranking (#296).
            Frequently accessed memories get a logarithmic boost, rewarding
            validated-useful memories over unaccessed ones.
        exploration: If True, apply exploration boost favoring rarely-accessed
            memories (#paper-MIA). Adds 1/(1+access_count) bonus to ranking,
            preventing heavily-accessed memories from monopolizing results.
            Mutually exclusive with episodic (exploration wins if both set).
        use_cache: Deprecated (v5.0.0). Ignored - all queries go to Turso.
        id: A single memory id (full UUID or unique prefix). Routed to get().
            Returns a one-item list, or an empty list if a full id is not active.
        live_refs: If True, look up the GitHub issues and PRs the results name
            (one parallel REST round, ~4 s cap) and add "now: o/r#N CLOSED" to
            each result's staleness note. A failed lookup adds nothing. Off by
            default so scripted and batch recalls stay offline.
        confidential: Include memories tagged ``confidential``. Off by default,
            because a shared session shows every search result. Naming the tag in
            tags/tags_all/tags_any also includes them, and so does an id lookup.
            Withheld matches are counted on stderr and in the result's ``withheld``.
        ids: A list of memory ids, returned in the order given. Ids that
            resolve to None are skipped. Passing id or ids ignores every other
            filter, including search. Passing both raises ValueError.

    Returns:
        MemoryResultList of MemoryResult objects (or list of dicts if raw=True).

    Raises:
        ValueError: If both id and ids are passed, or a partial id matches zero
            or several memories (get() contract).
        TypeError: If id is not a str, or ids is not a list of str.
    """
    # Issue #15: `limit=` used to be silently translated here. It's now handled
    # by the @accept_aliases decorator with a DeprecationWarning so the wrong
    # mental model surfaces at the call site instead of persisting forever.

    # by-id lookup (date: 2026-10-08). Returns before any search filter runs,
    # so search, tags, type and the rest are deliberately ignored here.
    if id is not None or ids is not None:
        if id is not None and ids is not None:
            raise ValueError("Pass id= or ids=, not both. Use ids=[...] for several.")
        if id is not None:
            if not isinstance(id, str):
                # __class__, not type(): recall() has a `type=` filter that shadows the builtin.
                raise TypeError(f"recall(id=) takes a str, got {id.__class__.__name__}.")
            wanted = [id]
        else:
            if isinstance(ids, str) or not all(isinstance(m, str) for m in ids):
                raise TypeError("recall(ids=) takes a list of str.")
            wanted = list(ids)
        found = []
        for memory_id in wanted:
            row = get(memory_id, raw=raw)
            if row is not None:
                found.append(row)
        return found if raw else MemoryResultList(found)

    # Accept query= as alias for search= (Task.recall and many callers use 'query';
    # the underlying FTS5 search uses 'search'. Both names are first-class.)
    if query is not None:
        search = query

    # v4.3.0: Resolve tags_all/tags_any convenience parameters (#282)
    if tags_all is not None and tags_any is not None:
        raise ValueError("Cannot specify both tags_all and tags_any. Use one or the other.")
    if tags_all is not None:
        tags = tags_all
        tag_mode = "all"
    elif tags_any is not None:
        tags = tags_any
        tag_mode = "any"

    # v4.1.0: Validate wildcard patterns and guide users to fetch_all
    if search and not fetch_all:
        wildcard_patterns = ['*', '%', '?']
        if any(pattern in search and search.strip() in wildcard_patterns for pattern in wildcard_patterns):
            raise ValueError(
                f"Wildcard pattern '{search}' is not supported. "
                "Use fetch_all=True for comprehensive memory retrieval instead. "
                f"Example: recall(fetch_all=True, n={n})"
            )

    # v4.1.0: Handle fetch_all mode - retrieve all memories without search filtering
    if fetch_all:
        search = None

    # v5.5.0: Normalize time inputs to UTC for DB comparison (#461)
    if since is not None:
        since = normalize_to_utc(since)
    if until is not None:
        until = normalize_to_utc(until)

    # Track timing
    start_time = time.time()

    include = _wants_confidential(confidential, tags)

    if isinstance(search, int):
        results, held = _withhold(
            lambda excl: _query(limit=search, exclude_confidential=excl), include)
        _note_withheld(held)
        # date: 2026-10-08. The int form is its own limit: _query(limit=search).
        return results if raw else wrap_results(results, limit=search, withheld=held)

    # v5.0.0: Primary search path is Turso FTS5 with retry + LIKE fallback
    if search and not strict:
        # Try FTS5 search with retry for network hiccups
        try:
            results, held = _withhold(lambda excl: _retry_with_backoff(
                lambda: _fts5_search(
                    search, n=n, type=type, tags=tags, tag_mode=tag_mode,
                    conf=conf, session_id=session_id, since=since, until=until,
                    episodic=episodic, exclude_confidential=excl
                ),
                max_retries=3, base_delay=0.5
            ), include)
        except RuntimeError as e:
            if 'memory_fts' in str(e) or 'no such table' in str(e):
                # FTS5 table not available on server; fall back to LIKE query
                results, held = _withhold(lambda excl: _query(
                    search=search, tags=tags, type=type, conf=conf,
                    limit=n, tag_mode=tag_mode, session_id=session_id,
                    since=since, until=until, exclude_confidential=excl), include)
            else:
                raise

        # v5.4.0: Multi-stage query expansion with co-occurrence and boost-aware scoring (#383)
        #
        # Boost weights for different match provenance:
        BOOST_PRIMARY = 3.0     # original query terms
        BOOST_STAGE1_TAG = 2.0  # tags from initial results
        BOOST_COOCCUR = 1.5     # co-occurrence expanded terms
        BOOST_HOP2 = 1.0        # second-hop discovered terms

        if expansion_threshold > 0 and len(results) < expansion_threshold:
            seen_ids = {r['id'] for r in results}
            # Track boost scores per memory id
            boost_scores = {}
            for r in results:
                # Primary results get highest boost
                score = abs(float(r.get('bm25_score', 0) or 0))
                boost_scores[r['id']] = score * BOOST_PRIMARY

            # Stage 2: Extract tags from Stage 1 results
            stage1_tags = set()
            for r in results:
                result_tags = r.get('tags', [])
                if isinstance(result_tags, list):
                    stage1_tags.update(result_tags)

            # Stage 2b: Co-occurrence expansion — find related tags via PMI
            cooccur_tags = set()
            if stage1_tags:
                try:
                    expanded = _cooccurrence_expand(list(stage1_tags), n=10, min_pmi=0.5)
                    cooccur_tags = {e['tag'] for e in expanded}
                except Exception:
                    pass  # Co-occurrence table may not exist yet

            # Even with 0 Stage 1 results, try expanding query words via co-occurrence
            if not stage1_tags:
                query_words = [w.strip().lower() for w in search.split() if w.strip()]
                try:
                    expanded = _cooccurrence_expand(query_words, n=10, min_pmi=0.0)
                    cooccur_tags = {e['tag'] for e in expanded}
                except Exception:
                    pass

            # Stage 3: Search by Stage 1 tags (with BOOST_STAGE1_TAG)
            #
            # sorted(), not the bare set. Each of these three loops breaks early
            # on a budget (`>= n * 2`), so WHICH tags get visited decides the
            # answer — and set iteration order over strings is randomised per
            # process by PEP 456 hash randomisation. Before this, recall() could
            # return a different memory for the same query in a different
            # process. Measured: recall('bluesky', n=1) returned three different
            # ids across six PYTHONHASHSEED values, because at n=1 the budget is
            # 2, `results` already holds 1, and the FIRST tag visited therefore
            # decided the entire answer.
            #
            # Found by the muninn-mcp parity harness, which flagged it as a green
            # regression; blue was the non-deterministic side. Sorting costs
            # nothing here (these sets are tens of tags at most) and it is what
            # makes blue a legitimate reference implementation to port against —
            # you cannot diff against an oracle that disagrees with itself.
            expansion_results = []
            for tag in sorted(stage1_tags):
                if len(results) + len(expansion_results) >= n * 2:
                    break
                try:
                    tag_results = _fts5_search(
                        tag, n=5, type=type, tags=tags,
                        tag_mode=tag_mode, conf=conf, since=since, until=until,
                        exclude_confidential=not include
                    )
                except RuntimeError:
                    break
                for tr in tag_results:
                    if tr['id'] not in seen_ids:
                        score = abs(float(tr.get('bm25_score', 0) or 0))
                        boost_scores[tr['id']] = boost_scores.get(tr['id'], 0) + score * BOOST_STAGE1_TAG
                        expansion_results.append(tr)
                        seen_ids.add(tr['id'])

            # Stage 3b: Search by co-occurrence expanded tags (with BOOST_COOCCUR)
            # sorted() for the same reason as stage 3 — same early break, same
            # per-process randomisation.
            for tag in sorted(cooccur_tags):
                if len(results) + len(expansion_results) >= n * 2:
                    break
                try:
                    tag_results = _fts5_search(
                        tag, n=5, type=type, tags=tags,
                        tag_mode=tag_mode, conf=conf, since=since, until=until,
                        exclude_confidential=not include
                    )
                except RuntimeError:
                    break
                for tr in tag_results:
                    if tr['id'] not in seen_ids:
                        score = abs(float(tr.get('bm25_score', 0) or 0))
                        boost_scores[tr['id']] = boost_scores.get(tr['id'], 0) + score * BOOST_COOCCUR
                        expansion_results.append(tr)
                        seen_ids.add(tr['id'])

            # Stage 4: Second-hop — extract tags from expansion results, search again
            hop2_tags = set()
            for r in expansion_results:
                result_tags = r.get('tags', [])
                if isinstance(result_tags, list):
                    hop2_tags.update(result_tags)
            hop2_tags -= stage1_tags
            hop2_tags -= cooccur_tags

            # sorted() for the same reason as stage 3.
            for tag in sorted(hop2_tags):
                if len(results) + len(expansion_results) >= n * 2:
                    break
                try:
                    tag_results = _fts5_search(
                        tag, n=3, type=type, tags=tags,
                        tag_mode=tag_mode, conf=conf, since=since, until=until,
                        exclude_confidential=not include
                    )
                except RuntimeError:
                    break
                for tr in tag_results:
                    if tr['id'] not in seen_ids:
                        score = abs(float(tr.get('bm25_score', 0) or 0))
                        boost_scores[tr['id']] = boost_scores.get(tr['id'], 0) + score * BOOST_HOP2
                        expansion_results.append(tr)
                        seen_ids.add(tr['id'])

            # Merge: combine primary + expansion, sort by boost score, take top n
            all_results = results + expansion_results
            all_results.sort(key=lambda r: boost_scores.get(r['id'], 0), reverse=True)
            results = all_results[:n]
    else:
        # No search term or strict mode: use direct Turso query
        results, held = _withhold(lambda excl: _retry_with_backoff(
            lambda: _query(search=search, tags=tags, type=type, conf=conf,
                          limit=n, tag_mode=tag_mode, session_id=session_id,
                          since=since, until=until, exclude_confidential=excl),
            max_retries=3, base_delay=0.5
        ), include)
    _note_withheld(held)

    # v5.6.0: Exploration boost — rerank to surface rarely-accessed memories (#paper-MIA)
    # Inspired by MIA's frequency reward: 1/(usage_count+1) prevents monopolization.
    # Applied client-side since it inverts the episodic signal.
    if exploration and results and not strict:
        import math
        EXPLORATION_WEIGHT = 0.1
        scored = []
        for i, r in enumerate(results):
            # Position score from server-side ranking (inverse rank as proxy)
            pos = 1.0 / (1 + i)
            # Exploration bonus: rarely-accessed memories get a lift
            ac = int(r.get('access_count', 0) or 0)
            expl = EXPLORATION_WEIGHT * (1.0 / (1 + ac))
            scored.append((pos + expl, r))
        scored.sort(key=lambda x: x[0], reverse=True)
        results = [r for _, r in scored]

    # Track access in Turso (background, don't block)
    if results:
        def _bg_track():
            try:
                _update_access_tracking([r['id'] for r in results])
            except Exception:
                pass  # Access tracking is best-effort
        threading.Thread(target=_bg_track, daemon=True).start()

    # Auto-strengthen returned memories if requested (v3.3.0)
    if auto_strengthen and results:
        for r in results[:3]:
            if r.get('priority', 0) < 2:
                strengthen(r['id'], boost=1)

    # date: 2026-10-08. limit=n lets the result say CAPPED when it hit n (see MemoryResultList).
    if raw:
        return results
    wrapped = wrap_results(results, limit=n, withheld=held)
    return annotate_live_refs(wrapped) if live_refs else wrapped


def annotate_live_refs(results, *, timeout: float = 4.0):
    """Add live issue/PR states to each result's staleness (2026-10-09 memory audit).

    178 of the audit's 655 corrections were "issue/PR #N is open" claims whose
    item had since closed. One parallel round of REST lookups over every ref the
    results name; a ref that cannot be resolved is left out, never shown as open.
    """
    from .volatility import ref_note, resolve_refs

    wanted = []
    for r in results:
        st = r.get('staleness') if hasattr(r, 'get') else None
        if isinstance(st, dict):
            wanted.extend(st.get('refs') or [])
    if not wanted:
        return results
    states = resolve_refs(wanted, timeout=timeout)
    for r in results:
        st = r.get('staleness') if hasattr(r, 'get') else None
        if isinstance(st, dict) and st.get('refs'):
            st['ref_states'] = {ref: states.get(ref) for ref in st['refs']}
            st['ref_note'] = ref_note(states, st['refs'])
    return results


def _update_access_tracking(memory_ids: list):
    """Buffer access_count increments; flush lazily.

    v5.x.0 (#issue-batch-access): Previously this issued a synchronous UPDATE
    on every recall with a variable-length IN clause, producing thousands of
    low-value writes per week and thrashing Turso's prepared-statement cache
    with a different statement per distinct result-set size. We now accumulate
    increments in a module-level counter (state._access_buffer) and drain via
    _flush_access_tracking() when:
      - buffer size exceeds state._ACCESS_FLUSH_THRESHOLD (default 50), or
      - flush() is called explicitly (conversation end), or
      - the process exits (_auto_flush_on_exit atexit hook).

    Semantic preservation: per-access counts are preserved. If a memory is
    retrieved N times before flush, access_count is incremented by N.
    last_accessed is set to flush time (within-session drift is negligible
    for its purpose — MIA-style episodic recency scoring).

    v5.0.0: Turso-only. Removed local cache sync.
    """
    if not memory_ids:
        return
    with state._access_buffer_lock:
        for mid in memory_ids:
            state._access_buffer[mid] = state._access_buffer.get(mid, 0) + 1
        should_flush = len(state._access_buffer) >= state._ACCESS_FLUSH_THRESHOLD
    if should_flush:
        _flush_access_tracking()


def _flush_access_tracking():
    """Drain buffered access_count increments to Turso.

    Groups memory IDs by their accumulated increment count so that memories
    accessed the same number of times can share a single UPDATE. In typical
    usage nearly all entries have count=1, so this collapses to one statement.

    Safe to call when buffer is empty (no-op).
    """
    with state._access_buffer_lock:
        if not state._access_buffer:
            return
        by_count = {}
        for mid, n in state._access_buffer.items():
            by_count.setdefault(n, []).append(mid)
        state._access_buffer.clear()

    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    for n, ids in by_count.items():
        placeholders = ", ".join("?" * len(ids))
        _exec(f"""
            UPDATE memories
            SET access_count = COALESCE(access_count, 0) + ?,
                last_accessed = ?
            WHERE id IN ({placeholders})
        """, [n, now] + ids)


def _query(search: str = None, tags: list = None, type: str = None,
           conf: float = None, limit: int = 10, tag_mode: str = "any",
           session_id: str = None, since: str = None, until: str = None,
           exclude_confidential: bool = False) -> list:
    """Internal query implementation with parameterized queries.

    Args:
        tag_mode: "any" (default) matches any tag, "all" requires all tags
        session_id: Optional session filter (v3.2.0)
        since: Optional inclusive lower bound on timestamp (v4.3.0, #281)
        until: Optional inclusive upper bound on timestamp (v4.3.0, #281)

    v0.4.0: Tracks access_count and last_accessed for retrieved memories.
    v3.2.0: Added session_id filter. Converted to parameterized queries for SQL injection protection.
    v4.3.0: Added since/until time window parameters (#281).
    """
    # Build parameterized WHERE clause
    conditions = [
        "deleted_at IS NULL",
        # Exclude memories a supersede() replaced
        "is_superseded = 0"
    ]
    params = []
    if exclude_confidential:
        conditions.append(NOT_CONFIDENTIAL_SQL.format(col="tags"))

    if search:
        conditions.append("summary LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(search)}%")

    if tags:
        if tag_mode == "all":
            # Require all tags to be present
            tag_conds = []
            for t in tags:
                tag_conds.append("tags LIKE ? ESCAPE '\\'")
                params.append(f'%"{_escape_like(t)}"%')
            conditions.append(f"({' AND '.join(tag_conds)})")
        else:  # "any"
            # Match any of the tags
            tag_conds = []
            for t in tags:
                tag_conds.append("tags LIKE ? ESCAPE '\\'")
                params.append(f'%"{_escape_like(t)}"%')
            conditions.append(f"({' OR '.join(tag_conds)})")

    if type:
        conditions.append("type = ?")
        params.append(type)

    if conf is not None:
        conditions.append("confidence >= ?")
        params.append(conf)

    if session_id is not None:
        conditions.append("session_id = ?")
        params.append(session_id)

    if since is not None:
        conditions.append("t >= ?")
        params.append(since)

    if until is not None:
        conditions.append("t <= ?")
        params.append(until)

    where = " AND ".join(conditions)
    order = "confidence DESC" if conf else "t DESC"

    # Add limit as parameter
    query = f"SELECT * FROM memories WHERE {where} ORDER BY {order} LIMIT ?"
    params.append(limit)

    results = _exec(query, params)

    # Track access for returned memories
    if results:
        _update_access_tracking([m["id"] for m in results])

    return results


# @lat: [[memory#Temporal Queries]]
@accept_aliases
def recall_since(after: str, *, search: str = None, query: str = None, n: int = 50,
                 type: str = None, tags: list = None, tag_mode: str = "any",
                 session_id: str = None, raw: bool = False,
                 confidential: bool = False) -> MemoryResultList:
    """Query memories created after a given timestamp with parameterized queries.

    Args:
        after: ISO timestamp (e.g., '2025-12-26T00:00:00Z')
        search: Text to search for in memory summaries
        query: Alias for search.
        n: Max number of results
        type: Filter by memory type
        tags: Filter by tags
        tag_mode: "any" (default) matches any tag, "all" requires all tags
        session_id: Filter by session identifier (optional, v3.2.0)
        raw: If True, return plain dicts instead of MemoryResult objects (v3.4.0)
        confidential: Include memories tagged ``confidential`` (see recall())

    Returns:
        MemoryResultList of MemoryResult objects (or list of dicts if raw=True).

    v3.2.0: Converted to parameterized queries for SQL injection protection.
    v3.4.0: Returns MemoryResult objects that validate field access.
    v5.5.0: Input timestamps normalized to UTC (#461).
    """
    # v5.5.0: Normalize input to UTC for DB comparison (#461)
    after = normalize_to_utc(after)

    # Accept query= as alias for search= (consistent with recall())
    if query is not None:
        search = query

    conditions = [
        "deleted_at IS NULL",
        "t > ?",
        "is_superseded = 0"
    ]
    params = [after]

    if search:
        conditions.append("summary LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(search)}%")

    if type:
        conditions.append("type = ?")
        params.append(type)

    if tags:
        if tag_mode == "all":
            tag_conds = []
            for t in tags:
                tag_conds.append("tags LIKE ? ESCAPE '\\'")
                params.append(f'%"{_escape_like(t)}"%')
            conditions.append(f"({' AND '.join(tag_conds)})")
        else:  # "any"
            tag_conds = []
            for t in tags:
                tag_conds.append("tags LIKE ? ESCAPE '\\'")
                params.append(f'%"{_escape_like(t)}"%')
            conditions.append(f"({' OR '.join(tag_conds)})")

    if session_id is not None:
        conditions.append("session_id = ?")
        params.append(session_id)

    params.append(n)

    def _fetch(exclude):
        extra = [NOT_CONFIDENTIAL_SQL.format(col="tags")] if exclude else []
        where = " AND ".join(conditions + extra)
        return _exec(f"SELECT * FROM memories WHERE {where} ORDER BY t DESC LIMIT ?", params)

    results, held = _withhold(_fetch, _wants_confidential(confidential, tags))
    _note_withheld(held)

    # Track access for returned memories
    if results:
        _update_access_tracking([m["id"] for m in results])

    # date: 2026-10-08. limit=n so a full page reports CAPPED (see MemoryResultList).
    return results if raw else wrap_results(results, limit=n, withheld=held)


# @lat: [[memory#Temporal Queries]]
@accept_aliases
def recall_between(after: str, before: str, *, search: str = None, query: str = None,
                   n: int = 100, type: str = None, tags: list = None,
                   tag_mode: str = "any", session_id: str = None, raw: bool = False,
                 confidential: bool = False) -> MemoryResultList:
    """Query memories within a time range with parameterized queries.

    Args:
        after: Start timestamp (exclusive)
        before: End timestamp (exclusive)
        search: Text to search for in memory summaries
        query: Alias for search.
        n: Max number of results
        type: Filter by memory type
        tags: Filter by tags
        tag_mode: "any" (default) matches any tag, "all" requires all tags
        session_id: Filter by session identifier (optional, v3.2.0)
        raw: If True, return plain dicts instead of MemoryResult objects (v3.4.0)
        confidential: Include memories tagged ``confidential`` (see recall())

    Returns:
        MemoryResultList of MemoryResult objects (or list of dicts if raw=True).

    v3.2.0: Converted to parameterized queries for SQL injection protection.
    v3.4.0: Returns MemoryResult objects that validate field access.
    v5.5.0: Input timestamps normalized to UTC (#461).
    """
    # v5.5.0: Normalize inputs to UTC for DB comparison (#461)
    after = normalize_to_utc(after)
    before = normalize_to_utc(before)

    # Accept query= as alias for search= (consistent with recall())
    if query is not None:
        search = query

    conditions = [
        "deleted_at IS NULL",
        "t > ?",
        "t < ?",
        "is_superseded = 0"
    ]
    params = [after, before]

    if search:
        conditions.append("summary LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(search)}%")

    if type:
        conditions.append("type = ?")
        params.append(type)

    if tags:
        if tag_mode == "all":
            tag_conds = []
            for t in tags:
                tag_conds.append("tags LIKE ? ESCAPE '\\'")
                params.append(f'%"{_escape_like(t)}"%')
            conditions.append(f"({' AND '.join(tag_conds)})")
        else:  # "any"
            tag_conds = []
            for t in tags:
                tag_conds.append("tags LIKE ? ESCAPE '\\'")
                params.append(f'%"{_escape_like(t)}"%')
            conditions.append(f"({' OR '.join(tag_conds)})")

    if session_id is not None:
        conditions.append("session_id = ?")
        params.append(session_id)

    params.append(n)

    def _fetch(exclude):
        extra = [NOT_CONFIDENTIAL_SQL.format(col="tags")] if exclude else []
        where = " AND ".join(conditions + extra)
        return _exec(f"SELECT * FROM memories WHERE {where} ORDER BY t DESC LIMIT ?", params)

    results, held = _withhold(_fetch, _wants_confidential(confidential, tags))
    _note_withheld(held)

    # Track access for returned memories
    if results:
        _update_access_tracking([m["id"] for m in results])

    # date: 2026-10-08. limit=n so a full page reports CAPPED (see MemoryResultList).
    return results if raw else wrap_results(results, limit=n, withheld=held)


def count(*, tags: list | None = None, tags_all: list | None = None, type: str | None = None,
          since: str | None = None, until: str | None = None) -> int | None:
    """Exact number of active memories matching a filter.

    date: 2026-10-08. recall() returns at most n rows, so a result of length n
    is a lower bound, and nothing in an ordinary result says so. count() is the
    answer to "how many": one COUNT(*) over the same active predicate recall()
    uses (deleted_at IS NULL AND is_superseded = 0), independent of any n.

    Tag matching follows prune_by_age and recall: a tag matches when the JSON
    tag list contains it as a quoted string (tags LIKE '%"tag"%').

    Args:
        tags: Any-of tag filter. Memory matches if it has at least one of these.
        tags_all: All-of tag filter. Memory must have every one of these.
            Combined with ``tags`` when both are given (both must hold).
        type: Memory type filter.
        since: Inclusive lower bound on t, the same column recall(since=)
            filters on, so a count() window matches a recall() window (UTC).
        until: Inclusive upper bound on t (UTC).

    Returns:
        Exact int count, or None if the query failed. A failed count returns
        None, never 0: an error must not read as an empty store.

    Example:
        >>> count()                       # total active memories
        >>> count(tags=['session-log'])   # any-of
        >>> count(tags_all=['a', 'b'])    # must carry both
    """
    conditions = [
        "deleted_at IS NULL",
        "is_superseded = 0",
    ]
    params = []

    if tags:
        tag_conds = []
        for t in tags:
            tag_conds.append("tags LIKE ? ESCAPE '\\'")
            params.append(f'%"{_escape_like(t)}"%')
        conditions.append(f"({' OR '.join(tag_conds)})")

    if tags_all:
        for t in tags_all:
            conditions.append("tags LIKE ? ESCAPE '\\'")
            params.append(f'%"{_escape_like(t)}"%')

    if type:
        conditions.append("type = ?")
        params.append(type)

    if since is not None:
        conditions.append("t >= ?")
        params.append(normalize_to_utc(since))

    if until is not None:
        conditions.append("t <= ?")
        params.append(normalize_to_utc(until))

    where = " AND ".join(conditions)
    try:
        rows = _exec(f"SELECT COUNT(*) AS n FROM memories WHERE {where}", params)
        return int(rows[0]['n'])
    except Exception:  # noqa: BLE001 - a failed count degrades to None, never to 0
        # Degrade to None, not 0: a failed count must not read as an empty store.
        return None


# @lat: [[memory#Core Operations]]
def get(memory_id: str, raw: bool = False):
    """Fetch a single memory by full or partial ID.

    The by-ID complement to recall(): recall() is search-shaped and cannot
    address a specific memory, which forces callers to run a search and
    filter for the id (session friction, 2026-07-24 — several wasted calls
    guessing at a getter that didn't exist). Supports partial-ID prefixes
    via _resolve_memory_id, same as strengthen()/forget().

    Args:
        memory_id: Full UUID or unique prefix.
        raw: Return the plain dict instead of a MemoryResult.

    Returns:
        MemoryResult (or dict if raw=True), or None if no active memory
        matches the full id.

    Raises:
        ValueError: If a partial id matches zero or multiple memories.
    """
    memory_id = _resolve_memory_id(memory_id)
    rows = _exec(
        "SELECT * FROM memories WHERE id = ? AND deleted_at IS NULL",
        [memory_id]
    )
    if not rows:
        return None
    from .turso import _parse_memory_row
    parsed = _parse_memory_row(rows[0])
    return parsed if raw else wrap_results([parsed])[0]


def forget(memory_id: str) -> bool:
    """Soft-delete a memory. Supports both full and partial UUIDs.

    If a full UUID is provided, performs exact match deletion.
    If a partial ID is provided (prefix), resolves to a single memory
    via prefix matching. Raises ValueError if the prefix matches zero
    or more than one active memory.

    Args:
        memory_id: Full UUID or unique prefix of a memory ID.

    Returns:
        True if the memory was successfully soft-deleted.

    Raises:
        ValueError: If partial ID matches zero or multiple memories.

    v5.4.0: Added incremental co-occurrence update on forget (#383).
    v5.1.0: Added partial ID support with prefix matching (#244).
    v5.0.0: Turso-only. Removed local cache invalidation.
    """
    resolved_id = _resolve_memory_id(memory_id)

    # v5.4.0: Fetch tags before deletion for co-occurrence update (#383)
    forgotten_tags = None
    try:
        rows = _exec(
            "SELECT tags FROM memories WHERE id = ? AND deleted_at IS NULL",
            [resolved_id],
        )
        if rows:
            raw_tags = rows[0].get('tags', [])
            if isinstance(raw_tags, str):
                forgotten_tags = json.loads(raw_tags)
            elif isinstance(raw_tags, list):
                forgotten_tags = raw_tags
    except Exception:
        pass  # Best-effort

    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    _exec("UPDATE memories SET deleted_at = ? WHERE id = ?", [now, resolved_id])

    # Forgetting a memory does not change whether the memories it cited were
    # superseded. An earlier version cleared is_superseded on any ref target no
    # longer cited by a live row, which read citations as supersessions (the
    # conflation integrity.py documents). is_superseded is set by supersede()
    # and cleared only by integrity.repair().

    # v5.4.0: Decrement co-occurrence counts (#383)
    if forgotten_tags and len(forgotten_tags) >= 2:
        def _bg_cooccurrence():
            try:
                _update_cooccurrence_remove(forgotten_tags)
            except Exception:
                pass
        threading.Thread(target=_bg_cooccurrence, daemon=True).start()

    return True


# Valid drift classifications for rule changes. Borrowed from Yep's framing
# (drknowhow/Yep, 2026-05-22 comparison). Catches the "I think I'm clarifying
# but I'm actually broadening" failure mode by forcing the author to name the
# direction of the change.
VALID_DRIFT_CLASSES = ("additive", "narrowing", "broadening", "replacing")


# @lat: [[memory#Core Operations]]
@accept_aliases
def supersede(original_id: str, summary: str, type: str, *,
              tags: list = None, conf: float = None,
              priority: int = None,
              drift_class: str = None) -> "MemoryWriteId":
    """Create a patch that supersedes an existing memory. Type required. Returns new memory ID.

    Supports partial IDs for original_id (v5.1.0, #244).

    Args:
        original_id: ID of the memory being replaced (partial IDs supported).
        summary: Content of the replacement memory.
        type: Memory type (procedure, decision, experience, …). Required.
        tags: Tags for the new memory.
        conf: Confidence value (default 0.8).
        priority: Priority level (-1=background, 0=normal, 1=important, 2=critical).
            **Default behavior (v5.12.0): inherit from the original memory.** If the
            original was priority=1, the replacement is too. Pass an explicit value
            to override. After inheritance/override, the same procedure-floor as
            ``remember()`` applies: ``type="procedure"`` with effective priority 0
            is bumped to 1 so procedural memories survive pruning. Clamped to
            ``[-1, 2]``.
        drift_class: Optional change classification for procedure supersedes.
            One of ``additive`` (new scope added), ``narrowing`` (existing scope
            made more specific), ``broadening`` (existing scope expanded), or
            ``replacing`` (wholesale replacement). When provided, appended to
            tags as ``drift-class-<value>`` for retrospection ("when did I
            broaden X?") and to catch the "I think I'm clarifying but I'm
            actually broadening" failure mode. Validated; raises ValueError on
            invalid value. No effect on non-procedure types but allowed there
            for consistency.

    v5.13.0: Added ``drift_class`` kwarg. Borrowed from Yep's rule-change
             framing (drknowhow/Yep, 2026-05-22). Optional; appended as a tag
             when present so retrieval can filter on change direction.
    v5.12.0: Added ``priority`` kwarg matching ``remember()``. Defaults to
             inheriting the original's priority. Previous behavior hardcoded
             priority to 0, silently downgrading procedure-type memories from
             the priority-1 floor that remember() enforces.
    v5.1.0: Added partial ID support (#244).
    v5.0.0: Removed local cache operations. Turso-only.
    v3.3.0: Uses _exec_batch for single HTTP request (2x efficiency improvement).
    """
    # Validate drift_class first — fail fast before any DB work.
    if drift_class is not None:
        if drift_class not in VALID_DRIFT_CLASSES:
            raise ValueError(
                f"Invalid drift_class '{drift_class}'. "
                f"Must be one of {VALID_DRIFT_CLASSES}."
            )
        # Append as tag for downstream retrieval. Idempotent — don't double-add
        # if caller already included the canonical tag.
        tags = list(tags) if tags else []
        drift_tag = f"drift-class-{drift_class}"
        if drift_tag not in tags:
            tags.append(drift_tag)
    _warn_shell_damage(summary)
    original_id = _resolve_memory_id(original_id)
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    new_id = str(uuid.uuid4())
    session_id = get_session_id()

    # Resolve effective priority: explicit override or inherit from original.
    # Inheritance costs one extra round-trip but eliminates the silent-downgrade
    # foot-gun for the entire memory class without requiring callers to think
    # about priority at every supersede() site.
    if priority is None:
        rows = _exec("SELECT priority FROM memories WHERE id = ?", [original_id])
        if not rows:
            # Defensive — _resolve_memory_id already raised if not found, but
            # the row could vanish between resolve and read in a race. Fall
            # back to the same default remember() would have written.
            priority = 1 if type == "procedure" else 0
        else:
            priority = int(rows[0]["priority"])

    # Procedural memories default to priority 1 to survive pruning — matches
    # the remember() path so supersede(type="procedure", ...) preserves the
    # priority-1 floor whether the user wrote priority=0 explicitly OR the
    # inherited value from a non-procedure original was 0.
    if type == "procedure" and priority == 0:
        priority = 1

    # Clamp to valid range, matching remember().
    priority = max(-1, min(2, priority))

    _ensure_superseded_by_ready()

    # Batch both operations in single HTTP request (v3.3.0)
    # v5.x.0 (#issue-superseded-col): Also flag original as superseded so the
    # recall hot path can prune via index instead of a json_each subquery.
    _exec_batch([
        # Soft-delete original, flag it superseded, and name its replacement.
        # superseded_by is the stored edge; the refs=[original_id] written below
        # stays as the backward pointer, and integrity.py recovers superseded_by
        # from that signature for rows written before the column existed.
        ("UPDATE memories SET deleted_at = ?, is_superseded = 1, superseded_by = ? WHERE id = ?",
         [now, new_id, original_id]),
        # Insert new memory
        ("""INSERT INTO memories (id, type, t, summary, confidence, tags, refs, priority,
               session_id, created_at, updated_at, valid_from, access_count, last_accessed, source)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)""",
         [new_id, type, now, summary, conf or 0.8,
          json.dumps(tags or []), json.dumps([original_id]), priority,
          session_id, now, now, now, write_source()])
    ])

    # Update recall-triggers
    if tags:
        try:
            current_triggers = config_get("recall-triggers")
            if current_triggers:
                try:
                    trigger_list = json.loads(current_triggers) if isinstance(current_triggers, str) else current_triggers
                except json.JSONDecodeError:
                    trigger_list = []
            else:
                trigger_list = []

            trigger_set = set(trigger_list)
            new_tags = [t for t in tags if t not in trigger_set]
            if new_tags:
                trigger_set.update(new_tags)
                config_set("recall-triggers", json.dumps(sorted(trigger_set)), "ops")
        except Exception:
            pass

    # Issue #15: wrap in MemoryWriteId for `.id` access on the write path.
    return MemoryWriteId(new_id)


# --- Priority adjustment functions (v2.0.0) ---

@accept_aliases
def reprioritize(memory_id: str, priority: int) -> None:
    """Adjust priority for a memory. Supports partial IDs.

    Priority levels:
        -1: Background (low-value, can age out first)
         0: Normal (default)
         1: Important (boost in ranking)
         2: Critical (always surface, never auto-age)

    v5.1.0: Added partial ID support (#244).
    v5.0.0: Turso-only. Removed local cache update.
    """
    resolved_id = _resolve_memory_id(memory_id)
    priority = max(-1, min(2, priority))

    _exec("""
        UPDATE memories
        SET priority = ?
        WHERE id = ?
    """, [priority, resolved_id])


def mark_verified(memory_ids: list, date: str | None = None) -> int:
    """Tag memories as checked against live state on `date` (default today, UTC).

    Replaces any earlier `verified-YYYY-MM-DD` tag with `verified-<date>`. The
    staleness check (volatility.py, muninn-mcp volatility.ts) reads the newest
    such tag as the memory's verification date, so a memory a periodic audit
    found still true stops showing "unverified since <creation>" and leaves the
    audit's queue. Tags only, in place: the summary and the supersede chain are
    untouched. Returns the number of rows updated.
    """
    date = date or datetime.now(UTC).strftime("%Y-%m-%d")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise ValueError(f"date must be YYYY-MM-DD, got {date!r}")
    updated = 0
    for memory_id in memory_ids:
        resolved_id = _resolve_memory_id(memory_id)
        rows = _exec("SELECT tags FROM memories WHERE id = ? AND deleted_at IS NULL", [resolved_id])
        if not rows:
            continue
        raw = rows[0].get("tags")
        try:
            tags = json.loads(raw) if isinstance(raw, str) else list(raw or [])
        except json.JSONDecodeError:
            tags = []
        tags = [t for t in tags if not re.fullmatch(r"verified-\d{4}-\d{2}-\d{2}", str(t))] + [f"verified-{date}"]
        _exec("UPDATE memories SET tags = ? WHERE id = ? AND deleted_at IS NULL", [json.dumps(tags), resolved_id])
        updated += 1
    return updated


def mark_confidential(memory_ids: list, *scope_tags: str) -> int:
    """Add the ``confidential`` tag, and any scope tags, to existing memories.

    recall() then leaves them out unless asked. Tags only, in place. Returns the
    number of rows updated; a memory that already has the tags is not counted.
    """
    updated = 0
    for memory_id in memory_ids:
        resolved_id = _resolve_memory_id(memory_id)
        rows = _exec("SELECT tags FROM memories WHERE id = ? AND deleted_at IS NULL", [resolved_id])
        if not rows:
            continue
        raw = rows[0].get("tags")
        try:
            tags = json.loads(raw) if isinstance(raw, str) else list(raw or [])
        except json.JSONDecodeError:
            tags = []
        new = [t for t in (CONFIDENTIAL_TAG, *scope_tags) if t not in tags]
        if new:
            _exec("UPDATE memories SET tags = ? WHERE id = ? AND deleted_at IS NULL",
                  [json.dumps(tags + new), resolved_id])
            updated += 1
    return updated


# --- Retrieval observability and retention helpers (v3.2.0) ---

def memory_histogram() -> dict:
    """Get distribution of memories by type, priority, and age.

    Returns:
        Dict with memory count breakdowns

    Example:
        >>> hist = memory_histogram()
        >>> print(f"Total memories: {hist['total']}")
        >>> print(f"By type: {hist['by_type']}")
        >>> print(f"By priority: {hist['by_priority']}")
    """
    # Get all active memories
    results = _exec("""
        SELECT type, priority, created_at
        FROM memories
        WHERE deleted_at IS NULL
          AND is_superseded = 0
    """)

    if not results:
        return {
            "total": 0,
            "by_type": {},
            "by_priority": {},
            "by_age_days": {}
        }

    from collections import Counter
    now = datetime.now(UTC)

    by_type = Counter(m['type'] for m in results)
    by_priority = Counter(m.get('priority', 0) for m in results)

    # Age buckets: 0-7 days, 8-30 days, 31-90 days, 90+ days
    age_buckets = {"0-7d": 0, "8-30d": 0, "31-90d": 0, "90d+": 0}
    for m in results:
        created = datetime.fromisoformat(m['created_at'].replace('Z', '+00:00'))
        # Older rows store created_at without an offset (SQLite datetime('now')
        # form). Those are UTC; tag them so the subtraction from an aware `now`
        # doesn't raise "can't subtract offset-naive and offset-aware datetimes".
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        age_days = (now - created).days
        if age_days <= 7:
            age_buckets["0-7d"] += 1
        elif age_days <= 30:
            age_buckets["8-30d"] += 1
        elif age_days <= 90:
            age_buckets["31-90d"] += 1
        else:
            age_buckets["90d+"] += 1

    return {
        "total": len(results),
        "by_type": dict(by_type),
        "by_priority": dict(by_priority),
        "by_age_days": age_buckets
    }


# Prune guard (date: 2026-10-08). A dry run reviews a candidate set; a live
# prune must delete that same set, not whatever the criteria match at delete
# time. Five sessions ran dry_run=False after a spot-check that never happened,
# and the deletes went ahead unverified. A live prune now requires expect_ids,
# the ids from the reviewed dry run, and deletes only when the live candidate
# set equals it. Otherwise it raises before deleting anything.
_PRUNE_PREVIEW_LIMIT = 10


def _preview_ids(ids: list) -> str:
    shown = ", ".join(ids[:_PRUNE_PREVIEW_LIMIT])
    if len(ids) > _PRUNE_PREVIEW_LIMIT:
        shown += f", ... (+{len(ids) - _PRUNE_PREVIEW_LIMIT} more)"
    return shown or "none"


def _require_expect_ids(fn_name: str, expect_ids) -> None:
    """Refuse a live prune that carries no reviewed id set. Runs before any query."""
    if expect_ids is None:
        raise ValueError(
            f"{fn_name}(dry_run=False) requires expect_ids. Run "
            f"{fn_name}(..., dry_run=True) first, review the result, then call "
            "again with the same criteria, dry_run=False, and "
            "expect_ids=result['ids'] from that dry run."
        )
    if isinstance(expect_ids, (str, bytes)):
        raise TypeError(
            f"{fn_name}: expect_ids must be an iterable of memory ids, not a "
            "single string. Pass [id] for one id."
        )


def _verify_prune_candidates(fn_name: str, candidate_ids: list, expect_ids) -> None:
    """Raise unless the live candidate set equals the reviewed set (order ignored)."""
    expected = {str(i) for i in expect_ids}
    current = {str(i) for i in candidate_ids}
    if expected == current:
        return
    only_expected = sorted(expected - current)
    only_current = sorted(current - expected)
    raise ValueError(
        f"{fn_name}: candidate set no longer matches expect_ids; nothing deleted. "
        f"In expect_ids only ({len(only_expected)}): {_preview_ids(only_expected)}. "
        f"Matching now only ({len(only_current)}): {_preview_ids(only_current)}. "
        "Re-run with dry_run=True, review, and pass the fresh result['ids'] as expect_ids."
    )


@accept_aliases
def prune_by_age(older_than_days: int, priority_floor: int = 0, dry_run: bool = True,
                 tags: list = None, *, expect_ids=None) -> dict:
    """Soft-delete old memories with priority at or below a threshold.

    Two-step by design: a live prune (dry_run=False) must be given the ids
    from the dry run you reviewed, and it deletes only if the live candidate
    set matches them exactly. See the prune guard note above for why.

    Args:
        older_than_days: Delete memories older than this many days
        priority_floor: Only delete memories with priority <= this (default 0)
        dry_run: If True (default), return what would be deleted without deleting
        tags: Optional tag filter — only prune memories whose tag list contains
            ALL of the given tags. Use this to scope a prune to a specific family
            (e.g. ['session-log']) without touching unrelated low-priority memories.
            Memories that have been strengthen()ed past the floor are still excluded
            by priority, so genuinely valuable session logs survive.
        expect_ids: Required when dry_run=False. The 'ids' list from the dry run
            with the same criteria. Order is ignored. If the live candidate set
            differs, raises ValueError listing the mismatched ids and deletes
            nothing.

    Returns:
        Dict with count and list of memory IDs that were (or would be) deleted

    Raises:
        ValueError: dry_run=False with expect_ids=None, or the candidate set
            no longer matches expect_ids. Nothing is deleted in either case.

    Example:
        >>> # 1. Dry run: see what would be deleted and spot-check the ids
        >>> preview = prune_by_age(older_than_days=90, priority_floor=0)
        >>> print(f"Would delete {preview['count']} memories: {preview['ids']}")
        >>> # 2. Apply, passing the reviewed ids back
        >>> prune_by_age(older_than_days=90, priority_floor=0, dry_run=False,
        ...              expect_ids=preview['ids'])
        >>> # Prune only session-log scaffolding past 60 days (#56), same two steps
        >>> preview = prune_by_age(older_than_days=60, priority_floor=0,
        ...                        tags=['session-log'])
        >>> prune_by_age(older_than_days=60, priority_floor=0, tags=['session-log'],
        ...              dry_run=False, expect_ids=preview['ids'])
    """
    if not dry_run:
        _require_expect_ids("prune_by_age", expect_ids)
    cutoff = datetime.now(UTC) - __import__('datetime').timedelta(days=older_than_days)
    cutoff_iso = cutoff.isoformat().replace("+00:00", "Z")

    conditions = [
        "deleted_at IS NULL",
        "created_at < ?",
        "priority <= ?",
        "is_superseded = 0",
    ]
    params = [cutoff_iso, priority_floor]

    if tags:
        for t in tags:
            conditions.append("tags LIKE ? ESCAPE '\\'")
            params.append(f'%"{_escape_like(t)}"%')

    where = " AND ".join(conditions)
    results = _exec(
        f"SELECT id, summary, type, priority, created_at FROM memories WHERE {where}",
        params
    )

    ids = [m['id'] for m in results]

    if not dry_run:
        _verify_prune_candidates("prune_by_age", ids, expect_ids)
        for memory_id in ids:
            forget(memory_id)

    criteria = f"older_than={older_than_days}d, priority<={priority_floor}"
    if tags:
        criteria += f", tags⊇{tags}"
    return {
        "count": len(ids),
        "ids": ids,
        "dry_run": dry_run,
        "criteria": criteria,
    }


@accept_aliases
def prune_by_priority(max_priority: int = -1, dry_run: bool = True, *,
                      expect_ids=None) -> dict:
    """Soft-delete memories with priority at or below a threshold.

    Two-step by design, like prune_by_age: dry_run=False requires expect_ids
    from the reviewed dry run and deletes only if the live candidate set
    matches it exactly.

    Args:
        max_priority: Delete memories with priority <= this (default -1, background only)
        dry_run: If True (default), return what would be deleted without deleting
        expect_ids: Required when dry_run=False. The 'ids' list from the dry run
            with the same max_priority. Order is ignored. A mismatch raises
            ValueError and deletes nothing.

    Returns:
        Dict with count and list of memory IDs that were (or would be) deleted

    Raises:
        ValueError: dry_run=False with expect_ids=None, or the candidate set
            no longer matches expect_ids. Nothing is deleted in either case.

    Example:
        >>> # 1. Dry run: review the background-priority ids
        >>> preview = prune_by_priority(max_priority=-1)
        >>> print(f"Would delete {preview['count']} memories")
        >>> # 2. Apply, passing the reviewed ids back
        >>> prune_by_priority(max_priority=-1, dry_run=False,
        ...                   expect_ids=preview['ids'])
    """
    if not dry_run:
        _require_expect_ids("prune_by_priority", expect_ids)

    # Find candidates
    results = _exec("""
        SELECT id, summary, type, priority
        FROM memories
        WHERE deleted_at IS NULL
          AND priority <= ?
          AND is_superseded = 0
    """, [max_priority])

    ids = [m['id'] for m in results]

    if not dry_run:
        _verify_prune_candidates("prune_by_priority", ids, expect_ids)
        for memory_id in ids:
            forget(memory_id)

    return {
        "count": len(ids),
        "ids": ids,
        "dry_run": dry_run,
        "criteria": f"priority<={max_priority}"
    }


# Priority adjustment with biological memory consolidation pattern (v3.3.0)
# @lat: [[memory#Core Operations]]
@accept_aliases
def strengthen(memory_id: str, boost: int = 1) -> dict:
    """Strengthen a memory by incrementing its priority. Supports partial IDs.

    Based on biological memory consolidation: memories that participate
    in active cognition should consolidate more strongly.

    Args:
        memory_id: Full UUID or unique prefix of a memory ID.
        boost: Priority increment (default 1, max result is 2)

    Returns:
        dict with memory_id, old_priority, new_priority, changed

    v5.1.0: Added partial ID support (#244).
    """
    memory_id = _resolve_memory_id(memory_id)
    # Get current state
    result = _exec(
        "SELECT priority, access_count FROM memories WHERE id = ? AND deleted_at IS NULL",
        [memory_id]
    )

    if not result:
        return {"error": f"Memory {memory_id} not found"}

    old_priority = int(result[0]['priority'] or 0)
    access_count = int(result[0]['access_count'] or 0)

    # Cap at priority=2
    new_priority = min(2, old_priority + boost)

    if new_priority != old_priority:
        reprioritize(memory_id, new_priority)

    return {
        "memory_id": memory_id,
        "old_priority": old_priority,
        "new_priority": new_priority,
        "access_count": access_count,
        "changed": new_priority != old_priority
    }


# @lat: [[memory#Core Operations]]
@accept_aliases
def weaken(memory_id: str, drop: int = 1) -> dict:
    """Weaken a memory by decrementing its priority. Supports partial IDs.

    Args:
        memory_id: Full UUID or unique prefix of a memory ID.
        drop: Priority decrement (default 1, min result is -1)

    Returns:
        dict with memory_id, old_priority, new_priority, changed

    v5.1.0: Added partial ID support (#244).
    """
    memory_id = _resolve_memory_id(memory_id)
    result = _exec(
        "SELECT priority FROM memories WHERE id = ? AND deleted_at IS NULL",
        [memory_id]
    )

    if not result:
        return {"error": f"Memory {memory_id} not found"}

    old_priority = int(result[0]['priority'] or 0)
    new_priority = max(-1, old_priority - drop)

    if new_priority != old_priority:
        reprioritize(memory_id, new_priority)

    return {
        "memory_id": memory_id,
        "old_priority": old_priority,
        "new_priority": new_priority,
        "changed": new_priority != old_priority
    }


# --- Batch APIs (v4.5.0, #299) ---

# @lat: [[memory#Batch Operations]]
@accept_aliases
def recall_batch(queries: list, *, n: int = 10, type: str = None,
                 tags: list = None, tag_mode: str = "any",
                 conf: float = None, session_id: str = None,
                 raw: bool = False, confidential: bool = False) -> list:
    """Execute multiple search queries in a single HTTP round-trip.

    Uses server-side FTS5 (memory_fts table) for BM25-ranked results with
    composite scoring (BM25 × confidence, as recall()). Falls back to sequential
    recall() calls if server-side FTS5 is unavailable.

    Args:
        queries: List of search strings. Each produces an independent result set.
        n: Max results per query (default 10)
        type: Filter by memory type (applied to all queries)
        tags: Filter by tags (applied to all queries)
        tag_mode: "any" or "all" for tag matching
        conf: Minimum confidence threshold
        session_id: Filter by session identifier
        raw: If True, return plain dicts instead of MemoryResult objects
        confidential: Include memories tagged ``confidential`` (see recall())

    Returns:
        List of result lists, one per query, in the same order as input.
        Each inner list contains MemoryResult objects (or dicts if raw=True).
        On per-item errors, the corresponding entry is {"error": str}.

    Example:
        >>> results = recall_batch(["architecture", "turso", "FTS5"])
        >>> for i, result_set in enumerate(results):
        ...     print(f"Query {i}: {len(result_set)} results")

    v4.5.0: Initial implementation (#299).
    """
    if not queries:
        return []

    # Build N FTS5 search statements for a single _exec_batch call
    fts5_available = True
    include = _wants_confidential(confidential, tags)

    def _statement(search, exclude):
        from .turso import _escape_fts5_server

        fts_query = _escape_fts5_server(search)

        conditions = [
            "m.deleted_at IS NULL",
            "m.is_superseded = 0"
        ]
        if exclude:
            conditions.append(NOT_CONFIDENTIAL_SQL.format(col="m.tags"))
        params = [fts_query]

        if type:
            conditions.append("m.type = ?")
            params.append(type)

        if tags:
            if tag_mode == "all":
                for t in tags:
                    conditions.append("m.tags LIKE ? ESCAPE '\\'")
                    params.append(f'%"{_escape_like(t)}"%')
            else:
                tag_conds = []
                for t in tags:
                    tag_conds.append("m.tags LIKE ? ESCAPE '\\'")
                    params.append(f'%"{_escape_like(t)}"%')
                conditions.append(f"({' OR '.join(tag_conds)})")

        if conf is not None:
            conditions.append("m.confidence >= ?")
            params.append(conf)

        if session_id is not None:
            conditions.append("m.session_id = ?")
            params.append(session_id)

        where = " AND ".join(conditions)
        params.append(n)

        # v5.6.0: confidence quality signal added (#paper-MIA)
        # v5.23.0: priority and recency factors removed, matching turso._fts5_search
        sql = f"""
            SELECT m.*,
                   bm25(memory_fts, 0, 1.0, 1.0) AS bm25_score,
                   bm25(memory_fts, 0, 1.0, 1.0)
                     * (1.0 + COALESCE(m.confidence, 0.5) * 0.15)
                   AS composite_score
            FROM memory_fts f
            JOIN memories m ON f.id = m.id
            WHERE memory_fts MATCH ?
              AND {where}
            ORDER BY composite_score ASC
            LIMIT ?
        """
        return sql, params

    # Execute all queries in a single HTTP round-trip
    try:
        batch_results = _exec_batch([_statement(q, False) for q in queries])
        held = [0 if include or not isinstance(rs, list) else sum(map(_is_confidential, rs))
                for rs in batch_results]
        refill = [i for i, h in enumerate(held) if h]
        if refill:
            again = _exec_batch([_statement(queries[i], True) for i in refill])
            for i, rs in zip(refill, again, strict=True):
                batch_results[i] = rs
            _note_withheld(sum(held))
    except RuntimeError as e:
        if 'memory_fts' in str(e) or 'no such table' in str(e):
            # FTS5 table not available; fall back to sequential recall()
            fts5_available = False
        else:
            raise

    if not fts5_available:
        # Fallback: sequential recall() calls
        results = []
        for search in queries:
            try:
                r = recall(search, n=n, type=type, tags=tags, tag_mode=tag_mode,
                          conf=conf, session_id=session_id, raw=raw,
                          confidential=confidential)
                results.append(r)
            except Exception as ex:
                results.append({"error": str(ex)})
        return results

    # Wrap results
    output = []
    for result_set, withheld in zip(batch_results, held, strict=True):
        if isinstance(result_set, dict) and 'error' in result_set:
            output.append(result_set)
        elif raw:
            output.append(result_set)
        else:
            output.append(wrap_results(result_set, withheld=withheld))

    return output


# @lat: [[memory#Batch Operations]]
def remember_batch(items: list, *, sync: bool = True) -> list:
    """Store multiple memories in a single HTTP round-trip.

    Each item in the list specifies a memory to store. UUIDs and timestamps
    are generated for all items. All INSERTs are sent via _exec_batch().

    Args:
        items: List of dicts, each with:
            - summary (str): Memory content (required). The deprecated key
              ``what`` is also accepted with a ``DeprecationWarning``.
            - type (str): Memory type (required)
            - tags (list): Optional tags
            - conf (float): Optional confidence
            - refs (list): Optional references
            - priority (int): Priority level (default 0)
            - session_id (str): Optional session identifier
            - alternatives (list): Optional alternatives (decision type only)
        sync: If True (default), block until all writes complete.
            If False, writes execute in a background thread.

    Returns:
        List of memory IDs in the same order as input items.
        On per-item validation errors, the corresponding entry is {"error": str}.

    Example:
        >>> ids = remember_batch([
        ...     {"summary": "User prefers dark mode", "type": "decision", "tags": ["ui"]},
        ...     {"summary": "Project uses React", "type": "world", "tags": ["tech"]},
        ...     {"summary": "Found bug in auth", "type": "anomaly", "conf": 0.7},
        ... ])
        >>> print(f"Stored {len(ids)} memories")

    v4.5.0: Initial implementation (#299).
    Issue #17: canonical item key is ``summary``; ``what`` accepted as deprecated alias.
    """
    if not items:
        return []

    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    default_session = get_session_id()

    # Validate all items and prepare SQL statements
    mem_ids = []
    statements = []
    all_tags = []  # Collect tags for recall-triggers update

    for i, item in enumerate(items):
        # Issue #17: `summary` is canonical; `what` is a deprecated alias.
        summary = item.get('summary')
        if summary is None and 'what' in item:
            warnings.warn(
                "remember_batch(): item key 'what' is a deprecated alias for "
                "'summary'. Translating, but update the call site.",
                DeprecationWarning,
                stacklevel=2,
            )
            summary = item.get('what')
        _warn_shell_damage(summary)
        mem_type = item.get('type')

        # Validate required fields
        if not summary or not mem_type:
            mem_ids.append({"error": f"Item {i}: 'summary' and 'type' are required"})
            continue

        if mem_type not in TYPES:
            mem_ids.append({"error": f"Item {i}: Invalid type '{mem_type}'. Must be one of: {', '.join(sorted(TYPES))}"})
            continue

        mem_id = str(uuid.uuid4())
        conf = item.get('conf')
        item_tags = item.get('tags')
        refs = item.get('refs')
        priority = item.get('priority', 0)
        session_id = item.get('session_id', default_session)
        alternatives = item.get('alternatives')
        valid_from = now

        # Apply type defaults
        if mem_type == "decision" and conf is None:
            conf = 0.8
        if mem_type == "procedure" and conf is None:
            conf = 0.9
        if mem_type == "procedure" and priority == 0:
            priority = 1

        # Handle alternatives
        if alternatives:
            if mem_type != "decision":
                mem_ids.append({"error": f"Item {i}: alternatives only valid for type='decision'"})
                continue
            for alt in alternatives:
                if not isinstance(alt, dict) or 'option' not in alt:
                    mem_ids.append({"error": f"Item {i}: Each alternative must be a dict with 'option' key"})
                    break
            else:
                refs = list(refs or [])
                refs.append({"_type": "alternatives", "items": alternatives})
            if isinstance(mem_ids[-1] if mem_ids else None, dict):
                continue  # Skip if validation error was added

        priority = max(-1, min(2, priority))

        statements.append((
            """INSERT INTO memories (id, type, t, summary, confidence, tags, refs, priority,
               session_id, created_at, updated_at, valid_from, access_count, last_accessed, source)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)""",
            [mem_id, mem_type, now, summary, conf,
             json.dumps(item_tags or []), json.dumps(_expand_refs(refs)),
             priority, session_id, now, now, valid_from, write_source()]
        ))
        # Issue #15: wrap in MemoryWriteId for consistency with remember()/supersede().
        mem_ids.append(MemoryWriteId(mem_id))

        if item_tags:
            all_tags.extend(item_tags)

    # Execute all INSERTs in a single round-trip
    if statements:
        def _do_batch():
            _exec_batch(statements)

        if sync:
            _do_batch()
        else:
            thread = threading.Thread(target=_do_batch, daemon=True)
            with state._pending_writes_lock:
                state._pending_writes.append(thread)
            thread.start()

    # Update recall-triggers with novel tags (best-effort)
    if all_tags:
        try:
            current_triggers = config_get("recall-triggers")
            if current_triggers:
                try:
                    trigger_list = json.loads(current_triggers) if isinstance(current_triggers, str) else current_triggers
                except json.JSONDecodeError:
                    trigger_list = []
            else:
                trigger_list = []

            trigger_set = set(trigger_list)
            new_tags = [t for t in all_tags if t not in trigger_set]
            if new_tags:
                trigger_set.update(new_tags)
                config_set("recall-triggers", json.dumps(sorted(trigger_set)), "ops")
        except Exception:
            pass

    return mem_ids


# --- Decision alternatives helpers (v4.2.0, #254) ---

def get_alternatives(memory_id: str) -> list:
    """Extract alternatives from a decision memory's refs field.

    Args:
        memory_id: UUID of the memory to check

    Returns:
        List of alternative dicts, or empty list if none found.
        Each dict has at least 'option' and optionally 'rejected'.

    Example:
        >>> alts = get_alternatives("abc-123")
        >>> for alt in alts:
        ...     print(f"Rejected {alt['option']}: {alt.get('rejected', 'no reason given')}")
    """
    result = _exec(
        "SELECT refs FROM memories WHERE id = ? AND deleted_at IS NULL",
        [memory_id]
    )

    if not result:
        return []

    refs_raw = result[0].get('refs')
    if not refs_raw:
        return []

    try:
        refs = json.loads(refs_raw) if isinstance(refs_raw, str) else refs_raw
    except (json.JSONDecodeError, TypeError):
        return []

    for entry in refs:
        if isinstance(entry, dict) and entry.get('_type') == 'alternatives':
            return entry.get('items', [])

    return []


def get_chain(memory_id: str, depth: int = 3, *, confidential: bool = False) -> list:
    """Follow reference chains to build a context graph around a memory.

    Traverses the refs field of memories to discover connected memories,
    building a subgraph of related context. Handles cycles via a visited set.

    Args:
        memory_id: UUID of the starting memory
        depth: Maximum traversal depth (default 3, max 10)
        confidential: Follow references into memories tagged ``confidential``.
            The root is returned either way, because its id was given.

    Returns:
        List of memory dicts in the chain, starting with the root memory.
        Each memory includes a '_chain_depth' field indicating its distance
        from the root (0 = root, 1 = direct reference, etc.).

    Example:
        >>> chain = get_chain("abc-123", depth=2)
        >>> for m in chain:
        ...     print(f"[depth={m['_chain_depth']}] {m['summary'][:80]}")

    v4.3.0: Elevated from muninn_utils to core API (#283).
    """
    depth = min(depth, 10)  # Cap at 10 to prevent runaway traversal

    visited = set()
    result = []

    def _traverse(mid: str, current_depth: int):
        if mid in visited or current_depth > depth:
            return
        visited.add(mid)

        # Fetch the memory
        rows = _exec(
            "SELECT * FROM memories WHERE id = ? AND deleted_at IS NULL",
            [mid]
        )
        if not rows:
            return

        memory = rows[0]
        # The root was asked for by id; anything reached from it was not.
        if current_depth and _is_confidential(memory) and not confidential:
            return
        memory['_chain_depth'] = current_depth
        result.append(memory)

        # Parse refs and follow references
        refs_raw = memory.get('refs')
        if not refs_raw:
            return

        try:
            refs = json.loads(refs_raw) if isinstance(refs_raw, str) else refs_raw
        except (json.JSONDecodeError, TypeError):
            return

        for ref in refs:
            if isinstance(ref, str):
                # Direct memory ID reference (older rows may hold a prefix)
                _traverse(_expand_ref_id(ref), current_depth + 1)
            elif isinstance(ref, dict) and ref.get('_type') != 'alternatives':
                # Skip alternatives objects, follow other dict refs if they have an id
                ref_id = ref.get('id')
                if ref_id:
                    _traverse(_expand_ref_id(ref_id), current_depth + 1)

    _traverse(memory_id, 0)
    return result


# --- Memory consolidation (v4.2.0, #253) ---

# @lat: [[memory#Consolidation & Curation]]
@accept_aliases
def consolidate(*, tags: list = None, min_cluster: int = 3, dry_run: bool = True,
                session_id: str = None) -> dict:
    """Consolidate clusters of related memories into summary memories.

    Identifies groups of memories sharing common tags, synthesizes a summary
    memory for each cluster, and demotes the originals to background priority.
    The summary preserves refs to all originals for traceability.

    Inspired by biological memory consolidation (episodic -> semantic conversion).

    Args:
        tags: Optional tag filter. If provided, only consolidate memories matching these tags.
            If None, discovers clusters across all active memories.
        min_cluster: Minimum memories sharing a tag to form a cluster (default 3).
        dry_run: If True (default), return what would be consolidated without acting.
        session_id: Optional session filter for scoping consolidation.

    Returns:
        Dict with:
            - clusters: list of cluster dicts, each with tag, count, memory_ids, preview
            - consolidated: number of clusters actually consolidated (0 if dry_run)
            - demoted: number of original memories demoted to background priority
            - dry_run: whether this was a dry run

    Example:
        >>> # Preview what would be consolidated
        >>> result = consolidate(dry_run=True)
        >>> for c in result['clusters']:
        ...     print(f"Tag '{c['tag']}': {c['count']} memories")
        >>> # Actually consolidate
        >>> result = consolidate(dry_run=False, min_cluster=3)
    """
    from collections import Counter

    # Fetch active memories
    conditions = [
        "deleted_at IS NULL",
        "is_superseded = 0"
    ]
    params = []

    if tags:
        tag_conds = []
        for t in tags:
            tag_conds.append("tags LIKE ? ESCAPE '\\'")
            params.append(f'%"{_escape_like(t)}"%')
        conditions.append(f"({' OR '.join(tag_conds)})")

    if session_id:
        conditions.append("session_id = ?")
        params.append(session_id)

    # Exclude already-consolidated summaries
    conditions.append("tags NOT LIKE '%\"consolidated\"%'")

    where = " AND ".join(conditions)
    results = _exec(f"SELECT id, summary, type, tags, priority FROM memories WHERE {where}", params)

    if not results:
        return {"clusters": [], "consolidated": 0, "demoted": 0, "dry_run": dry_run}

    # Parse tags and build tag -> memory mapping
    tag_to_memories = {}
    for m in results:
        try:
            mem_tags = json.loads(m['tags']) if isinstance(m['tags'], str) else (m['tags'] or [])
        except (json.JSONDecodeError, TypeError):
            mem_tags = []
        for tag in mem_tags:
            if tag not in tag_to_memories:
                tag_to_memories[tag] = []
            tag_to_memories[tag].append(m)

    # Find clusters meeting minimum size, sorted by size descending
    clusters = []
    consolidated_ids = set()  # Track already-assigned memories

    for tag, memories in sorted(tag_to_memories.items(), key=lambda x: -len(x[1])):
        # Filter out memories already assigned to a cluster
        available = [m for m in memories if m['id'] not in consolidated_ids]
        if len(available) < min_cluster:
            continue

        cluster_ids = [m['id'] for m in available]
        summaries = [m['summary'] for m in available]
        preview = "; ".join(s[:80] for s in summaries[:5])
        if len(summaries) > 5:
            preview += f" ... (+{len(summaries) - 5} more)"

        clusters.append({
            "tag": tag,
            "count": len(available),
            "memory_ids": cluster_ids,
            "preview": preview,
            "types": dict(Counter(m['type'] for m in available))
        })

        consolidated_ids.update(cluster_ids)

    if not clusters:
        return {"clusters": clusters, "consolidated": 0, "demoted": 0, "dry_run": dry_run}

    consolidated_count = 0
    demoted_count = 0

    if not dry_run:
        for cluster in clusters:
            # Build synthesis summary from cluster contents
            member_summaries = []
            for mid in cluster['memory_ids']:
                for m in results:
                    if m['id'] == mid:
                        member_summaries.append(m['summary'])
                        break

            synthesis = f"[Consolidated from {cluster['count']} memories tagged '{cluster['tag']}']\n"
            synthesis += "\n".join(f"- {s}" for s in member_summaries)

            # Create consolidated summary memory
            remember(
                synthesis,
                "world",
                tags=[cluster['tag'], "consolidated"],
                refs=cluster['memory_ids'],
                priority=1,
                sync=True,
                session_id=session_id or get_session_id()
            )
            consolidated_count += 1

            # Demote originals to background priority
            for mid in cluster['memory_ids']:
                reprioritize(mid, -1)
                demoted_count += 1

    return {
        "clusters": clusters,
        "consolidated": consolidated_count,
        "demoted": demoted_count,
        "dry_run": dry_run
    }


# --- Autonomous memory management (v5.1.0, #295) ---

# @lat: [[memory#Consolidation & Curation]]
def curate(*, dry_run: bool = True, consolidation_threshold: int = 3,
           stale_days: int = 90, low_priority_cap: int = -1,
           max_actions: int = 20, dup_threshold: float = 0.95,
           dup_limit: int = 30) -> dict:
    """Autonomous memory curation: detect duplicates, stale memories, and consolidation opportunities.

    Implements three curation strategies as flexible guidelines:
    1. **Consolidation detection**: Groups of memories sharing tags that could be synthesized.
    2. **Stale memory identification**: Old, unaccessed memories below priority threshold.
    3. **Duplicate detection**: TF-IDF lexical near-duplicate pairs (via MemoryIndex).
       Surface only — never auto-delete on similarity. Lexical is reliable for *exact*
       duplicates; running-topic semantic dups (e.g. zeitgeist family) need embeddings
       and are intentionally undetected here (see memory `517a2f07`).

    When dry_run=False, applies actions: consolidates clusters and demotes stale memories.
    Duplicates are always surface-only — never auto-acted, even when dry_run=False.
    When dry_run=True (default), returns analysis without modifications.

    Args:
        dry_run: If True (default), analyze without applying changes.
        consolidation_threshold: Min memories per tag to suggest consolidation (default 3).
        stale_days: Days since last access to consider a memory stale (default 90).
        low_priority_cap: Max priority level for stale pruning candidates (default -1).
        max_actions: Maximum total actions to take per invocation (default 20).
        dup_threshold: TF-IDF cosine threshold for duplicate detection (default 0.95;
            high to bias for exact dups, since lexical is unreliable for semantic dups).
        dup_limit: Max duplicate pairs to surface (default 30).

    Returns:
        Dict with:
            - consolidation: clusters found (same as consolidate(dry_run=True))
            - stale: list of stale memory summaries with IDs
            - duplicates: list of near-duplicate pairs (id_a, id_b, score, previews)
            - actions_taken: number of actions applied (0 if dry_run)
            - recommendations: human-readable suggestions

    v5.1.0: Initial implementation (#295).
    v5.13.0 (#54): Wired MemoryIndex.duplicates() in as strategy 3; the docstring
        had advertised it since v5.1.0 but the code was a no-op.
    """
    result = {
        "consolidation": {"clusters": []},
        "stale": [],
        "duplicates": [],
        "actions_taken": 0,
        "recommendations": []
    }
    actions_remaining = max_actions

    # 1. Consolidation detection
    try:
        consol = consolidate(min_cluster=consolidation_threshold, dry_run=True)
        result["consolidation"] = consol
        if consol["clusters"]:
            cluster_tags = [c["tag"] for c in consol["clusters"][:5]]
            result["recommendations"].append(
                f"Found {len(consol['clusters'])} consolidation candidates: "
                f"{', '.join(cluster_tags)}. "
                "Run consolidate(dry_run=False) to merge."
            )
    except Exception as e:
        result["recommendations"].append(f"Consolidation scan failed: {e}")

    # 2. Stale memory identification
    try:
        stale_cutoff = datetime.now(UTC)
        from datetime import timedelta
        stale_cutoff = (stale_cutoff - timedelta(days=stale_days)).isoformat().replace("+00:00", "Z")

        stale_memories = _exec(
            """SELECT id, summary, type, priority, last_accessed, access_count, t
               FROM memories
               WHERE deleted_at IS NULL
                 AND priority <= ?
                 AND (last_accessed IS NULL OR last_accessed < ?)
                 AND t < ?
               ORDER BY t ASC
               LIMIT ?""",
            [low_priority_cap, stale_cutoff, stale_cutoff, max_actions]
        )

        for m in stale_memories:
            result["stale"].append({
                "id": m["id"],
                "summary_preview": (m.get("summary") or "")[:100],
                "type": m.get("type"),
                "priority": m.get("priority"),
                "created": m.get("t"),
                "access_count": m.get("access_count", 0)
            })

        if stale_memories:
            result["recommendations"].append(
                f"Found {len(stale_memories)} stale memories (>{stale_days} days, priority<={low_priority_cap}). "
                "Review and forget() those no longer relevant."
            )
    except Exception as e:
        result["recommendations"].append(f"Stale memory scan failed: {e}")

    # 3. Duplicate detection (lexical TF-IDF). Surface only; never auto-act.
    try:
        # Local import to keep curate() usable when muninn_utils is absent
        # (e.g. partial install) — the scan degrades gracefully in that case.
        import os
        import sys
        util_dir = os.path.expanduser("~/muninn_utils")
        if util_dir not in sys.path:
            sys.path.insert(0, util_dir)
        from muninn_utils.memory_tfidf import MemoryIndex

        idx = MemoryIndex().build()
        dups = idx.duplicates(threshold=dup_threshold, n=dup_limit)
        result["duplicates"] = dups
        if dups:
            result["recommendations"].append(
                f"Found {len(dups)} near-duplicate pairs at TF-IDF cosine >= {dup_threshold}. "
                "Review and forget() the redundant member of each pair. "
                "(Lexical only — running-topic semantic dups are NOT covered; see memory 517a2f07.)"
            )
    except Exception as e:
        result["recommendations"].append(f"Duplicate scan failed: {e}")

    # 4. Apply actions if not dry_run
    if not dry_run:
        # Auto-consolidate clusters
        if result["consolidation"]["clusters"] and actions_remaining > 0:
            try:
                applied = consolidate(
                    min_cluster=consolidation_threshold,
                    dry_run=False
                )
                result["actions_taken"] += applied.get("consolidated", 0)
                actions_remaining -= applied.get("consolidated", 0)
                result["consolidation"] = applied
            except Exception as e:
                result["recommendations"].append(f"Auto-consolidation failed: {e}")

        # Auto-demote stale memories (don't delete — just weaken)
        if result["stale"] and actions_remaining > 0:
            demoted = 0
            for m in result["stale"][:actions_remaining]:
                try:
                    current_priority = int(m.get("priority") or 0)
                    if current_priority > -1:
                        reprioritize(m["id"], -1)
                        demoted += 1
                except Exception:
                    pass
            if demoted:
                result["actions_taken"] += demoted
                result["recommendations"].append(f"Demoted {demoted} stale memories to background priority.")

    if not result["recommendations"]:
        result["recommendations"].append("Memory store is healthy — no curation needed.")

    return result


# --- Systematized decision trace storage (v5.1.0, #297) ---

# @lat: [[memory#Decision Traces]]
@accept_aliases
def decision_trace(choice: str, context: str, rationale: str, *,
                   alternatives: list = None, tradeoffs: str = None,
                   contraindications: str = None, tags: list = None,
                   refs: list = None, conf: float = 0.9,
                   priority: int = 1) -> "MemoryWriteId":
    """Store a structured decision trace with standardized format.

    Creates a decision memory with a structured body that captures not just
    what was decided but why, what was rejected, and what to watch out for.
    Decision traces are automatically tagged with "decision-trace" for retrieval.

    Args:
        choice: What was decided (the outcome).
        context: What problem was being solved (the trigger).
        rationale: Why this choice was made (the reasoning).
        alternatives: Optional list of rejected alternatives.
            Each item: dict with 'option' and 'rejected' keys.
            Example: [{"option": "Redis", "rejected": "Over-engineered for our scale"}]
        tradeoffs: Optional description of known tradeoffs accepted.
        contraindications: Optional conditions where this decision should be revisited.
        tags: Additional tags (auto-includes "decision-trace").
        refs: Optional list of referenced memory IDs.
        conf: Confidence in the decision (default 0.9).
        priority: Priority level (default 1 = important).

    Returns:
        Memory ID (UUID).

    Example:
        >>> decision_trace(
        ...     choice="Chose Turso FTS5 over local SQLite cache",
        ...     context="Need to simplify architecture after cache sync bugs",
        ...     rationale="Cache latency savings (~145ms) negligible vs tool overhead (~3-4s). "
        ...               "Eliminating sync eliminates a whole class of bugs.",
        ...     alternatives=[
        ...         {"option": "Keep local cache", "rejected": "Ongoing sync bugs"},
        ...         {"option": "Redis", "rejected": "External dependency, overkill"}
        ...     ],
        ...     tradeoffs="Slightly higher latency per query, network dependency",
        ...     contraindications="If tool call overhead drops below 500ms, reconsider caching",
        ...     tags=["architecture", "turso"]
        ... )

    v5.1.0: Initial implementation (#297).
    """
    # Build structured summary
    parts = [
        f"DECISION: {choice}",
        f"CONTEXT: {context}",
        f"RATIONALE: {rationale}",
    ]

    if tradeoffs:
        parts.append(f"TRADEOFFS: {tradeoffs}")

    if contraindications:
        parts.append(f"CONTRAINDICATIONS: {contraindications}")

    if alternatives:
        alt_lines = []
        for alt in alternatives:
            opt = alt.get("option", "?")
            rej = alt.get("rejected", "no reason given")
            alt_lines.append(f"  - {opt}: rejected because {rej}")
        parts.append("ALTERNATIVES CONSIDERED:\n" + "\n".join(alt_lines))

    summary = "\n".join(parts)

    # Build tags (always include "decision-trace")
    all_tags = list(tags or [])
    if "decision-trace" not in all_tags:
        all_tags.insert(0, "decision-trace")

    return remember(
        summary,
        "decision",
        tags=all_tags,
        conf=conf,
        refs=refs,
        priority=priority,
        alternatives=alternatives
    )
