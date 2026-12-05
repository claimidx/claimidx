"""A first recall shows the kept fix; a repeat in the same episode says so in one line and never claims 'no prior art'."""

from __future__ import annotations

import io
import json
import sys

import pytest

from claimidx.cli import main
from claimidx.runwrap import after_run
from claimidx.store import Store

OUT = "Traceback (most recent call last):\nAttributeError: module 'json' has no attribute 'rc3casefp'\n"
UP, LOW, MIXED = r"C:\Users\dev\proj-tracked", r"c:\users\dev\proj-tracked", "C:/Users/dev/proj-tracked"


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("CLAIMIDX_COMMONS", "0")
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
    assert "you already solved this" in first["advice"] and "This is your own earlier fix" in first["advice"] and "no prior art" not in first["advice"]
    again = after_run(st, ["python", "t.py"], 1, OUT, cwd=LOW if cwd != LOW else UP, emit=False)  # same episode, other spelling
    assert "no prior art" not in again["advice"] and "Miss" not in again["advice"]
    assert "same failure again; your kept fix was shown above" in again["advice"] and "This is your own earlier fix" not in again["advice"]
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
    assert "same failure again; your kept fix was shown above" in again
    assert "Miss." not in again and "no prior art" not in again
