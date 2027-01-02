#!/usr/bin/env python3
"""Run a task list through parallel headless `claude -p` children.

One launch from the orchestrator runs the whole fan-out. The orchestrator does
not spend a turn per agent. Each child is a separate Claude Code process
authenticated by the host (no ANTHROPIC_API_KEY), with:

  - a fresh --session-id and --no-session-persistence. Without these a child
    inherits the parent's CLAUDE_CODE_SESSION_ID and reports the parent's id.
  - the parent's session-binding environment stripped (REMOTE_SDK_URL, ingress,
    messaging socket), so a child cannot talk to the parent's session, and
    every *TOKEN*/*SECRET*/*KEY*-named variable stripped (--keep-env to pass one).
  - --setting-sources "" and --strict-mcp-config, so no hooks, no project
    settings and no MCP servers load. The tool surface is exactly --tools.
  - --permission-mode dontAsk with an allowlist. Anything not allowed is
    refused and reported in the child's permission_denials.

    headless_fanout.py run TASKS.jsonl --work DIR [--schema S.json] [--concurrency 16]
                          [--model haiku] [--tools Read,Grep,Glob,Write] [--allow RULE ...]
                          [--retries 1] [--max-usd 5] [--timeout 900] [--dry-run]
    headless_fanout.py status DIR

TASKS.jsonl has one task per line: {"id", "prompt"} plus optional "out" (an
absolute path the child writes JSON to), "model", "tools", "allow" (extra
permission rules), "deny" (rules refused even when allowed), "system_prompt",
"json_schema" (structured output with no file) and "timeout". This is the same
{"id", "prompt", "out"} shape that claude-workspace scripts/fanout.py
dispatches over the Agent tool, so one task file runs on either engine. `{out}` in a prompt is replaced with the out path.

A task is done only when its evidence checks out. With "out", the file must
parse as JSON and satisfy --schema. With "json_schema", structured_output must
be present. With neither, the child must finish without an error. A child's
own report of success counts for nothing. Results land in DIR/results/ID.json
(the child's final JSON). DIR/ledger.jsonl gets one line per attempt with its
cost, tokens and denials. A rerun skips tasks already done, so an interrupted
run resumes where it stopped.

What the runner adds to a prompt:
  - a retry after a failed check or a timeout names the failure;
  - a child that has tools is told its time limit, and is asked to end its final
    message with a "HARNESS_PROBLEM: ..." line when its environment is broken.
    The line lands in the ledger as "harness_problem", and `status` groups them.
Children without tools (judges, classifiers) get their prompt unchanged on the
first attempt.

At the timeout a child gets SIGINT, on which the CLI still prints its JSON
result with the real cost. A child that has to be killed has "cost": null in the
ledger: unknown, not free. Against --max-usd it counts as the dearest attempt
priced so far.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

# Variables that bind a process to the parent's live session. A child that
# inherits them reports the parent's session id (measured 2026-10-11).
SESSION_ENV = (
    "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_REMOTE_SDK_URL", "CLAUDE_CODE_REMOTE_SESSION_ID",
    "SESSION_INGRESS_URL", "CLAUDE_SESSION_INGRESS_TOKEN", "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_TEE_SDK_STDOUT",
    "CLAUDE_CODE_POST_FOR_SESSION_INGRESS_V2", "CLAUDE_CODE_SYNC_SESSION_REFS",
)
# Secrets a child does not need: auth comes from the host, not these. Removed
# so that a child allowed Bash cannot print or send them. --keep-env NAME keeps one.
SECRET_MARKERS = ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "CREDENTIAL", "PRIVATE_KEY")
TRANSIENT = ("overloaded", "rate limit", "rate_limit", "429", "529", "timed out", "ECONNRESET",
             "socket hang up", "API Error: 5")

# Seconds from SIGINT to SIGKILL. A Haiku child took 0.3 s to print its result (2027-01-02).
INTERRUPT_GRACE = float(os.environ.get("FANOUT_INTERRUPT_GRACE", "10"))
PROBLEM = re.compile(r"^\W*HARNESS_PROBLEM:\W*(.+?)\W*$", re.MULTILINE)

_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool,
          "integer": int, "number": (int, float), "null": type(None)}


def schema_errors(value, schema: dict, path: str = "$") -> list[str]:
    """Errors from the type/required/properties/items/enum subset of JSON Schema."""
    t = schema.get("type")
    if t:
        ok = any(isinstance(value, _TYPES[x]) and not (x in ("integer", "number") and isinstance(value, bool))
                 for x in (t if isinstance(t, list) else [t]))
        if not ok:
            return [f"{path}: expected {t}, got {type(value).__name__}"]
    errs = []
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{path}: {value!r} not in enum")
    if isinstance(value, dict):
        errs += [f"{path}: missing {k!r}" for k in schema.get("required", []) if k not in value]
        for k, sub in schema.get("properties", {}).items():
            if k in value:
                errs += schema_errors(value[k], sub, f"{path}.{k}")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            errs += schema_errors(item, schema["items"], f"{path}[{i}]")
    return errs


def check_out(out: str, schema: dict | None) -> str | None:
    """None when `out` holds valid JSON output, else the reason it does not."""
    p = Path(out)
    if not p.exists():
        return "output file missing"
    try:
        # strict=False: a raw tab or newline inside a string (a model writing multi-line notes) is
        # still the answer; rejecting it threw away finished work (2026-10-13 swarm-decomp)
        value = json.loads(p.read_text(), strict=False)
    except (OSError, json.JSONDecodeError) as e:
        return f"output not JSON: {e}"
    errs = schema_errors(value, schema) if schema else []
    return "; ".join(errs[:3]) if errs else None


def load_tasks(path: Path) -> list[dict]:
    tasks, seen = [], set()
    for n, line in enumerate(path.read_text().split("\n"), 1):
        if not line.strip():
            continue
        t = json.loads(line)
        if not t.get("id") or not t.get("prompt"):
            sys.exit(f"{path}:{n}: task needs 'id' and 'prompt'")
        if t["id"] in seen:
            sys.exit(f"{path}:{n}: duplicate id {t['id']!r}")
        if t.get("out") and not os.path.isabs(t["out"]):
            sys.exit(f"{path}:{n}: 'out' must be absolute")
        seen.add(t["id"])
        tasks.append(t)
    return tasks


def child_env(keep: list[str] | None = None, cache_ttl: str = "5m") -> dict:
    """Environment for one child: session binding and secret-named variables removed.

    cache_ttl "5m" sets FORCE_PROMPT_CACHING_5M: the CLI otherwise writes prompt
    cache at the 1-hour TTL (2x input) where children seconds apart need only the
    5-minute one (1.25x). Measured 2026-11-09 (oaustegard/experiments haiku-swarm-poc).
    """
    keep = set(keep or [])
    env = {k: v for k, v in os.environ.items() if k not in SESSION_ENV
           and (k in keep or not any(m in k.upper() for m in SECRET_MARKERS))}
    if cache_ttl == "5m":
        env["FORCE_PROMPT_CACHING_5M"] = "1"
    else:
        env.pop("FORCE_PROMPT_CACHING_5M", None)
    return env


def command(t: dict, a: argparse.Namespace) -> list[str]:
    tools = t.get("tools", a.tools)
    allow = list(a.allow) + list(t.get("allow", []))
    if t.get("out"):
        # Write permission rules are spelled Edit(...). Write(path) and a bare
        # Edit are both refused under dontAsk (measured 2026-10-11). An
        # absolute path takes a leading //.
        allow.append(f"Edit(/{t['out']})")
    allow += [x for x in ("Read", "Grep", "Glob") if x in tools.split(",")]
    cmd = ["claude", "-p", "--model", t.get("model", a.model), "--output-format", "json",
           "--session-id", str(uuid.uuid4()), "--no-session-persistence",
           "--setting-sources", "", "--strict-mcp-config",
           "--tools", tools, "--permission-mode", "dontAsk"]
    if allow:
        cmd += ["--allowedTools", *allow]
    deny = list(getattr(a, "deny", None) or []) + list(t.get("deny", []))
    if deny:   # deny wins over allow: e.g. Bash allowed, Bash(curl:*) refused
        cmd += ["--disallowedTools", *deny]
    if t.get("system_prompt"):
        cmd += ["--system-prompt", t["system_prompt"]]
    if t.get("json_schema"):
        cmd += ["--json-schema", json.dumps(t["json_schema"])]
    if a.max_usd_per_task:
        cmd += ["--max-budget-usd", str(a.max_usd_per_task)]
    if a.effort:
        cmd += ["--effort", a.effort]
    return cmd


def child_prompt(t: dict, tools: str, timeout: int, failure: str | None = None) -> str:
    """The task's prompt plus what only the runner knows: the last failure, the limit, where to report."""
    parts = [t["prompt"].replace("{out}", t.get("out", ""))]
    if failure:
        parts.append(f"An earlier attempt at this task was rejected. Reason: {failure}\n"
                     "Files it wrote may still be there; check them before redoing work, and fix that failure.")
    if tools:
        limit = f"{timeout // 60} minutes" if timeout >= 120 else f"{timeout} seconds"
        parts.append(f"Time limit: {limit}, starting now ({time.strftime('%H:%M:%S')} on this machine's clock). You are "
                     "stopped at the limit, and only what you have written to files by then is kept.")
        if not t.get("json_schema"):
            parts.append("If something in the environment is broken (a missing file, a command or credential that "
                         "does not work, a tool that fails silently, instructions that contradict each other), end "
                         "your final message with one line, `HARNESS_PROBLEM: <what is broken>`. Name no secret "
                         "values. Nobody answers during the run, so carry on as well as you can. Leave the line out "
                         "when nothing is broken; a hard task is not a broken environment.")
    return "\n\n".join(parts)


def run_child(cmd: list[str], prompt: str, timeout: int, **kw) -> tuple[str, str, bool]:
    """(stdout, stderr, timed_out). Stops with SIGINT first, so that the CLI reports what it spent.

    The child stays in this process group: the swarm stops a worker by killing the runner's group.
    """
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, **kw) as p:
        try:
            return *p.communicate(prompt, timeout=timeout), False
        except subprocess.TimeoutExpired:
            p.send_signal(signal.SIGINT)
        except BaseException:
            p.kill()
            raise
        try:
            return *p.communicate(timeout=INTERRUPT_GRACE), True
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()   # not communicate(): a grandchild can hold the pipes open
            return "", "", True


def problem_in(res: dict | None) -> str | None:
    """The child's HARNESS_PROBLEM line, if it wrote one that says something."""
    m = PROBLEM.findall(str((res or {}).get("result") or ""))
    return m[-1][:300] if m and m[-1].lower() not in ("none", "n/a", "nothing") else None


class Run:
    def __init__(self, a: argparse.Namespace, tasks: list[dict]):
        self.a, self.tasks = a, tasks
        self.work = Path(a.work).resolve()
        (self.work / "results").mkdir(parents=True, exist_ok=True)
        self.schema = json.loads(Path(a.schema).read_text()) if a.schema else None
        self.lock = threading.Lock()
        known, unknown = costs(read_ledger(self.work))
        self.dearest = max(known, default=0.0)
        self.spent = sum(known) + unknown * self.dearest
        self.stop = False

    def verdict(self, t: dict, res: dict | None) -> str | None:
        if res is None:
            return "no JSON result from child"
        if res.get("is_error"):
            return "child error: " + str(res.get("result"))[:200]
        if t.get("out"):
            return check_out(t["out"], self.schema)
        if t.get("json_schema") and res.get("structured_output") is None:
            return "no structured_output"
        return None

    def done(self, t: dict) -> bool:
        r = self.work / "results" / f"{t['id']}.json"
        if not r.exists():
            return False
        try:
            return self.verdict(t, json.loads(r.read_text(), strict=False)) is None
        except json.JSONDecodeError:
            return False

    def attempt(self, t: dict, n: int, failure: str | None = None) -> tuple[bool, str | None]:
        timeout = t.get("timeout", self.a.timeout)
        prompt = child_prompt(t, t.get("tools", self.a.tools), timeout, failure)
        start = time.time()
        raw, err, timed_out = run_child(command(t, self.a), prompt, timeout, cwd=self.a.cwd or self.work,
                                        env=child_env(self.a.keep_env, getattr(self.a, "cache_ttl", "5m")))
        try:
            res = json.loads(raw) if raw.strip() else None
        except json.JSONDecodeError:
            res = None
        if timed_out and res is not None:
            res["is_error"] = True      # a rerun must not read an interrupted child's result as done
        reason = f"timeout: stopped after {timeout} s" if timed_out else self.verdict(t, res)
        if res is not None:
            (self.work / "results" / f"{t['id']}.json").write_text(json.dumps(res, indent=1))
        u = (res or {}).get("usage", {})
        row = {"id": t["id"], "attempt": n, "ok": reason is None, "reason": reason,
               "cost": (res or {}).get("total_cost_usd"), "secs": round(time.time() - start, 1),
               "turns": (res or {}).get("num_turns"), "model": t.get("model", self.a.model),
               "in": u.get("input_tokens", 0), "cache_write": u.get("cache_creation_input_tokens", 0),
               "cache_read": u.get("cache_read_input_tokens", 0), "out_tok": u.get("output_tokens", 0),
               "denials": len((res or {}).get("permission_denials") or []),
               "harness_problem": problem_in(res),
               "stderr": err[-300:] if reason and err else None}
        with self.lock:
            self.dearest = max(self.dearest, row["cost"] or 0)
            self.spent += self.dearest if row["cost"] is None else row["cost"]
            with (self.work / "ledger.jsonl").open("a") as f:
                f.write(json.dumps(row) + "\n")
            if self.a.max_usd and self.spent >= self.a.max_usd:
                self.stop = True
        transient = reason is not None and not timed_out and any(s in f"{reason} {err}" for s in TRANSIENT)
        return reason is None, ("transient" if transient else reason)

    def one(self, t: dict) -> bool:
        failure = None
        for n in range(1, self.a.retries + 2):
            if self.stop:
                return False
            ok, why = self.attempt(t, n, failure)
            mark = "ok" if ok else f"FAIL ({why})"
            print(f"[{time.strftime('%H:%M:%S')}] {t['id']} attempt {n}: {mark}  spent ${self.spent:.3f}",
                  flush=True)
            if ok:
                return True
            if why == "transient":
                time.sleep(min(60, 2 ** n + random.random() * 3))
            elif why and not why.startswith(("child error", "no JSON result")):
                failure = why           # those two say nothing the next child could act on
        return False

    def go(self) -> int:
        todo = [t for t in self.tasks if not self.done(t)]
        print(f"{len(self.tasks)} tasks, {len(self.tasks) - len(todo)} already done, {len(todo)} to run, "
              f"concurrency {self.a.concurrency}", flush=True)
        if self.a.dry_run:
            for t in todo[:3]:
                print(json.dumps(command(t, self.a)))
            return 0
        with cf.ThreadPoolExecutor(self.a.concurrency) as ex:
            results = list(ex.map(self.one, todo))
        failed = [t["id"] for t, ok in zip(todo, results) if not ok]
        print(f"done: {len(todo) - len(failed)}/{len(todo)} ok, spent ${self.spent:.3f}"
              + (" (stopped at --max-usd; rerun to continue)" if self.stop and failed else "")
              + (f"; failed: {failed}" if failed else ""))
        return 1 if failed else 0


def read_ledger(work: Path) -> list[dict]:
    f = work / "ledger.jsonl"
    return [json.loads(x) for x in f.read_text().splitlines() if x.strip()] if f.exists() else []


def costs(rows: list[dict]) -> tuple[list[float], int]:
    """(known costs, how many attempts have an unknown one)."""
    known = [r["cost"] for r in rows if r.get("cost") is not None]
    return known, len(rows) - len(known)


def status(work: Path) -> int:
    rows = read_ledger(work)
    last = {}
    for r in rows:
        last[r["id"]] = r
    ok = [i for i, r in last.items() if r["ok"]]
    bad = {i: r["reason"] for i, r in last.items() if not r["ok"]}
    tok = {k: sum(r.get(k, 0) for r in rows) for k in ("in", "cache_write", "cache_read", "out_tok")}
    secs = sorted(r["secs"] for r in rows)
    known, unknown = costs(rows)
    print(f"{len(rows)} attempts, {len(ok)} ok, {len(bad)} failing; cost ${sum(known):.4f}"
          f"{f' plus {unknown} attempts of unknown cost' if unknown else ''}; "
          f"tokens {tok}; denials {sum(r.get('denials', 0) for r in rows)}")
    if secs:
        print(f"child seconds: median {secs[len(secs) // 2]}, max {secs[-1]}")
    for i, why in list(bad.items())[:20]:
        print(f"  {i}: {why}")
    problems: dict[str, list[str]] = {}
    for x in rows:
        if x.get("harness_problem"):
            problems.setdefault(" ".join(x["harness_problem"].lower().split()), []).append(x["id"])
    if problems:
        print("harness problems reported by children:")
        for text, ids in sorted(problems.items(), key=lambda kv: -len(kv[1]))[:20]:
            print(f"  {len(ids)}x {text}  ({', '.join(ids[:5])})")
    return 0 if not bad else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("tasks", type=Path)
    r.add_argument("--work", required=True, help="run directory: results/, ledger.jsonl")
    r.add_argument("--schema", help="JSON Schema every task's out file must satisfy")
    r.add_argument("--concurrency", type=int, default=16)
    r.add_argument("--model", default="haiku")
    r.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    r.add_argument("--tools", default="Read,Grep,Glob,Write",
                   help='built-in tools the child gets; "" for none')
    r.add_argument("--allow", nargs="*", default=[], help='extra permission rules, e.g. "Bash(git log:*)"')
    r.add_argument("--deny", nargs="*", default=[], help='rules refused even when allowed, e.g. "Bash(curl:*)"')
    r.add_argument("--cwd", help="child working directory (default: --work; keep it outside any repo with hooks)")
    r.add_argument("--keep-env", nargs="*", default=[], help="secret-named variables to pass through")
    r.add_argument("--cache-ttl", choices=["5m", "1h"], default="5m",
                   help="prompt-cache write TTL; 1h only when children sharing a prefix start >5 min apart")
    r.add_argument("--retries", type=int, default=1)
    r.add_argument("--timeout", type=int, default=900, help="seconds per child")
    r.add_argument("--max-usd", type=float, help="stop launching once the run has spent this much")
    r.add_argument("--max-usd-per-task", type=float)
    r.add_argument("--dry-run", action="store_true")
    s = sub.add_parser("status")
    s.add_argument("work", type=Path)
    a = ap.parse_args(argv)
    if a.cmd == "status":
        if not a.work.is_dir():
            print(f"{a.work}: no such run directory", file=sys.stderr)
            return 1
        return status(a.work)
    return Run(a, load_tasks(a.tasks)).go()


if __name__ == "__main__":
    sys.exit(main())
