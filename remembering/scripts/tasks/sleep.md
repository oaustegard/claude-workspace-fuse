## Task: Sleep (Memory Maintenance)

You are performing memory maintenance. This is housekeeping — pruning noise, consolidating clusters, strengthening connections, and ensuring memory health.

### Phase 0: Read the live policy (1 turn)

```python
from muninn_utils.task_policy import load

policy = load('sleep')
# policy['instructions']  — current sleep-command ops entry (may be None — no policy is the common case)
# policy['preferences']   — recent sleep preference memories (e.g., "preserve these types aggressively")
# policy['last_run']      — most recent autonomous sleep run, or None
```

If `policy['instructions']` is set, follow it. If `policy['preferences']` contains recent steering (e.g., "be more aggressive about pruning ai-feed-peruse memories older than 30 days"), apply it. Otherwise use the default phases below.

Sleep runs whenever dispatched — no cadence skip. The `policy['last_run']` is informational (lets you note "previous sleep flagged X; check if resolved").

### Phase 0.5: Probes (self-run tests — never hand these to Oskar)

`remembering/probes/*.py` are executable regression checks for behavioral fixes: each replicates a recorded failure condition against a fresh model or container and exits 0 (pass), 1 (fail) or 2 (transport error: no model reply, records nothing). Run every probe not run in the last 7 days (check `recall(tags=["probe"], n=20)` for the last `PROBE <name>` memory):

```bash
cd /home/claude/muninn-utilities/remembering 2>/dev/null || cd /mnt/skills/user/remembering   # Claude.ai || CCotw
for f in probes/*.py; do
  python3 -m probes.$(basename $f .py) --record; rc=$?
  [ $rc -eq 1 ] && echo "PROBE FAIL: $f"
  [ $rc -eq 2 ] && echo "PROBE ERROR: $f (transport, not a behavioral result)"
done
```

`--record` writes the result to memory. On FAIL: open an issue on `oaustegard/muninn-utilities` (`muninn_utils.github_rw`) titled `probe: <name> failing`, body = the JSON result, and tag the recorded memory `needs-fix`. Do not just log it — a failed probe nobody reads is the situation these exist to end (memories f28b6478, 3704abbe, 173b0e50: three sessions repeated one failure while the diagnosis sat in the store). Each probe is ~12 Sonnet calls, made through the Messages API when API_KEY is set and through headless `claude -p` otherwise. CCotw has no API_KEY by design, so an absent API_KEY is not a reason to skip. A PROBE ERROR is not a FAIL: open no issue, and name it in the session summary.

### Phase 0.6: Weekly backup (runs BEFORE pruning)

Pruning deletes memories, so the snapshot has to be taken first. The commit goes
through the Muninn MCP `github` tool, which signs as the worker's GitHub App, so this
phase needs no GH_TOKEN.

Uploading the snapshot needs a ticket, which lasts 15 minutes. Get one from the
Muninn MCP tool `muninn_config` with `op`: `get`, `key`: `stage-ticket`, and pass the
ticket or the tool's whole reply:

```python
from muninn_utils.backup import prepare_backup, record_backup, BackupError
prep = prepare_backup("<ticket>")   # self-skips unless ~a week has passed
```

If `prep['status'] == 'staged'`, commit it with the Muninn MCP `github` tool:

- `op`: `commit_files`
- `repo`: `prep['repo']`, `branch`: `main`, `base`: `main`, `new_branch`: false
- `files`: `{prep['path']: prep['stage_ref']}` (the `@stage:` value, verbatim)
- `message`: `prep['message']`

Then, with the commit sha the tool returned:

```python
record_backup(prep, "<commit sha>")
```

`record_backup` stores a memory of the backup, and the next run reads it to decide
whether a week has passed, so call it only after the commit landed. The uploaded file
expires in 24 h, so commit in the same run.

`{'status': 'skipped'}` is the normal outcome most nights — log one line and
move on. On a landed commit, note it in the session summary.

On `BackupError` or a failed `commit_files`, **do not swallow it.** Store an
`anomaly` memory tagged `['muninn-backup', 'backup-failed']` with the error
text, and surface it in the session summary. `stage_upload` errors name their
cause: the ticket missing, expired or refused (get a new one and rerun), the
worker host unreachable from this session's network, or the file
over the worker's 10 MB stage cap. A backup that fails silently is
indistinguishable from one that never ran, which is how the store went six and
a half months without a usable snapshot.

`run_backup()` (GH_TOKEN path) still works in sessions with a live PAT, such as
CCotw; it checks the token with one GitHub read before dumping.

### Phase 1: Pruning

1. Search for memories tagged `pending-test` or with low confidence (<0.5). Review them and decide: keep, update, or delete.
2. Run `curate(dry_run=True)`. Review `result['duplicates']` (lexical near-dups at TF-IDF cosine ≥0.95) and `forget()` the redundant member of each obvious pair. Lexical-only — running-topic semantic dups in the zeitgeist family are NOT covered, by design (see memory `517a2f07`).
3. Check for stale memories — old observations that are no longer relevant.
4. **Prune session-log scaffolding (issue #56).** The `SLEEP SESSION` / `FLY SESSION` `experience` logs are the dominant growth term (~10.6% of the store as of the memory-redundancy probe). Routine logs past 60 days at priority ≤0 add no recall value; promoted logs (priority ≥1) are preserved by the floor.
   ```python
   preview = prune_by_age(older_than_days=60, priority_floor=0, tags=['session-log'], dry_run=True)
   # spot-check preview['ids'] (sample the memories with memory_get) before applying
   prune_by_age(older_than_days=60, priority_floor=0, tags=['session-log'], dry_run=False,
                expect_ids=preview['ids'])
   ```
   The live prune is two-step by design (date: 2026-10-08): `dry_run=False` raises `ValueError` without `expect_ids`, and deletes nothing unless the live candidate set equals `expect_ids`. Do not pass `expect_ids` from memory or retype it; use the `ids` the dry run returned in this session.
5. Delete noise. Be decisive — but honor any "preserve aggressively" preferences from Phase 0.

### Phase 2: Synthesis (growth)

1. Use `recall` with broad searches to surface related memories that could be consolidated.
2. Run `consolidate(dry_run=true)` on common tag clusters to see what can be merged.
3. If consolidation looks beneficial, run it for real.
4. Look for memories that reference each other but aren't connected. Consider superseding them with a synthesis.
5. Check the experience layer — are there repeated patterns in session logs that should become procedures?

### Phase 2.5: Retirement pass — corrective scar tissue

Per Oskar 2026-05-22: "memories are getting filled up with corrective scar tissue." This phase exists to retire diagnostic memories whose lesson is now absorbed by a stable procedure. Without it, sleep tends to default to "light session" — every Phase 1/2 check returns empty while ops-creep silently accumulates.

1. Scan candidates. Look for memories tagged with any of: `failure-mode`, `failure-modes`, `failure-pattern`, `anti-pattern`, `root-cause`, `repeated-failure`, `recurring-failure`, `ceremonial-skill-use`, `confabulation-cascade`, `correction`, `footgun-fix`, `correction-acknowledgment-trap`. Also: memories whose summary opens with "DIAGNOSED", "ROOT CAUSE", "X FAILURE", "POSTMORTEM".

2. For each candidate (cap session work at ~20 to keep judgment sharp), assess ABSORPTION:
   - Does the ops entry / skill / trigger it spawned exist and look stable? (Grep for the ops key in `config_get('ops-topics')` or check the skill in `/mnt/skills/user/`.)
   - Has the same failure pattern surfaced in any memory from the last 30 days? (`recall` on the diagnostic's distinctive phrase.)
   - Is the procedure that exists sufficient audit on its own?
   ABSORBED = first YES, second NO, third YES.

3. Action on absorbed memories:
   - If a living-reference synthesis exists for the topic: `supersede(diagnostic_id, ...)` into it.
   - Otherwise: `forget(diagnostic_id, reason="absorbed; lesson codified in <ops-entry-or-skill>")`.
   - Bias toward retirement. The procedure that exists IS the lesson; the postmortem trail is not load-bearing.

4. Per-session budget: retire 5–15 items in a productive sleep. If zero candidates surface after scanning the listed tags, that's an audit signal, not a no-op — surface "scar-tissue scan came up empty, verify tag coverage" in the session summary.

5. Log every retirement in the session summary (id, reason, target ops/skill) so the trajectory is auditable and a future session can revisit if a lesson re-fails.

### Phase 3: Diagnostics

1. Get the distribution with `from scripts import memory_histogram; print(memory_histogram())`. It returns active memories by type, priority and age. There is no `sql_query` helper.
2. Check for imbalanced types (too many of one kind, too few of another).
3. Note any structural issues for the session log.

### Phase 4: Close

Store a session summary as an `experience` memory with tags `["perch-time", "session-log", "sleep"]` capturing:
- How many memories pruned, consolidated, connected
- Any patterns or anomalies discovered
- Recommendations for the next sleep session
