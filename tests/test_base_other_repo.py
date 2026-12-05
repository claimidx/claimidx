"""The failure's base commit is per fingerprint AND repo: a clone elsewhere hitting the same failure does not inherit it."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

from claimidx.cli import main
from claimidx.env import last_failure

ERR = "AttributeError: module 'json' has no attribute 'loadz'"


def _git(cwd: Path, *a: str) -> str:
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _repo(tmp_path: Path) -> Path:
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "config", "user.email", "a@b")
    _git(r, "config", "user.name", "a")
    (r / "app.py").write_text("import json\nprint(json.loadz('{}'))\n", encoding="utf-8")
    (r / "data.bin").write_bytes(b"\x00\x01")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "init")
    return r


def _hook(db: str, r: Path, ok: bool, monkeypatch, capsys) -> str:
    payload = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "python app.py"},
        "cwd": str(r),
        "tool_response": (
            {"stdout": "{}\n", "exit_code": 0}
            if ok
            else {"stderr": f'Traceback (most recent call last):\n  File "app.py", line 2, in <module>\n{ERR}\n', "exit_code": 1}
        ),
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert main(["--db", db, "hook"]) == 0
    return capsys.readouterr().out


def test_same_failure_in_another_repo_gets_that_repos_own_base(tmp_path, monkeypatch, capsys):
    a = _repo(tmp_path)
    b = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(a), str(b))
    (b / "other.txt").write_text("b only", encoding="utf-8")
    _git(b, "config", "user.email", "a@b")
    _git(b, "config", "user.name", "a")
    _git(b, "add", ".")
    _git(b, "commit", "-qm", "b-only")
    head_a, head_b = _git(a, "rev-parse", "HEAD").strip(), _git(b, "rev-parse", "HEAD").strip()
    assert head_a != head_b
    db = str(tmp_path / "i.sqlite")
    _hook(db, a, False, monkeypatch, capsys)
    assert last_failure()["base"] == head_a
    monkeypatch.setattr("time.time", lambda t=__import__("time").time: t() + 10)
    _hook(db, b, False, monkeypatch, capsys)  # same fingerprint, a different repo, within the episode window
    assert last_failure()["base"] == head_b
    monkeypatch.setattr("time.time", lambda t=__import__("time").time: t() + 20)
    _hook(db, b, False, monkeypatch, capsys)  # and a retry in b keeps b's base
    assert last_failure()["base"] == head_b


def test_forget_refuses_two_selectors(tmp_path, capsys):
    db = str(tmp_path / "i.sqlite")
    assert main(["--db", db, "forget", "--all", "--repo", str(tmp_path)]) == 2
    assert "pick one" in capsys.readouterr().err
    assert main(["--db", db, "forget", "deadbeef", "--all", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "bad-input"
