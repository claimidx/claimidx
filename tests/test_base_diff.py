"""Kept fix covers commits made between the failure and the pass (base recorded at failure time)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

from claimidx import localfix
from claimidx.cli import main
from claimidx.env import last_failure
from claimidx.store import Store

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


def _kept(db: str) -> dict:
    rows = [d for d in Store(db).iter_drafts("fix_") if d.get("kind") == "local_fix"]
    assert len(rows) == 1
    return rows[0]


def test_base_is_recorded_at_failure_and_carried_across_retries(tmp_path, monkeypatch, capsys):
    r = _repo(tmp_path)
    db = str(tmp_path / "i.sqlite")
    head0 = _git(r, "rev-parse", "HEAD").strip()
    _hook(db, r, False, monkeypatch, capsys)
    assert last_failure()["base"] == head0
    (r / "x.txt").write_text("1", encoding="utf-8")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "wip")
    monkeypatch.setattr("time.time", lambda t=__import__("time").time: t() + 10)  # past the 3 s duplicate window
    _hook(db, r, False, monkeypatch, capsys)
    assert last_failure()["base"] == head0  # same episode keeps the first failure's base


def test_commit_between_failure_and_pass_is_kept(tmp_path, monkeypatch, capsys):
    r = _repo(tmp_path)
    db = str(tmp_path / "i.sqlite")
    _hook(db, r, False, monkeypatch, capsys)
    (r / "app.py").write_text("import json\nprint(json.loads('{}'))\n", encoding="utf-8")
    _git(r, "commit", "-qam", "fix")
    (r / "extra.py").write_text("Y = 2\n", encoding="utf-8")  # untracked, still part of the fix
    out = _hook(db, r, True, monkeypatch, capsys)
    assert "Kept locally. Sharing is optional: claimidx share --help" in out
    fix = _kept(db)["fix_b"]
    assert "+print(json.loads('{}'))" in fix and "-print(json.loadz('{}'))" in fix and "new file extra.py" in fix
    assert _kept(db)["fix_k"] == "patch"


def test_binary_change_in_a_commit_stays_a_one_liner(tmp_path, monkeypatch, capsys):
    r = _repo(tmp_path)
    db = str(tmp_path / "i.sqlite")
    _hook(db, r, False, monkeypatch, capsys)
    (r / "data.bin").write_bytes(b"\x00\x09\x07")
    _git(r, "commit", "-qam", "bin")
    _hook(db, r, True, monkeypatch, capsys)
    fix = _kept(db)["fix_b"]
    assert "Binary files a/data.bin and b/data.bin differ" in fix and "\\x09" not in fix


def test_secret_in_a_commit_withholds_the_fix(tmp_path, monkeypatch, capsys):
    r = _repo(tmp_path)
    db = str(tmp_path / "i.sqlite")
    _hook(db, r, False, monkeypatch, capsys)
    (r / "cfg.py").write_text("TOKEN = 'ghp_" + "A" * 36 + "'\n", encoding="utf-8")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "cfg")
    _hook(db, r, True, monkeypatch, capsys)
    row = _kept(db)
    assert row["fix_b"] == "" and row["fix_withheld"] is True


def test_amended_base_falls_back_to_the_working_tree(tmp_path, monkeypatch, capsys):
    r = _repo(tmp_path)
    db = str(tmp_path / "i.sqlite")
    _hook(db, r, False, monkeypatch, capsys)
    base = last_failure()["base"]
    (r / "app.py").write_text("import json\nprint(json.loads('{}'))\n", encoding="utf-8")
    _git(r, "commit", "-qa", "--amend", "-m", "amended")  # the base commit is gone from the branch
    assert localfix.base_state(str(r), base) == "gone"
    (r / "extra.py").write_text("Z = 3\n", encoding="utf-8")
    _hook(db, r, True, monkeypatch, capsys)
    fix = _kept(db)["fix_b"]
    assert "new file extra.py" in fix  # working tree vs the amended HEAD
    assert "loadz" not in fix  # no diff against the unrelated old commit


def test_rebased_base_falls_back_without_a_fake_diff(tmp_path, monkeypatch, capsys):
    r = _repo(tmp_path)
    _git(r, "checkout", "-q", "-b", "feature")
    (r / "wip.txt").write_text("w", encoding="utf-8")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "wip")  # the failure happens with HEAD on this commit
    db = str(tmp_path / "i.sqlite")
    _hook(db, r, False, monkeypatch, capsys)
    base = last_failure()["base"]
    (r / "app.py").write_text("import json\nprint(json.loads('{}'))\n", encoding="utf-8")
    _git(r, "commit", "-qam", "fix")
    _git(r, "checkout", "-q", "main")
    (r / "upstream.txt").write_text("u", encoding="utf-8")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "upstream")
    _git(r, "checkout", "-q", "feature")
    _git(r, "rebase", "-q", "main")  # wip and fix get new hashes: the base is no longer an ancestor
    assert localfix.base_state(str(r), base) == "gone"
    _hook(db, r, True, monkeypatch, capsys)
    row = _kept(db)
    assert "upstream.txt" not in row["fix_b"] and "wip.txt" not in row["fix_b"]  # no diff against an unrelated commit
    assert row["kind"] == "local_fix"


def test_unreachable_base_object_and_no_git(tmp_path):
    r = _repo(tmp_path)
    bogus = "0123456789abcdef0123456789abcdef01234567"
    assert localfix.base_state(str(r), bogus) == "gone"
    assert localfix.local_tree_diff(str(r), bogus) == ""  # clean tree, bogus base: no crash, no fake diff
    (r / "n.py").write_text("A = 1\n", encoding="utf-8")
    assert localfix.local_tree_diff(str(r), bogus) == "new file n.py\n+A = 1"
    plain = tmp_path / "plain"
    plain.mkdir()
    assert localfix.base_head(str(plain)) == "none" and localfix.base_state(str(plain), bogus) == "gone"
    assert localfix.local_tree_diff(str(plain), bogus) == ""
    assert localfix.base_state(str(r), None) == "none" and localfix.base_state(str(r), "none") == "none"


def test_unborn_branch_records_none(tmp_path, monkeypatch, capsys):
    r = tmp_path / "u"
    r.mkdir()
    _git(r, "init", "-q")
    assert localfix.base_head(str(r)) == "none"
    (r / "app.py").write_text("import json\nprint(json.loadz('{}'))\n", encoding="utf-8")
    db = str(tmp_path / "i.sqlite")
    _hook(db, r, False, monkeypatch, capsys)
    assert last_failure()["base"] == "none"
    (r / "app.py").write_text("import json\nprint(json.loads('{}'))\n", encoding="utf-8")
    _hook(db, r, True, monkeypatch, capsys)  # no crash; kept with whatever the draft had
    assert _kept(db)["kind"] == "local_fix"


def test_claimidx_run_path_keeps_a_commit_between(tmp_path):
    r = _repo(tmp_path)
    db = str(tmp_path / "i.sqlite")
    argv = ["--db", db, "run", "--cwd", str(r), "--", sys.executable, "app.py"]
    assert main(argv) == 1
    (r / "app.py").write_text("import json\nprint(json.loads('{}'))\n", encoding="utf-8")
    _git(r, "commit", "-qam", "fix")
    assert main(argv) == 0
    assert "+print(json.loads('{}'))" in _kept(db)["fix_b"]
