"""A repeat of a recalled failure never says 'no prior art', from any spelling of the cwd; CLAIMIDX_DEBUG shows the lookup keys."""

from __future__ import annotations

import io
import json
import os
import sys
import types

import pytest

from claimidx import loopkey
from claimidx.cli import main
from claimidx.loopkey import canon_path
from claimidx.runwrap import after_run
from claimidx.store import Store

OUT = "Traceback (most recent call last):\nAttributeError: module 'json' has no attribute 'rc3casefp'\n"
UP, LOW, MIXED = r"C:\Users\dev\proj-tracked", r"c:\users\dev\proj-tracked", "C:/Users/dev/proj-tracked"


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("CLAIMIDX_COMMONS", "0")
    monkeypatch.delenv("CLAIMIDX_DEBUG", raising=False)
    monkeypatch.delenv("CLAIMIDX_LOCAL_RECALL", raising=False)


def _keep(store, cwd=UP):
    after_run(store, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)
    got = after_run(store, ["python", "t.py"], 0, "ok", cwd=cwd, emit=False)
    assert "kept this fix" in (got.get("advice") or "")


@pytest.mark.parametrize("cwd", [LOW, MIXED, UP])
def test_run_recalls_then_repeat_is_not_a_miss(tmp_path, cwd):
    st = Store(tmp_path / "ix.sqlite")
    _keep(st)
    first = after_run(st, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)
    assert "you already solved this" in first["advice"] and "no prior art" not in first["advice"]
    again = after_run(st, ["python", "t.py"], 1, OUT, cwd=LOW if cwd != LOW else UP, emit=False)  # same episode, other spelling
    assert "no prior art" not in again["advice"] and "Miss" not in again["advice"]
    assert "same failure as the fix recalled earlier" in again["advice"]
    assert again["recall"]["repeat"] is True


def _hook(db, cwd, ok, monkeypatch, capsys):
    payload = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "python t.py"},
        "cwd": cwd,
        "tool_response": {"stdout": "ok\n", "exit_code": 0} if ok else {"stderr": OUT, "exit_code": 1},
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert main(["--db", db, "hook"]) == 0
    return capsys.readouterr().out


def test_hook_path_recalls_from_lowercase_and_repeat_is_not_a_miss(tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "ix.sqlite")
    _hook(db, UP, False, monkeypatch, capsys)
    _hook(db, UP, True, monkeypatch, capsys)  # keep
    t0 = __import__("time").time()
    monkeypatch.setattr("time.time", lambda: t0 + 10)
    first = _hook(db, LOW, False, monkeypatch, capsys)
    assert "you already solved this" in first and "Miss." not in first
    monkeypatch.setattr("time.time", lambda: t0 + 20)
    again = _hook(db, MIXED, False, monkeypatch, capsys)
    assert "same failure as the fix recalled earlier" in again
    assert "Miss." not in again and "no prior art" not in again


def test_debug_line_shows_the_lookup_keys(tmp_path, monkeypatch):
    st = Store(tmp_path / "ix.sqlite")
    _keep(st)
    monkeypatch.setenv("CLAIMIDX_DEBUG", "1")
    got = after_run(st, ["python", "t.py"], 1, OUT, cwd=LOW, emit=False)
    line = got["debug"]
    assert line.startswith("CLAIMIDX debug recall: ")
    info = json.loads(line.split(": ", 1)[1])
    assert info["canon_cwd"] == canon_path(UP) == canon_path(MIXED)
    assert info["exact_record"] is True and info["result"] == "fingerprint" and info["repeat"] is False
    assert info["kept"][0]["same_repo"] is True and info["kept"][0]["canon"] == canon_path(UP)
    assert info["repo_root"] == canon_path(UP)
    monkeypatch.delenv("CLAIMIDX_DEBUG")
    assert "debug" not in after_run(st, ["python", "t.py"], 1, OUT, cwd=UP, emit=False)


def test_canon_path_applies_case_fold_after_the_real_resolve(monkeypatch):
    """On Windows realpath may return the on-disk case or the input case; the comparison form is the same either way."""
    for resolved in (lambda p: p.upper(), lambda p: p.lower(), lambda p: p):
        shim = types.SimpleNamespace(
            name="nt",
            path=types.SimpleNamespace(**{k: getattr(os.path, k) for k in dir(os.path) if not k.startswith("__")}),
            environ=os.environ,
            getcwd=lambda: UP,
        )
        shim.path.realpath = resolved
        monkeypatch.setattr(loopkey, "os", shim)
        assert canon_path(LOW) == canon_path(UP) == canon_path(MIXED) == r"c:\users\dev\proj-tracked"


def test_git_toplevel_in_forward_slashes_and_disk_case_matches(tmp_path, monkeypatch):
    """A git toplevel like 'C:/Users/X/proj' compares equal to a cwd of 'c:\\users\\x\\proj'."""
    from claimidx import localfix

    assert localfix.same_repo(r"c:\users\x\proj", "C:/Users/X/proj")
    assert localfix.same_repo("C:/Users/X/proj/", r"c:\users\x\proj\sub\..")
    assert not localfix.same_repo(r"c:\users\x\proj", "C:/Users/X/proj2")
