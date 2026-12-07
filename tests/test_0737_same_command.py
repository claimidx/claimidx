"""0.7.37 (2): a fix counts as a pass only when the SAME normalized command later passes."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from claimidx import env, hook
from claimidx.cli import main
from claimidx.cmdnorm import norm_command, same_command
from claimidx.store import Store

ERR = "ModuleNotFoundError: No module named 'same_cmd_mod'"


@pytest.mark.parametrize(
    "a,b",
    [
        ("pytest  -q", "pytest -q"),
        ("pytest -q 2>&1 | tail -n 20", "pytest -q"),
        ("pytest -q | tail -5", "pytest -q"),
        ("pytest -q | head", "pytest -q"),
        ('python -c "import x"', "python -c 'import x'"),
        ('ls "dir"', "ls dir"),
        ("~/bin/kraken open-orders -o json; echo EXIT:$?", "~/bin/kraken open-orders -o json"),
        ('pytest -q; echo "exit=$LASTEXITCODE"', "pytest -q"),
        ("npm test | Select-Object -Last 30", "npm test"),
        ("claimidx run -- pytest -q", "pytest -q"),
        ("pytest -q;", "pytest -q"),
    ],
)
def test_equivalent_spellings_are_one_command(a, b):
    assert norm_command(a) == norm_command(b)
    assert same_command(a, b)


@pytest.mark.parametrize(
    "a,b",
    [
        ("cd a && make", "cd b && make"),
        ('python -c "import x"', "python -c import x"),
        ("pytest -q", "pytest -x"),
        ("grep foo | sort", "grep foo"),
        ("FOO=1 pytest", "pytest"),
        ("", ""),
    ],
)
def test_different_commands_stay_different(a, b):
    assert not same_command(a, b)


def _git(tmp_path: Path) -> Path:
    tree = tmp_path / "proj"
    tree.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"]):
        subprocess.run(["git", *args], cwd=tree, check=True)
    (tree / "app.py").write_text("import same_cmd_mod\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=tree, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tree, check=True)
    return tree


def _hook(tree: Path, cmd: str, *, rc: int | None, event: str = "PostToolUse", call: str = "", out: str = "") -> str:
    passing = rc == 0 or (rc is None and event == "PostToolUse")
    resp: dict = {"stdout": out or ("ok\n" if passing else ""), "stderr": "" if passing else ERR + "\n"}
    if rc is not None:
        resp["exit_code"] = rc
    obj: dict = {"hook_event_name": event, "tool_name": "Bash", "cwd": str(tree), "tool_input": {"command": cmd}, "tool_response": resp}
    if call:
        obj["tool_use_id"] = call
    return json.dumps(obj)


def _run_hook(db: str, payload: str, monkeypatch, capsys) -> str:
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(payload))
    main(["--db", db, "hook"])
    return capsys.readouterr().out


def test_same_command_after_unrelated_commands_is_a_pass(tmp_path, monkeypatch, capsys):
    tree = _git(tmp_path)
    db = str(tmp_path / "ix.sqlite")
    _run_hook(db, _hook(tree, "python app.py", rc=1, call="t1"), monkeypatch, capsys)
    # Unrelated commands in between, one of them failing (it replaces last_failure).
    _run_hook(db, _hook(tree, "ls", rc=0, call="t2"), monkeypatch, capsys)
    _run_hook(db, _hook(tree, "node other.js", rc=1, call="t3").replace(ERR, "Error: Cannot find module 'other'"), monkeypatch, capsys)
    (tree / "app.py").write_text("print('fixed')\n", encoding="utf-8")
    out = _run_hook(db, _hook(tree, "python  app.py 2>&1 | tail -n 5", rc=0, call="t4"), monkeypatch, capsys)
    assert "CLAIMIDX fixed: `python  app.py 2>&1 | tail -n 5` now passes" in out
    assert env.pending_failure("python app.py") is None
    # last_failure still belongs to the other failing command.
    assert (env.last_failure() or {}).get("command") == "node other.js"


def test_a_different_command_passing_is_not_a_pass(tmp_path, monkeypatch, capsys):
    tree = _git(tmp_path)
    db = str(tmp_path / "ix.sqlite")
    _run_hook(db, _hook(tree, "python app.py", rc=1, call="t1"), monkeypatch, capsys)
    out = _run_hook(db, _hook(tree, "python other.py", rc=0, call="t2"), monkeypatch, capsys)
    assert "CLAIMIDX fixed" not in out
    assert env.pending_failure("python app.py") is not None


def test_the_same_call_seen_again_is_not_a_pass(tmp_path, monkeypatch, capsys):
    tree = _git(tmp_path)
    store = Store(str(tmp_path / "ix.sqlite"))
    env.remember_failure(ERR, command="python app.py", cwd=str(tree), event="PostToolUse", fp="f" * 24, extra={"call_id": "same"})
    assert hook.success_nudge(_hook(tree, "python app.py", rc=0, call="same"), store) is None
    assert hook.success_nudge(_hook(tree, "python app.py", rc=0, call="other"), store) is not None


def test_a_quick_identical_output_without_ids_is_not_a_pass(tmp_path):
    tree = _git(tmp_path)
    store = Store(str(tmp_path / "ix.sqlite"))
    payload = _hook(tree, "python app.py", rc=0, out="same output\n")
    env.remember_failure(ERR, command="python app.py", cwd=str(tree), fp="f" * 24, extra={"out_digest": hook.output_digest("same output\n")})
    assert hook.success_nudge(payload, store) is None
    env.remember_failure(ERR, command="python app.py", cwd=str(tree), fp="f" * 24, extra={"out_digest": hook.output_digest("different")})
    assert hook.success_nudge(payload, store) is not None


def test_a_nonzero_or_exitless_heuristic_event_is_not_a_pass(tmp_path):
    tree = _git(tmp_path)
    store = Store(str(tmp_path / "ix.sqlite"))
    env.remember_failure(ERR, command="python app.py", cwd=str(tree), fp="f" * 24)
    assert hook.success_nudge(_hook(tree, "python app.py", rc=2), store) is None
    assert hook.success_nudge(_hook(tree, "python app.py", rc=None, event="afterShellExecution"), store) is None
    assert hook.success_nudge(_hook(tree, "python app.py", rc=None, event="PostToolUse"), store) is not None


def test_pending_is_local_capped_and_dropped_on_fixed(tmp_path):
    for i in range(40):
        env.remember_failure(ERR, command=f"cmd{i}", cwd=str(tmp_path), fp="f" * 24)
    data = json.loads(env.pending_failures_path().read_text(encoding="utf-8"))
    assert len(data) == 32 and "cmd39" in data and "cmd0" not in data
    assert env.pending_failures_path().parent == env.last_failure_path().parent
    env.remember_failure(ERR, command="cmd39", cwd=str(tmp_path), event="fixed", fp="f" * 24, extra={"nudged": True})
    assert env.pending_failure("cmd39") is None


def test_run_path_uses_the_same_rule(tmp_path):
    from claimidx.runwrap import after_run

    tree = _git(tmp_path)
    store = Store(str(tmp_path / "ix.sqlite"))
    after_run(store, ["python", "app.py"], 1, ERR + "\n", cwd=str(tree), emit=False)
    after_run(store, ["ls"], 0, "", cwd=str(tree), emit=False)
    after_run(store, ["python", "other.py"], 1, "Error: other boom\n", cwd=str(tree), emit=False)
    out = after_run(store, ["python", "app.py"], 0, "ok\n", cwd=str(tree), emit=False)
    assert out.get("nudge") is True
    assert (env.last_failure() or {}).get("command") == "python other.py"


def test_a_consumed_failure_is_not_pending_any_more(tmp_path):
    """`claim --yes` and a held `apply` forget the failure; its pending entry goes with it (no late "fixed")."""
    env.remember_failure(ERR, command="python app.py", cwd=str(tmp_path), fp="f" * 24)
    assert env.pending_failure("python app.py") is not None
    env.forget_failure()
    assert env.pending_failure("python app.py") is None and env.last_failure() is None
