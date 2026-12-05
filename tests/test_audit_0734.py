"""0.7.34 audit fixes: local diff for new/staged/renamed files, corrupt index fail-open, synced-record matching."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from claimidx import localfix, mcp_server, privsync
from claimidx.cli import main
from claimidx.store import Store


def _git(cwd: Path, *a: str) -> None:
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)


def _repo(tmp_path: Path) -> Path:
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "a@b")
    _git(r, "config", "user.name", "a")
    (r / "app.py").write_text("import json\n", encoding="utf-8")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "i")
    return r


def _keep(st: Store, r: Path) -> dict:
    rec = {"fp": "e" * 40, "err": "AttributeError: x", "command": "python app.py", "cwd": str(r), "first_ts": 1.0}
    saved = localfix.record_fix(st, rec, {"ok": True, "fix_b": "", "fix_k": "", "eval": "python app.py"}, "python app.py")
    assert saved
    return saved


def test_new_untracked_file_is_kept_but_noise_and_dotenv_are_not(tmp_path):
    r = _repo(tmp_path)
    (r / "helper.py").write_text("X = 1\n", encoding="utf-8")
    (r / ".env").write_text("A=1\n", encoding="utf-8")
    (r / "__pycache__").mkdir()
    (r / "__pycache__" / "a.pyc").write_bytes(b"\0")
    saved = _keep(Store(tmp_path / "i.sqlite"), r)
    assert saved["fix_b"] == "new file helper.py\n+X = 1" and saved["fix_k"] == "patch"


def test_staged_and_renamed_changes_are_kept(tmp_path):
    r = _repo(tmp_path)
    _git(r, "mv", "app.py", "main.py")
    saved = _keep(Store(tmp_path / "i.sqlite"), r)
    assert "rename from app.py" in saved["fix_b"] and "rename to main.py" in saved["fix_b"]


def test_secret_in_new_file_withholds_the_fix(tmp_path):
    r = _repo(tmp_path)
    (r / "cfg.py").write_text("TOKEN = 'ghp_" + "A" * 36 + "'\n", encoding="utf-8")
    saved = _keep(Store(tmp_path / "i.sqlite"), r)
    assert saved["fix_b"] == "" and saved["fix_withheld"] is True


def test_guessed_pin_for_a_local_module_prefers_the_real_change(tmp_path):
    r = _repo(tmp_path)
    (r / "helperx.py").write_text("X = 1\n", encoding="utf-8")
    rec = {"fp": "f" * 40, "err": "ModuleNotFoundError: No module named 'helperx'", "command": "python app.py", "cwd": str(r), "first_ts": 1.0}
    draft = {"ok": True, "fix_b": "helperx", "fix_k": "pin", "inferred": {"fix_b": "pin for claimed target"}}
    saved = localfix.record_fix(Store(tmp_path / "i.sqlite"), rec, draft, "python app.py")
    assert saved and saved["fix_b"].startswith("new file helperx.py")


@pytest.fixture
def corrupt_db(tmp_path):
    db = tmp_path / "bad.sqlite"
    db.write_bytes(b"not a database" * 50)
    return str(db)


def test_corrupt_index_run_still_runs_the_command(corrupt_db, tmp_path, capsys):
    rc = main(["--db", corrupt_db, "run", "--cwd", str(tmp_path), "--", sys.executable, "-c", "raise SystemExit(3)"])
    assert rc == 3
    assert "local index unreadable" in capsys.readouterr().err


def test_corrupt_index_hook_exits_zero(corrupt_db, monkeypatch, capsys):
    payload = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "x"},
        "tool_response": {"stderr": "ValueError: boom\n", "exit_code": 1},
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert main(["--db", corrupt_db, "hook"]) == 0


def test_corrupt_index_recall_capture_forget_rc2_and_doctor_says_how_to_recover(corrupt_db, capsys):
    for argv in (["recall", "ValueError: x"], ["capture", "ValueError: x", "--fix", "+a"], ["forget", "--all"]):
        assert main(["--db", corrupt_db, *argv, "--fmt", "json"]) == 2
        assert json.loads(capsys.readouterr().out)["reason"] == "error"
    assert main(["--db", corrupt_db, "doctor", "--fmt", "json"]) == 1
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is False and "aside" in doc["recovery"]


def test_mcp_survives_an_unreadable_index():
    st = mcp_server._UnreadableStore("local index unreadable (x)")
    with pytest.raises(RuntimeError, match="unreadable"):
        st.get_draft("a")


def test_synced_record_never_matches_by_error_text(tmp_path, monkeypatch):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    st = Store(tmp_path / "i.sqlite")
    err = "ValueError: thing went wrong here"
    st.put_draft(
        localfix._rid("f" * 40),
        "f" * 40,
        {"kind": localfix.KIND, "fp": "f" * 40, "err": err, "cwd": "proj", "fix_b": "+x", "ts": "2026", "synced": True},
        "2026",
    )
    monkeypatch.chdir(tmp_path / "repo")
    assert localfix.recall_fp(st, "0" * 40, err=err, cwd=str(tmp_path / "repo")) is None
    assert localfix.recall_fp(st, "f" * 40)  # fingerprint still recalls it
    assert localfix.forget(repo=str(tmp_path / "repo"), store=st)["forgotten"] == []


def test_basename_handles_windows_paths_on_any_os():
    assert localfix._base_any(r"C:\Users\joe\proj") == "proj"
    assert localfix._base_any("/home/joe/proj/") == "proj"
    line = localfix.format_recall({"cwd": r"C:\Users\joe\proj", "ts": "2026-01-01T00:00:00+00:00", "fix_b": "+x"})
    assert "in proj" in line and "Users" not in line


def test_private_sync_init_twice_refuses_and_a_locked_file_is_skipped(tmp_path, monkeypatch):
    shared = tmp_path / "s"
    shared.mkdir()
    privsync.init(str(shared), "a")
    with pytest.raises(privsync.SyncError):
        privsync.init(str(shared), "a")
    st = Store(tmp_path / "i.sqlite")
    st.put_draft(localfix._rid("a" * 40), "a" * 40, {"kind": localfix.KIND, "fp": "a" * 40, "fix_b": "+x", "cwd": "/p", "ts": "2026"}, "2026")

    real = privsync.os.replace

    def locked(src, dst):
        if str(dst).endswith(".bin"):
            raise PermissionError("in use")
        return real(src, dst)

    monkeypatch.setattr(privsync.os, "replace", locked)
    assert privsync.run(st)["exported"] == 0
    assert not list(shared.rglob("*.tmp"))
