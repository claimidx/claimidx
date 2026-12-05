"""Plugin + `claimidx init` hooks both fire for one failure: the second run logs no second ask, recall or loop try."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

from claimidx.cli import main
from claimidx.store import Store

ERR = "AttributeError: module 'json' has no attribute 'loadz'"


def _repo(tmp_path: Path) -> Path:
    r = tmp_path / "r"
    r.mkdir()
    for a in (["init", "-q"], ["config", "user.email", "a@b"], ["config", "user.name", "a"]):
        subprocess.run(["git", *a], cwd=r, check=True)
    (r / "app.py").write_text("import json\nprint(json.loadz('{}'))\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=r, check=True)
    subprocess.run(["git", "commit", "-qm", "i"], cwd=r, check=True)
    return r


def _fire(db: str, payload: dict, monkeypatch, capsys) -> str:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert main(["--db", db, "hook"]) == 0
    return capsys.readouterr().out


def _count(db: str, kind: str) -> int:
    with Store(db)._conn() as con:
        return int(con.execute("SELECT COUNT(*) FROM events WHERE kind=?", (kind,)).fetchone()[0])


def test_duplicate_failure_hook_logs_one_ask(tmp_path, monkeypatch, capsys):
    r = _repo(tmp_path)
    db = str(tmp_path / "i.sqlite")
    payload = {
        "hook_event_name": "PostToolUseFailure",
        "tool_name": "Bash",
        "tool_input": {"command": "python app.py"},
        "cwd": str(r),
        "tool_response": {"stderr": f'Traceback (most recent call last):\n  File "app.py", line 2, in <module>\n{ERR}\n', "exit_code": 1},
    }
    first = _fire(db, payload, monkeypatch, capsys)
    second = _fire(db, payload, monkeypatch, capsys)  # the other installed hook, same instant
    assert first.strip() and second.strip() == ""
    assert _count(db, "ask") == 1
    with Store(db)._conn() as con:
        tries = con.execute("SELECT tries FROM loop_entries").fetchall()
    assert [t[0] for t in tries] == [1]


def test_a_real_retry_after_the_window_is_still_logged(tmp_path, monkeypatch, capsys):
    r = _repo(tmp_path)
    db = str(tmp_path / "i.sqlite")
    payload = {
        "hook_event_name": "PostToolUseFailure",
        "tool_name": "Bash",
        "tool_input": {"command": "python app.py"},
        "cwd": str(r),
        "tool_response": {"stderr": f'Traceback (most recent call last):\n  File "app.py", line 2, in <module>\n{ERR}\n', "exit_code": 1},
    }
    _fire(db, payload, monkeypatch, capsys)
    import time

    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 30)
    _fire(db, payload, monkeypatch, capsys)
    assert _count(db, "ask") == 2
