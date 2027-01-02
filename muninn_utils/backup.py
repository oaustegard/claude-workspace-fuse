"""
backup.py — Dump the Muninn memory store and commit it to the backup repo.

WHY THIS EXISTS: before 2026-09-17 the only snapshot in oaustegard/muninn-backup
was from 2026-03-05, six and a half months stale and encrypted to an X25519 key
whose identity file is lost — an unrecoverable backup, which is the same as none.
It was stale because the export path stopped one step short: remembering's
scripts/export.py writes a PLAINTEXT dump "for optional encryption later", and
both the encryption and the commit were manual. Manual steps that nobody
schedules do not happen, and manual steps that leave no memory cannot even be
audited afterwards. This module does dump -> gzip -> commit -> record in one
call so there is no step left for a human to skip.

CADENCE: run_backup() self-skips unless MIN_DAYS have passed, the same hard-floor
pattern zeitgeist uses. Safe to call on every sleep run.

ENCRYPTION: none. Oskar declined a keypair on 2026-09-17; the repo being private
is the only control. Snapshots contain EVERY memory, including confidential-tagged
career-search and health-private scopes. Do not make that repo public, fork it,
or mirror it anywhere less private. If a key is ever generated, encrypt here —
inside the function — so the step cannot be skipped again.

Two ways to commit:

  GitHub App (default for the sleep routine, since 2026-12-14). The container
  holds no GitHub credential at all. The session gets an upload ticket from the
  Muninn MCP tool muninn_config (op get, key 'stage-ticket'; good for 15 minutes,
  required since 2026-12-31). prepare_backup() dumps, gzips and POSTs the file to
  the Muninn worker's /stage endpoint with it; the session then commits it with
  the Muninn MCP `github` tool (op commit_files, value '@stage:<id>:<sha256>'),
  which the worker signs as its GitHub App installation, so nothing expires;
  record_backup() writes the memory once that commit has landed. Why: the
  GH_TOKEN PAT in GitHub.env was revoked and every backup from 2026-12-08 to
  2026-12-14 failed on it (memory 45898f1f).

  GH_TOKEN (run_backup). Still works wherever a live PAT is sourced, e.g. CCotw.

Usage:
    from muninn_utils.backup import prepare_backup, record_backup
    prep = prepare_backup(ticket)    # {'status': 'skipped'} or {'status': 'staged', ...}
    # ... github commit_files(repo=prep['repo'], branch='main', new_branch=False,
    #       files={prep['path']: prep['stage_ref']}, message=prep['message'])
    record_backup(prep, commit_sha)

    from muninn_utils.backup import run_backup
    result = run_backup()            # GH_TOKEN path; returns {'status': 'skipped'|'ok'}
    result = run_backup(force=True)  # ignore cadence
"""
import gzip
import hashlib
import io
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo("America/New_York")  # Oskar's timezone; snapshots are stamped in it
REPO = "oaustegard/muninn-backup"
SNAPSHOT_DIR = "snapshots"
MIN_DAYS = 6  # weekly with a one-day buffer, so a sleep run a few hours early still backs up

# FTS tables are derived from `memories` and rebuild on restore; committing them
# would roughly double the artifact for no recovery value.
TABLES = ["memories", "config", "relay_messages", "tag_cooccurrence"]
PAGE = 500

BACKUP_TAGS = ["muninn-backup", "snapshot", "backup"]

STAGE_URL = "https://muninn-mcp.austegard.workers.dev/stage"
STAGE_MAX_BYTES = 10 * 1024 * 1024  # the worker's cap (muninn-mcp src/stage.ts)
STAGE_TICKET = re.compile(r"\b\d{10}\.[0-9a-f]{32}\.[0-9a-f]{64}\b")
TICKET_HELP = ("get one from the Muninn MCP tool muninn_config (op 'get', key "
               "'stage-ticket') and pass its reply as `ticket`; it lasts 15 minutes")


class BackupError(RuntimeError):
    """Raised when a backup cannot be completed. Never swallowed — a silent
    backup failure is indistinguishable from a backup that never ran, which is
    the exact failure this module exists to end."""


def _utcnow():
    return datetime.now(timezone.utc)


def days_since_last_backup():
    """Days since the last SUCCESSFUL backup, or None if there has never been one.

    Reads the memory trail rather than the repo tree: the memory is written only
    after the commit lands, so it cannot claim a backup that failed mid-push.
    """
    from scripts import recall

    best = None
    for r in recall(tags=["muninn-backup", "snapshot"], tag_mode="all", n=10):
        stamp = r.get("valid_from") or r.get("created_at")
        if not stamp:
            continue
        try:
            when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if best is None or when > best:
            best = when
    if best is None:
        return None
    return (_utcnow() - best).total_seconds() / 86400.0


def dump_tables(tables=None):
    """Page every row of each table into {table: {columns, rows}}."""
    from scripts.turso import _exec

    tables = tables or TABLES
    out = {}
    for t in tables:
        columns = [r["name"] for r in _exec(f"PRAGMA table_info({t})")]
        if not columns:
            raise BackupError(f"table {t!r} has no columns — wrong DB or renamed table")
        rows, offset = [], 0
        while True:
            batch = _exec(f"SELECT * FROM {t} LIMIT {PAGE} OFFSET {offset}")
            if not batch:
                break
            rows.extend(batch)
            offset += PAGE
            if len(batch) < PAGE:
                break
        out[t] = {"columns": columns, "rows": rows}
    if not out.get("memories", {}).get("rows"):
        raise BackupError("dump contains zero memories — refusing to commit an empty backup")
    return out


def gzip_bytes(payload):
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        gz.write(json.dumps(payload).encode())
    return buf.getvalue()


def snapshot_name(when=None):
    """Stamp the file with OSKAR'S local date, not UTC.

    A backup run during a US evening lands after midnight UTC, so a naive
    utcnow() stamp reads a day ahead of the day it was taken — the recurring
    date-grounding failure this system already has a rule against. Proven here
    on 2026-09-17: the first forced run wrote ...2026-09-18.json.gz at 21:2x EDT.
    """
    when = when or _utcnow()
    return f"muninn-memory-backup-{when.astimezone(LOCAL_TZ).strftime('%Y-%m-%d')}.json.gz"


def commit_message(name, counts, via):
    return (
        f"Add memory snapshot {name}\n\n"
        + ", ".join(f"{k}: {v}" for k, v in counts.items())
        + f"\n\nAutomated weekly backup via muninn_utils.backup ({via}).\n"
        "Plaintext by decision (2026-09-17) — repo privacy is the only control.\n"
    )


def _store_record(name, repo, commit, nbytes, counts, age):
    from scripts import remember
    remember(
        f"BACKUP {name} committed to {repo} ({commit[:8]}), "
        f"{nbytes} bytes gzipped. Rows: "
        + ", ".join(f"{k} {v}" for k, v in counts.items())
        + ". Gap since previous backup: "
        + ("first automated run" if age is None else f"{age:.1f} days")
        + ". Plaintext, private repo.",
        type="procedure", tags=BACKUP_TAGS + [_utcnow().astimezone(LOCAL_TZ).strftime("%Y-%m-%d")],
        priority=0,
    )


def find_ticket(text):
    """The upload ticket in `text`, which may be the bare ticket or the whole
    muninn_config reply (a curl line with the ticket in it)."""
    m = STAGE_TICKET.search(text or "")
    if not m:
        raise BackupError(f"no upload ticket for the worker's /stage: {TICKET_HELP}")
    return m.group(0)


def stage_upload(blob, ticket, url=STAGE_URL, timeout=120):
    """POST bytes to the worker's /stage; return the '@stage:<id>:<sha256>' ref.

    Checks the size against the worker's cap before sending, and the sha256 the
    worker reports against our own, so a truncated upload cannot be committed.
    """
    if len(blob) > STAGE_MAX_BYTES:
        raise BackupError(
            f"backup is {len(blob)} bytes, over the worker's {STAGE_MAX_BYTES}-byte "
            "stage cap — raise STAGE_MAX_BYTES in muninn-mcp src/stage.ts and here"
        )
    req = urllib.request.Request(
        url, data=blob, method="POST",
        headers={"Content-Type": "application/octet-stream", "User-Agent": "muninn-raven",
                 "X-Stage-Ticket": find_ticket(ticket)},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except urllib.error.URLError as e:
        raise BackupError(f"cannot reach {url}: {e.reason} — is the worker host "
                          "allowed by this session's network?") from e
    if status == 401:
        raise BackupError(f"upload ticket refused (HTTP 401: {raw[:80]!r}): {TICKET_HELP}")
    if status != 200:
        raise BackupError(f"stage upload -> HTTP {status}: {raw[:300]!r}")
    try:
        doc = json.loads(raw)
    except ValueError as e:
        raise BackupError(f"stage upload returned non-JSON: {raw[:300]!r}") from e
    local = hashlib.sha256(blob).hexdigest()
    if doc.get("sha256", "").lower() != local or not doc.get("id"):
        raise BackupError(f"stage upload mismatch: worker said {doc!r}, local sha256 {local}")
    return f"@stage:{doc['id']}:{local}"


def prepare_backup(ticket=None, *, force=False, min_days=MIN_DAYS, repo=REPO, stage_url=STAGE_URL):
    """Dump, gzip and stage the snapshot for a GitHub App commit. Needs no GH_TOKEN.

    ticket: an upload ticket, or the whole muninn_config 'stage-ticket' reply. It
    is only needed when a backup is due, and a due backup without one raises
    before the dump.

    status 'skipped' — cadence floor not met, nothing done.
    status 'staged'  — commit it with the Muninn MCP `github` tool:
        op='commit_files', repo=prep['repo'], branch='main', base='main',
        new_branch=False, files={prep['path']: prep['stage_ref']},
        message=prep['message']
      then call record_backup(prep, <commit sha>). The stage expires in 24 h.
    """
    age = days_since_last_backup()
    if not force and age is not None and age < min_days:
        return {"status": "skipped", "days_since_last": round(age, 1),
                "min_days": min_days}

    ticket = find_ticket(ticket)  # before the dump, which takes far longer
    payload = dump_tables()
    blob = gzip_bytes(payload)
    name = snapshot_name()
    counts = {t: len(v["rows"]) for t, v in payload.items()}
    return {
        "status": "staged",
        "repo": repo,
        "name": name,
        "path": f"{SNAPSHOT_DIR}/{name}",
        "stage_ref": stage_upload(blob, ticket, stage_url),
        "bytes": len(blob),
        "counts": counts,
        "message": commit_message(name, counts, "GitHub App commit"),
        "days_since_last": None if age is None else round(age, 1),
    }


def record_backup(prep, commit_sha):
    """Write the backup memory. Call ONLY after commit_files returned a sha:
    days_since_last_backup() trusts this memory as proof the commit landed."""
    if prep.get("status") != "staged":
        raise BackupError(f"nothing to record: prepare_backup returned {prep.get('status')!r}")
    if not commit_sha or len(commit_sha) < 7:
        raise BackupError(f"not a commit sha: {commit_sha!r}")
    _store_record(prep["name"], prep["repo"], commit_sha, prep["bytes"],
                  prep["counts"], prep["days_since_last"])
    return {"status": "ok", "path": prep["path"], "commit": commit_sha,
            "url": f"https://github.com/{prep['repo']}/commit/{commit_sha}"}


def check_token_live(repo, rest):
    """Raise BackupError unless GH_TOKEN can read `repo` right now."""
    status, body = rest(f"/repos/{repo}")
    if status == 200:
        return
    detail = body.get("message") if isinstance(body, dict) else str(body)[:200]
    if status == 401:
        raise BackupError(
            f"GH_TOKEN is rejected by GitHub (401 {detail!r}): it is revoked or "
            "expired. Replace GH_TOKEN in the project's GitHub.env with a live PAT "
            f"that has contents:write on {repo}."
        )
    raise BackupError(f"cannot read {repo} with GH_TOKEN (HTTP {status}: {detail!r})")


def run_backup(*, force=False, min_days=MIN_DAYS, repo=REPO, store=True):
    """Dump, gzip, commit, record. Returns a dict; raises BackupError on failure.

    status 'skipped' — cadence floor not met, nothing done, nothing stored.
    status 'ok'      — commit landed; 'commit' and 'path' identify it.
    """
    from muninn_utils.gh_proxy import commit_files, rest, valid_token

    age = days_since_last_backup()
    if not force and age is not None and age < min_days:
        return {"status": "skipped", "days_since_last": round(age, 1),
                "min_days": min_days}

    # Check the credential BEFORE spending a full dump on a push that cannot land.
    # GH_TOKEN ships preset to the truthy placeholder 'proxy-injected', so a
    # presence check passes with no real credential and fails later as a 401.
    if not valid_token(os.environ.get("GH_TOKEN")):
        raise BackupError(
            "no usable GitHub token — GH_TOKEN is absent or still the "
            "'proxy-injected' placeholder. Source GitHub.env before calling."
        )
    # A well-formed token can still be revoked or expired. valid_token() only
    # checks the shape, so 2026-12-08..14 each spent a full dump and then failed
    # on the push. One cheap authenticated read proves the token is live.
    check_token_live(repo, rest)

    payload = dump_tables()
    blob = gzip_bytes(payload)
    name = snapshot_name()
    path = f"{SNAPSHOT_DIR}/{name}"
    counts = {t: len(v["rows"]) for t, v in payload.items()}

    message = commit_message(name, counts, "run_backup, GH_TOKEN")

    result = commit_files(repo, "main", {path: blob}, message,
                          base="main", new_branch=False)

    record = {
        "status": "ok",
        "path": path,
        "bytes": len(blob),
        "counts": counts,
        "commit": result["commit"],
        "url": result.get("url"),
        "days_since_last": None if age is None else round(age, 1),
    }

    if store:
        _store_record(name, repo, result["commit"], len(blob), counts, age)

    return record


if __name__ == "__main__":
    import sys
    print(json.dumps(run_backup(force="--force" in sys.argv), indent=2))
