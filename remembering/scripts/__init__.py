"""Remembering - Minimal persistent memory for Claude.

v5.4.0: Enhanced retrieval with tag co-occurrence expansion and boost-aware scoring (#383).
v5.3.0: Task discipline (#332) — type-specific checklists, verification reports,
        cross-session persistence, recall_gate context manager, boot surfacing.
v5.1.0: Partial ID support (#244), autonomous curation (#295), episodic scoring (#296),
        decision traces (#297), FTS5 tag weight + preview improvements (#309).
v5.0.0: Removed local SQLite cache. All operations go through Turso FTS5.
"""

import requests
import json
import uuid
import threading
import os
import time
from datetime import datetime, UTC

# Import module state and constants
from . import state
from .state import TYPES, get_session_id, set_session_id

# Import Turso HTTP layer
from .turso import (
    _init, _retry_with_backoff,
    _exec, _exec_batch, _parse_memory_row,
    _fts5_search,  # v4.5.0: Server-side FTS5 search (#298)
    _build_cooccurrence, _cooccurrence_expand,  # v5.4.0: Tag co-occurrence (#383)
    _update_cooccurrence_add, _update_cooccurrence_remove,
)

# Import memory layer
from .memory import (
    _write_memory, _resolve_memory_id, remember, remember_bg, flush,
    failed_writes, retry_failed_writes, clear_failed_writes,
    recall, _update_access_tracking, _query,
    recall_since, recall_between,
    get,  # date: 2026-10-08 — by-id fetch; was defined in memory.py but never exported
    count,  # date: 2026-10-08 — exact COUNT(*); recall(n=) results are capped
    forget, supersede, reprioritize,
    strengthen, weaken,
    memory_histogram, prune_by_age, prune_by_priority,  # v3.2.0: retention helpers
    get_alternatives, consolidate,  # v4.2.0: decision alternatives (#254) and consolidation (#253)
    get_chain,  # v4.3.0: reference chain traversal (#283)
    recall_batch, remember_batch,  # v4.5.0: batch APIs (#299)
    curate, decision_trace,  # v5.1.0: autonomous curation (#295) and decision traces (#297)
    annotate_live_refs, mark_verified, mark_confidential,  # 2026-10-09: live issue/PR states; audit verification tags
)
from .volatility import assess as assess_staleness, resolve_refs  # 2026-10-09 memory audit

# Supersession lineage and flag repair (integrity.py)
from .integrity import successor, repair as repair_lineage

# Import result types (v3.4.0: type-safe memory results, v3.7.0: normalization)
from .result import (
    MemoryResult, MemoryResultList,
    VALID_FIELDS, COMMON_MISTAKES,
    wrap_results, _normalize_memory,
    _format_relative_age,  # issue #19: human-readable duration helper
)

# Import alias machinery (#15: holistic kwarg/return-shape fix)
from .aliases import accept_aliases, ALIASES, MemoryWriteId

# Import hints layer (v3.4.0: proactive memory surfacing)
from .hints import recall_hints

# Import config layer
from .config import (
    config_get, config_set, config_delete,
    config_set_boot_load, config_set_priority,  # v3.6.0: priority management
    config_list,
    config_fire,  # #84: boot-payload fire instrumentation
    set_rule,  # v5.13.0: drift-classified rule changes
)

# Import boot layer
from .boot import (
    profile, ops, boot,
    detect_github_access,  # v3.5.0: GitHub access detection
    github_api,  # v3.8.0: Unified GitHub API interface (#240)
    journal, journal_recent, journal_prune,
    therapy_scope, therapy_session_count, therapy_reflect, decisions_recent,
    group_by_type, group_by_tag,
    handoff_pending, handoff_complete,
    muninn_export, muninn_import,
    session_save, session_resume, sessions  # v4.3.0: session continuity (#231)
)

# Import utilities layer
from .utilities import install_utilities, UTIL_DIR

# Import task discipline layer (#332)
from .task import (
    task, Task, task_resume, incomplete_tasks,
    recall_gate, CHECKLISTS,
)

# Import spoke discovery layer (v6.0.0: hub-spoke constellation)
from .spokes import (
    spokes_list, spokes_status, spokes_add, spokes_remove,
    spokes_discover, spokes_summary,
)

# Short aliases
r = remember
q = recall
j = journal
# date: 2026-10-08 — the MCP connector's by-id tool is named memory_get; sessions
# reach for that name in the Python API too.
memory_get = get

__all__ = [
    'annotate_live_refs', 'mark_verified', 'mark_confidential', 'assess_staleness', 'resolve_refs',
    "remember", "recall", "forget", "supersede", "remember_bg", "flush",  # memories
    "get", "memory_get",  # by-id fetch (date: 2026-10-08)
    "count",  # exact count; a recall at its limit is a lower bound (date: 2026-10-08)
    "failed_writes", "retry_failed_writes", "clear_failed_writes",  # bg-write hardening (#622)
    "recall_since", "recall_between",  # date-filtered queries
    "config_get", "config_set", "config_delete", "config_list", "config_set_boot_load", "config_set_priority", "config_fire",  # config
    "set_rule",  # v5.13.0: drift-classified rule changes
    "profile", "ops", "boot", "journal", "journal_recent", "journal_prune",  # boot & journal
    "detect_github_access",  # v3.5.0: GitHub access detection
    "github_api",  # v3.8.0: Unified GitHub API interface (#240)
    "therapy_scope", "therapy_session_count", "therapy_reflect", "decisions_recent",  # therapy helpers
    "group_by_type", "group_by_tag",  # analysis helpers
    "handoff_pending", "handoff_complete",  # handoff workflow
    "muninn_export", "muninn_import",  # export/import
    "reprioritize",  # priority adjustment
    "strengthen", "weaken",  # memory consolidation (v3.3.0)
    "install_utilities", "UTIL_DIR",  # utilities
    "get_alternatives", "consolidate",  # v4.2.0: decision alternatives (#254) and consolidation (#253)
    "get_chain",  # v4.3.0: reference chain traversal (#283)
    "successor", "repair_lineage",  # supersession lineage (integrity.py)
    "recall_batch", "remember_batch",  # v4.5.0: batch APIs (#299)
    "curate", "decision_trace",  # v5.1.0: autonomous curation (#295) and decision traces (#297)
    "_resolve_memory_id",  # v5.1.0: partial ID resolution (#244)
    "get_session_id", "set_session_id",  # session management (v3.2.0)
    "session_save", "session_resume", "sessions",  # v4.3.0: session continuity (#231)
    "memory_histogram", "prune_by_age", "prune_by_priority",  # retention helpers (v3.2.0)
    # v3.4.0: Type-safe results and proactive hints
    "MemoryResult", "MemoryResultList", "VALID_FIELDS", "recall_hints",
    # #15: holistic alias/return-shape fix
    "MemoryWriteId", "ALIASES", "accept_aliases",
    "_exec",  # v3.9.0: Raw SQL execution for utilities
    "_build_cooccurrence", "_cooccurrence_expand",  # v5.4.0: Tag co-occurrence (#383)
    "r", "q", "j", "TYPES",  # aliases & constants
    # v5.2.0: Task discipline (#332)
    "task", "Task", "task_resume", "incomplete_tasks",
    "recall_gate", "CHECKLISTS",
    # v6.0.0: Hub-spoke constellation
    "spokes_list", "spokes_status", "spokes_add", "spokes_remove",
    "spokes_discover", "spokes_summary",
]
