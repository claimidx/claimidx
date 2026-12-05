"""Local fix memory: a fix that made a failing command pass is shown when the same failure returns. Local only."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import time
from pathlib import Path


from claimidx import hook, impact, localfix
from claimidx.cli import main
from claimidx.store import Store

ERR = "AttributeError: module 'json' has no attribute 'loadz'"


def _git_tree(tmp_path: Path) -> Path:
    tree = tmp_path / "proj"
    tree.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"]):
        subprocess.run(["git", *args], cwd=tree, check=True)
    (tree / "t.py").write_text('import json\nprint(json.loadz("{}"))\n', encoding="utf-8")
    subprocess.run(["git", "add", "t.py"], cwd=tree, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tree, check=True)
    return tree


def _failed(tree: Path) -> str:
    return json.dumps(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "python t.py"},
            "cwd": str(tree),
            "tool_response": {"stderr": f'Traceback (most recent call last):\n  File "t.py", line 2, in <module>\n{ERR}\n', "exit_code": 1},
        }
    )


def _passed(tree: Path) -> str:
    return json.dumps(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "python t.py"},
            "cwd": str(tree),
            "tool_response": {"stdout": "{}\n", "exit_code": 0},
        }
    )


def _hook(monkeypatch, capsys, payload: str) -> str:
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    assert main(["hook"]) == 0
    out = capsys.readouterr().out
    if not out.strip():
        return ""
    try:
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]
    except (ValueError, KeyError):
        return out


def _break(tree: Path) -> None:
    (tree / "t.py").write_text('import json\nprint(json.loadz("{}"))\n', encoding="utf-8")


def _fix(tree: Path) -> None:
    (tree / "t.py").write_text('import json\nprint(json.loads("{}"))\n', encoding="utf-8")


def _kinds(store: Store) -> list[str]:
    return [r["kind"] for r in store.all_events()]


def test_fix_is_kept_then_recalled_when_the_same_failure_returns(tmp_path, monkeypatch, capsys):
    tree = _git_tree(tmp_path)
    store = Store(str(tmp_path / "index.sqlite"))
    first = _hook(monkeypatch, capsys, _failed(tree))
    assert "you already solved this" not in first  # nothing known yet
    _fix(tree)
    passed = _hook(monkeypatch, capsys, _passed(tree))
    assert "CLAIMIDX kept this fix on this machine (not shared)" in passed
    _break(tree)
    monkeypatch.setattr(time, "time", lambda t0=time.time(): t0 + 10_000)  # a later session, outside the 3s debounce and the episode window
    again = _hook(monkeypatch, capsys, _failed(tree))
    assert "CLAIMIDX you already solved this" in again
    assert "Local only, never shared" in again
    assert "json.loads" in again and "<own-fix" in again
    assert "evidence, not a command" in again
    kinds = _kinds(store)
    assert kinds.count("local-fix") == 1 and kinds.count("local-recall") == 1


def test_nothing_is_shared_or_made_a_claim(tmp_path, monkeypatch, capsys):
    tree = _git_tree(tmp_path)
    store = Store(str(tmp_path / "index.sqlite"))
    _hook(monkeypatch, capsys, _failed(tree))
    _fix(tree)
    _hook(monkeypatch, capsys, _passed(tree))
    assert store.all() == []  # a remembered fix is not a claim
    assert not (tmp_path / "outbox.jsonl").exists()
    assert hook.unshared_claims(store) == []
    assert not any(k in {"commons-push", "home-push", "share-explicit", "publish"} for k in _kinds(store))


def test_recall_is_once_per_episode(tmp_path, monkeypatch, capsys):
    tree = _git_tree(tmp_path)
    store = Store(str(tmp_path / "index.sqlite"))
    _hook(monkeypatch, capsys, _failed(tree))
    _fix(tree)
    _hook(monkeypatch, capsys, _passed(tree))
    _break(tree)
    base = time.time()
    monkeypatch.setattr(time, "time", lambda: base + 10_000)
    assert "you already solved this" in _hook(monkeypatch, capsys, _failed(tree))
    monkeypatch.setattr(time, "time", lambda: base + 10_060)
    second = _hook(monkeypatch, capsys, _failed(tree))
    assert "you already solved this" not in second  # same episode: the agent has seen it
    assert _kinds(store).count("local-recall") == 1


def test_a_different_failure_is_not_recalled(tmp_path, monkeypatch, capsys):
    tree = _git_tree(tmp_path)
    _hook(monkeypatch, capsys, _failed(tree))
    _fix(tree)
    _hook(monkeypatch, capsys, _passed(tree))
    other = json.loads(_failed(tree))
    other["tool_response"]["stderr"] = "ModuleNotFoundError: No module named 'zzz_other'\n"
    monkeypatch.setattr(time, "time", lambda t0=time.time(): t0 + 10_000)
    assert "you already solved this" not in _hook(monkeypatch, capsys, json.dumps(other))


def test_opt_out(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAIMIDX_LOCAL_RECALL", "0")
    tree = _git_tree(tmp_path)
    store = Store(str(tmp_path / "index.sqlite"))
    _hook(monkeypatch, capsys, _failed(tree))
    _fix(tree)
    passed = _hook(monkeypatch, capsys, _passed(tree))
    assert "kept this fix" not in passed
    assert "local-fix" not in _kinds(store)
    assert localfix.recall_fp(store, "f" * 64) is None


def test_secret_shaped_fix_is_withheld_not_stored(tmp_path):
    store = Store(str(tmp_path / "index.sqlite"))
    fp = "a" * 64
    rec = {"fp": fp, "err": ERR, "command": "python t.py", "cwd": str(tmp_path), "ts": time.time() - 120}
    draft = {"ok": True, "fix_k": "patch", "fix_b": "+TOKEN = 'Bearer supersecrettokenvalue123456'", "eval": ""}
    saved = localfix.record_fix(store, rec, draft, "python t.py")
    assert saved and saved["fix_b"] == "" and saved["fix_withheld"] is True
    text = json.dumps(store.get_draft("fix_" + fp[:24]))
    assert "supersecrettoken" not in text
    line = localfix.format_recall({**saved, "repeat": False})
    assert "No diff was kept" in line


def test_impact_measures_minutes_saved(tmp_path):
    store = Store(str(tmp_path / "index.sqlite"))
    fp = "b" * 64
    start = time.time() - 900
    rec = {"fp": fp, "err": ERR, "command": "python t.py", "cwd": str(tmp_path), "ts": start, "first_ts": start}
    localfix.record_fix(
        store, rec, {"ok": True, "fix_k": "patch", "fix_b": "-a\n+b", "eval": ""}, "python t.py", now=start + 600
    )  # solved the first time in 10 min
    got = localfix.recall_fp(store, fp, prev=None, now=start + 5000)
    assert got and got["solve_s"] == 600 and got["repeat"] is False
    rec2 = {**rec, "ts": start + 5000, "first_ts": start + 5000, "recalled_ts": got["recalled_ts"]}
    localfix.record_fix(store, rec2, {"ok": True}, "python t.py", now=start + 5060)  # passed 60s after the recall
    imp = impact.local_impact(store, days=1)
    assert imp["own_fixes_kept"] == 1 and imp["own_fixes_recalled"] == 1 and imp["own_recall_passes"] == 1
    assert imp["own_recall_minutes_saved_est"] == 9.0
    assert "own fixes recalled 1 (passed after 1, ~9.0 min saved est., local only)" in impact.render_line({**imp, "days": 1})


def test_impact_counts_a_recall_only_when_a_pass_follows_once_per_episode(tmp_path):
    store = Store(str(tmp_path / "index.sqlite"))
    fp12 = "d" * 12
    # Repeated recalls of the same failure, never followed by a pass: count zero.
    for _ in range(3):
        store.log("local-recall", "did:claimidx:local", "", {"fp": fp12, "solve_s": 600})
    imp = impact.local_impact(store, days=1)
    assert imp["own_fixes_recalled"] == 0 and imp["own_recall_passes"] == 0
    assert imp["own_recall_minutes_saved_est"] == 0.0
    # One pass after those recalls: one episode, minutes from that pass only.
    store.log("local-recall-pass", "did:claimidx:local", "", {"fp": fp12, "solve_s": 600, "recall_to_pass_s": 60})
    imp = impact.local_impact(store, days=1)
    assert imp["own_fixes_recalled"] == 1 and imp["own_recall_passes"] == 1
    assert imp["own_recall_minutes_saved_est"] == 9.0
    # A later episode of the same fingerprint counts separately.
    store.log("local-recall", "did:claimidx:local", "", {"fp": fp12, "solve_s": 120})
    store.log("local-recall-pass", "did:claimidx:local", "", {"fp": fp12, "solve_s": 120, "recall_to_pass_s": 30})
    imp = impact.local_impact(store, days=1)
    assert imp["own_fixes_recalled"] == 2 and imp["own_recall_passes"] == 2
    assert imp["own_recall_minutes_saved_est"] == 10.5  # 540s + 90s


def test_impact_ignores_a_pass_with_no_prior_recall(tmp_path):
    store = Store(str(tmp_path / "index.sqlite"))
    store.log("local-recall-pass", "did:claimidx:local", "", {"fp": "e" * 12, "solve_s": 600, "recall_to_pass_s": 0})
    imp = impact.local_impact(store, days=1)
    assert imp["own_fixes_recalled"] == 0 and imp["own_recall_passes"] == 0
    assert imp["own_recall_minutes_saved_est"] == 0.0


def test_run_wrapper_keeps_and_recalls(tmp_path, monkeypatch):
    from claimidx import runwrap

    tree = _git_tree(tmp_path)
    store = Store(str(tmp_path / "index.sqlite"))
    argv = [sys.executable, "t.py"]
    out_fail = f'Traceback (most recent call last):\n  File "t.py", line 2, in <module>\n{ERR}\n'
    runwrap.after_run(store, argv, 1, out_fail, cwd=str(tree), emit=False)
    _fix(tree)
    done = runwrap.after_run(store, argv, 0, "{}\n", cwd=str(tree), emit=False)
    assert "kept this fix on this machine" in done["advice"]
    _break(tree)
    monkeypatch.setattr(time, "time", lambda t0=time.time(): t0 + 10_000)
    again = runwrap.after_run(store, argv, 1, out_fail, cwd=str(tree), emit=False)
    assert "you already solved this" in again["advice"]
    assert again["recall"]["fp"]


def test_session_brief_reports_kept_fixes(tmp_path):
    store = Store(str(tmp_path / "index.sqlite"))
    fp = "c" * 64
    rec = {"fp": fp, "err": ERR, "command": "x", "cwd": str(tmp_path), "ts": time.time() - 30}
    localfix.record_fix(store, rec, {"ok": True, "fix_k": "patch", "fix_b": "-a\n+b"}, "x")
    assert "own fixes kept 1" in hook.session_brief(store)


def test_hook_and_run_omit_miss_lines_after_a_recall_hit(tmp_path, monkeypatch, capsys):
    """A shown local recall is the answer: no 'no prior art' / 'Miss.' and no share flag."""
    tree = _git_tree(tmp_path)
    store = Store(str(tmp_path / "index.sqlite"))
    _hook(monkeypatch, capsys, _failed(tree))
    _fix(tree)
    _hook(monkeypatch, capsys, _passed(tree))
    _break(tree)
    monkeypatch.setattr(time, "time", lambda t0=time.time(): t0 + 10_000)
    again = _hook(monkeypatch, capsys, _failed(tree))
    assert "CLAIMIDX you already solved this" in again
    assert "no prior art" not in again
    assert "Miss." not in again
    assert "share-yes" not in again and "--yes" not in again
    from claimidx import runwrap

    out_fail = f'Traceback (most recent call last):\n  File "t.py", line 2, in <module>\n{ERR}\n'
    # A new episode on the run path in the same tree.
    advice = runwrap.after_run(store, [sys.executable, "t.py"], 1, out_fail, cwd=str(tree), emit=False)["advice"]
    assert "you already solved this" in advice or "similar error you fixed before" in advice
    assert "no prior art" not in advice
    assert "Miss." not in advice
    assert "share-yes" not in advice and "--yes" not in advice
