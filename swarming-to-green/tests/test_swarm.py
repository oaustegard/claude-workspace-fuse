"""Offline tests for swarmkit, on throwaway git repos in tmp_path. No model calls."""
import argparse
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from swarmkit import compare, config, doctor, merge, nearness, run, stats, workqueue  # noqa: E402
from swarmkit.common import Ctx  # noqa: E402


@pytest.fixture(autouse=True)
def _git_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@localhost")


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def repo(tmp_path, files):
    root = tmp_path / "proj"
    root.mkdir()
    git(root, "init", "-q")
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    return root, git(root, "rev-parse", "HEAD").strip()


def worker_tree(tmp_path, files, edits):
    root, base = repo(tmp_path, files)
    ctx = Ctx(root=root)
    wt = ctx.worktree("w1")
    git(root, "worktree", "add", "-q", "--detach", str(wt), base)
    for name, text in edits.items():
        (wt / name).write_text(text)
    return ctx, wt, {"id": "w1", "base": base}


def test_non_ascii_source_file_stays_in_the_candidate_patch(tmp_path):
    files = {"src/a.py": "a\n", "src/café.py": "a\n"}
    ctx, _wt, rec = worker_tree(tmp_path, files, {"src/a.py": "b\n", "src/café.py": "b\n"})
    patch, taken, err = merge.candidate_patch(ctx, rec)
    assert err is None
    assert sorted(taken) == ["src/a.py", "src/café.py"]
    assert "café.py" in patch


def test_compare_workers_get_worker_deny(tmp_path, monkeypatch):
    root, base = repo(tmp_path, {"src/a.py": "a\n", "prompt.md": "p\n"})
    cfg = config.load(None)
    cfg["worker"].update(system_prompt="prompt.md", deny=["Bash(curl:*)"], scratch=str(tmp_path / "s-{id}"))
    ctx = Ctx(root=root, cfg=cfg)
    monkeypatch.setenv("SWARM_FANOUT", __file__)
    real = subprocess.run

    def no_worker(cmd, *a, **kw):
        if cmd[0] == sys.executable:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real(cmd, *a, **kw)

    monkeypatch.setattr(compare.subprocess, "run", no_worker)
    item = {"key": "c00", "signature": "s", "tests": ["u/1"], "members": ["u/1"], "reasons": {}}
    compare.one(ctx, (item, "haiku", 0), base, [], tmp_path / "work")
    task = json.loads((tmp_path / "work/tasks/cmp-c00-haiku-0/task.jsonl").read_text())
    assert task["deny"] == ["Bash(curl:*)"]


def test_null_reason_still_builds_a_queue():
    results = {"u/1": {"status": "FAIL", "reason": None, "stage": "run"}}
    items = workqueue.build(config.load(None)["queue"], results)
    assert items[0].reasons == {"u/1": ""}


def test_doctor_reports_a_non_object_record_instead_of_crashing(tmp_path, capsys):
    root, _ = repo(tmp_path, {"a": "a\n"})
    f = tmp_path / "r.json"
    f.write_text(json.dumps({"u/1": "FAIL", "u/2": {"status": "FAIL", "reason": "x"}}))
    assert doctor.main(Ctx(root=root), [str(f)], "") == 1
    assert "lack a status" in capsys.readouterr().out


def test_preflight_sees_a_dirty_file_with_a_space_in_its_name(tmp_path):
    root, _ = repo(tmp_path, {"src/a b.py": "a\n"})
    (root / "src/a b.py").write_text("dirty\n")
    errs = run.preflight(Ctx(root=root), argparse.Namespace(fake=True))
    assert any("uncommitted changes" in e and "src/a b.py" in e for e in errs)


def test_live_files_keeps_a_name_with_a_space_whole(tmp_path):
    _ctx, wt, rec = worker_tree(tmp_path, {"src/a b.py": "a\n"}, {"src/a b.py": "b\n"})
    assert nearness._worktree_files(wt, rec["base"]) == {"src/a b.py"}


def test_premerge_rebase_names_a_conflicted_file_with_a_space(tmp_path):
    ctx, wt, _rec = worker_tree(tmp_path, {"src/a b.py": "a\n"}, {"src/a b.py": "theirs\n"})
    patch = tmp_path / "p.diff"
    patch.write_text(git(wt, "diff"))
    git(wt, "checkout", "-q", "--", ".")
    (wt / "src/a b.py").write_text("ours\n")
    git(wt, "commit", "-qam", "ours")
    assert run.premerge_rebase(wt, str(patch), ["src/"]) == ["src/a b.py"]


def test_stats_report_counts_stale_workers():
    m = {"as_of": "now", "workers": 1, "spend_usd": 0, "merges_on_main": 0, "usd_per_merge": None,
         "reverts": 0, "by_kind": {"normal": {"stale": 1}}}
    text = stats.report(m, [])
    head = next(x for x in text.splitlines() if x.startswith("| worker kind"))
    row = next(x for x in text.splitlines() if x.startswith("| normal"))
    cols = [c.strip() for c in head.split("|")]
    assert "stale" in cols
    assert row.split("|")[cols.index("stale")].strip() == "1"


@pytest.mark.parametrize("prompt_path", ["", "no-such.md"])
def test_compare_run_refuses_a_missing_system_prompt_before_any_work(tmp_path, capsys, prompt_path):
    root, base = repo(tmp_path, {"src/a.py": "a\n"})
    cfg = config.load(None)
    cfg["worker"]["system_prompt"] = prompt_path
    spec = tmp_path / "set.json"
    spec.write_text(json.dumps({"base": base, "items": [], "sample": []}))
    a = argparse.Namespace(set=str(spec), work=str(tmp_path / "work"), n=1, reps=1, concurrency=1, arms="")
    assert compare.run(Ctx(root=root, cfg=cfg), a) == 1
    assert "worker.system_prompt" in capsys.readouterr().out
    assert not (tmp_path / "work").exists()


@pytest.mark.parametrize("cmd", ["cluster", "doctor"])
def test_missing_results_file_is_a_message_not_a_traceback(tmp_path, cmd):
    root, _ = repo(tmp_path, {"a": "a\n"})
    swarm = Path(__file__).resolve().parents[1] / "scripts" / "swarm.py"
    p = subprocess.run([sys.executable, "-B", str(swarm), cmd, str(tmp_path / "nope.json"), "--root", str(root)],
                       capture_output=True, text=True)
    assert p.returncode == 1
    assert "nope.json" in p.stdout + p.stderr
    assert "Traceback" not in p.stderr


def reaped(tmp_path, rows):
    ctx = Ctx(root=repo(tmp_path, {"src/a.py": "a\n"})[0])
    d = ctx.task_dir("w1") / "fanout"
    d.mkdir(parents=True)
    (d / "ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return run.reap(ctx, {"id": "w1", "status": "launched", "signature": "s"})


@pytest.mark.parametrize(("rows", "cost", "unknown"), [
    ([{"cost": 0.02, "reason": "timeout: stopped after 1500 s"}], 0.02, False),
    ([{"cost": None, "reason": "timeout: stopped after 1500 s"}], 0, True),
    ([], 0, True),   # the loop killed the runner before it wrote a row
])
def test_reap_marks_unknown_cost(tmp_path, rows, cost, unknown):
    rec = reaped(tmp_path, rows)
    assert (rec["cost_usd"], rec["cost_unknown"]) == (cost, unknown)


def test_projected_spend_prices_unknown_costs_at_the_mean():
    led = {"a": {"status": "merged", "cost_usd": 0.02, "t_done": 1}, "b": {"status": "merged", "cost_usd": 0.04, "t_done": 2},
           "k": {"status": "failed", "cost_usd": 0, "cost_unknown": True, "t_done": 3}}
    assert run.projected_spend(led) == pytest.approx(0.09)


def test_worker_reports_are_kept_grouped_and_signalled(tmp_path):
    rec = reaped(tmp_path, [{"cost": 0.01, "reason": None, "harness_problem": "No smoke command"}])
    assert rec["harness_problem"] == "No smoke command"
    led = {f"w{i}": {"id": f"w{i}", "status": "failed", "t_done": i + 1, "reason": f"r{i}",
                     "harness_problem": text} for i, text in enumerate(["No smoke command", "no  smoke command", "disk full", None])}
    assert run.harness_problems(led) == [("no smoke command", ["w0", "w1"]), ("disk full", ["w2"])]
    ctx = Ctx(root=tmp_path / "proj")
    assert any(x.startswith("HARNESS REPORTS: 3/4") for x in run.signals(ctx, led, [], 1e9))
    del led["w2"]
    assert not any(x.startswith("HARNESS REPORTS") for x in run.signals(ctx, led, [], 1e9))
