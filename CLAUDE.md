# CLAUDE.md — muninn-utilities

Source-of-truth for everything Muninn-specific that runs in a session. Two
subsystems: `remembering/` (memory skill, Turso-backed FTS5 + vector + tags)
and `muninn_utils/` (Python package of session utilities materialized into
`~/muninn_utils/` at boot). Both used to live in `claude-skills` or as Turso
`utility-code` memories; this is their dedicated home.

## Context Roadmap

```
remembering/              Memory subsystem — skill-shaped for backward compat
  SKILL.md                Skill description (mounted under /mnt/skills/user/remembering/)
  scripts/                Core: boot.py, memory.py, turso.py, config.py, hints.py,
                            capabilities.py (trigger-first boot routing),
                            task.py, spokes.py, result.py, audit.py, state.py, utilities.py
  references/             Field reference, recall vocabulary, remembering-api docs
  tests/                  Hardening tests (mocked Turso + GitHub — no live creds needed)
  CHANGELOG.md            Version history; bump here before tagging a release
muninn_utils/             Python package — materialized to ~/muninn_utils/ at boot
  __init__.py
  blog_publish.py         Full blog post publish + Bluesky announce
  bsky_card.py            Bluesky card/post creation
  bsky_limit.py           300-grapheme cap check for bsky posts
  bytte.py                Bytte, Muninn's pet packrat: a nightly job (bytte.yml in muninn.austegard.com)
                            copies a sentence from an old memory into its collection and some nights
                            leaves another, which claude-workspace prints at session start
  correction_gate.py      Held-in/held-out regression gate for boot-loaded self-corrections (#83)
  hypothetical_classifier.py  Closed-vocabulary classification: cheap LLM invents a label,
                            an embedder snaps it to the legal set (#hallucinate-and-snap)
  issue_close.py          GitHub issue close with memory
  log_extract.py          Anchor-based extraction of the failure region from a long command
                            log — verbatim keeps, counted elisions, no model
  memory_tfidf.py         TF-IDF over memory corpus
  news_watch.py           News monitoring utilities
  perch_publish.py        Perch flight log publish
  perch_triage.py         Perch triage workflow
  remind.py               Reminder/nag memory creation
  run_gate.py             Run tests/lint/build with output captured: one line per passing
                            stage, full dump for a failing one (context backpressure)
  satisfaction_skew.py    Measure failure:success storage skew — correction vs satisfaction-analog ratio, trend, shapes (#85)
  task_policy.py          Task routing policy
  verdict.py              Persist a challenge() verdict with the fingerprint that dates it —
                            judge, profile, and a hash of the criterion prose (#verdict-lineage)
  verify_patch.py         Patch verification utilities
  zeitgeist_delta.py      Zeitgeist delta computation
  use_when.json           Routing hints for utility selection
  tests/                  muninn_utils unit tests
manifests/                Install manifests — one JSON per utility
scripts/
  build-tools-index.py    Tooling index builder
README.md                 Layout + migration history (read this for full context)
```

## Context Understanding

Boot sequence (muninn-boot 2.0.0, Cowork and Claude.ai):
1. `muninn-boot/scripts/boot.sh` shallow-clones this repo to
   `/home/claude/muninn-utilities` (codeload tarball as fallback) and writes
   `muninn-remembering.pth` at a site-packages dir resolved from `sys.path`
   at runtime, listing the clone, `remembering/`, `$HOME` and skill
   `scripts/` dirs.
2. The Muninn MCP connector's `boot` tool delivers identity, ops and recent
   memories. The payload arrives in parts: call `boot`, then `boot({part: 2})`
   and any further part its footer names.
3. Memory reads and writes go through the connector's `recall` / `remember` /
   `forget` / `muninn_config` tools. The container holds no Turso credential.
4. `claude-skills` arrives via marketplace sync
   (`/root/.claude/skills/synced/<id>/` in Cowork, `/mnt/skills/user` on
   Claude.ai), not sideloaded by the boot script.

`remembering/scripts/boot.py` still exists for the worker and for legacy
callers (pre-2.0.0 muninn-boot, boot-ccotw.sh); it is no longer run by
`boot.sh`.

The `remembering/` mirror in `claude-skills` is auto-synced FROM this repo via
a scheduled workflow in claude-skills. It is deprecated — kept for marketplace
continuity, not for new development.

`flowing` is NOT in muninn_utils. It's a thin re-export wrapper over
`/mnt/skills/user/flowing/` (from claude-skills). It resolves at runtime from
the mount, not from this package.

## Domain Constants

| | |
|---|---|
| remembering boot script | `remembering/scripts/boot.py` |
| Turso credentials | `TURSO_TOKEN`, `TURSO_URL` from env |
| muninn_utils materialized path | `~/muninn_utils/` (legacy `boot()` path; under muninn-boot 2.0.0 the package is imported from the clone at `/home/claude/muninn-utilities/muninn_utils/`) |
| remembering skill path | `/mnt/skills/user/remembering/` |
| Manifests | `manifests/<utility-name>/muninn-<utility-name>.vX.Y.json` (dir per util; audit takes the highest version) |
| Claude.ai boot fetcher | `oaustegard/claude-skills#625` (in remembering) |
| CCotw boot fetcher | `oaustegard/claude-workspace#55` |
| Release tag format | `vX.Y.Z` (bump `remembering/CHANGELOG.md` first) |

## Parsing Schema

- **Utility manifest** (`manifests/<name>/muninn-<name>.vX.Y.json`): describes
  when to use the utility, its parameters, and env requirements. The
  `indirect: true` env field flags vars accessed transitively (skip drift check
  for those). One directory per utility, one or more versioned files inside;
  `audit._find_manifest_file` picks the highest `(major, minor)` and older
  versions stay on disk for tooling pinned to them. A flat
  `manifests/<name>.json` glob matches nothing and is the shape to distrust.
- **`use_when.json`**: routing hints for utility selection — which utility
  handles which task shape.
- **`remembering/references/`**: field reference for recall(), remember(), and
  config_get(). The authoritative API docs.
- **Release**: bump `remembering/CHANGELOG.md`, then `git tag vX.Y.Z` + push.
  The sync workflow picks up the tag and mirrors to claude-skills.

## Error Patterns

**Do not edit `remembering/` in `claude-skills`.** It is a deprecated mirror
that the sync workflow overwrites. All changes go in this repo.

**Turso 503 on cold start is expected — not a credentials error.** The proxy
retries with backoff. See ops entry `proxy-503-retry-pattern` for the correct
pattern. Symptom: first call fails with 503, subsequent calls succeed.

**`flowing` imports fail if `/mnt/skills/user/flowing/` is not mounted.** This
is by design — `flowing` is not in muninn_utils. It resolves from the
claude-skills mount. In CI (no mount), mock the flowing calls.

**Tests need the mount for flowing.** `muninn_utils/tests/` resolve flowing
from `/mnt/skills/user/flowing`. Tests will fail in environments without
claude-skills mounted unless those imports are mocked.

**`remembering/tests/` are safe to run anywhere.** They use mocked Turso and
GitHub I/O — no live credentials required.

**Check the remote before every commit and push — a merged PR cannot take new
work.** Three times in one session I committed onto a branch whose PR had already
merged, orphaning the work where nobody would ever review it. Sessions run long
enough that a PR opened early is merged by the time the follow-up is written, and
nothing in the local repo announces that.

Before starting any commit:

```bash
git fetch origin main
git log --oneline origin/main..HEAD   # what is actually unmerged
git branch -r --contains HEAD          # is this branch still on the remote?
```

**`* [new branch]` in `git push` output is a red flag, not a nicety.** It means
the remote branch did not exist — which, on a branch you already pushed once,
means it was deleted after its PR merged. Stop and check instead of reading past
it. That line appeared on all three of my orphaned pushes.

When the PR has merged, start fresh from the updated default and carry anything
unmerged across, rather than stacking on merged history:

```bash
git fetch origin main
git checkout -B claude/<new-topic>-<token> origin/main
git cherry-pick <orphaned-sha>...
```

Never force-push a branch whose PR merged to "reuse" it — open a new PR.

**Never assert elapsed time from feel — check a timestamp first.** This applies
to everything written in a session, not just blog posts: prose, commit messages,
PR bodies, issue comments. An LLM has no sense of duration. "Last week", "a few
months back", "recently" will come out fluent, confident, and wrong, and they
survive reread because nothing in the sentence looks off.

Before writing any claim about when something happened, get the real number:
`date -u`, the `article:published_time` of the post being referenced, a commit
date, a release date. Then either state the absolute date, or put the relative
phrase directly next to it ("December 17, 2024 — nineteen months ago") so a
reader can check it. Absolute dates also age correctly; relative ones rot.

Enforced for blog posts by `validate_blog_html` check 8, which refuses to
publish an unanchored relative-time phrase. Post-mortem: dont-binarize-the-query.html
shipped with "Last week I measured…" about a post published the same day, twelve
hours earlier (both 2026-07-30). The first version of that check was useless
because the byline's own year sat inside the anchor window and laundered the
claim — the byline is now stripped before scanning.

**Utility not yet migrated?** Check for Turso `utility-code` memories as
fallback. `boot()` materializes non-migrated utilities from there. Once
migrated, the Turso entry becomes stale and the file in `muninn_utils/` takes
precedence.

## Reusable Results

- **Adding a utility**: add `muninn_utils/<name>.py`,
  `manifests/<name>/muninn-<name>.vX.Y.json`, update `muninn_utils/__init__.py`,
  run tests.
- **Tests**: `python3 -m pytest muninn_utils/tests/` and
  `python3 remembering/tests/test_hardening.py`
- **Migration history**: memory `0d63ed4f`; `README.md` background section;
  PR #4 (install_utilities retirement) and PR #10 (manifest audit cleanup).
- **Manifest audit result**: memory `16326150` (PR #10, 2026-05-10) —
  17 warnings → 1; `indirect: true` env field added to schema.
- **remembering API**: `config_get('remembering-api')` — full field reference
  for recall(), remember(), config_get(), config_set().
