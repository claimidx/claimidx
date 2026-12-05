"""Loop digest counts untracked, non-ignored files: a fix that only adds a file is a changed tree."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from claimidx import loopkey
from claimidx.cli import main
from claimidx.loopkey import artifact_digest


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _repo(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "t@example.com")
    _git(r, "config", "user.name", "t")
    (r / "app.py").write_text("import helper\nprint(helper.X)\n", encoding="utf-8")
    (r / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "init")
    return r


def test_untracked_file_changes_digest_and_ignored_or_cache_does_not(tmp_path):
    r = _repo(tmp_path)
    cmd = f"{sys.executable} app.py"
    d0 = artifact_digest(cmd, str(r))
    assert d0 and artifact_digest(cmd, str(r)) == d0
    (r / "ignored").mkdir()
    (r / "ignored" / "x.txt").write_text("x", encoding="utf-8")
    (r / "__pycache__").mkdir()
    (r / "__pycache__" / "helper.cpython-313.pyc").write_bytes(b"\0" * 10)
    (r / "run.log").write_text("t=1", encoding="utf-8")
    assert artifact_digest(cmd, str(r)) == d0
    (r / "helper.py").write_text("X = 1\n", encoding="utf-8")
    d1 = artifact_digest(cmd, str(r))
    assert d1 != d0
    (r / "helper.py").write_text("X = 2\n", encoding="utf-8")  # content, not just the name
    assert artifact_digest(cmd, str(r)) != d1


def test_same_line_count_edit_rename_delete_and_binary(tmp_path):
    r = _repo(tmp_path)
    (r / "data.bin").write_bytes(b"\x00\x01\x02")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "bin")
    seen = {artifact_digest("git status", str(r))}
    (r / "app.py").write_text("import helper\nprint(helper.Y)\n", encoding="utf-8")  # same line count as before
    seen.add(artifact_digest("git status", str(r)))
    (r / "data.bin").write_bytes(b"\x00\x01\x03")
    seen.add(artifact_digest("git status", str(r)))
    _git(r, "mv", "data.bin", "data2.bin")
    seen.add(artifact_digest("git status", str(r)))
    (r / "data2.bin").unlink()
    seen.add(artifact_digest("git status", str(r)))
    assert len(seen) == 5 and "" not in seen


def test_bounds_hold_for_many_and_big_files(tmp_path, monkeypatch):
    r = _repo(tmp_path)
    monkeypatch.setattr(loopkey, "_TREE_MAX_FILES", 5)
    monkeypatch.setattr(loopkey, "_TREE_MAX_BYTES", 10)
    for i in range(20):
        (r / f"f{i:02d}.txt").write_text("x" * 50, encoding="utf-8")
    d0 = artifact_digest("git status", str(r))
    (r / "f99.txt").write_text("y", encoding="utf-8")  # past the file bound: the count still changes
    assert artifact_digest("git status", str(r)) != d0


def test_run_after_fix_that_only_adds_a_file_is_not_refused(tmp_path, capsys):
    r = _repo(tmp_path)
    db = str(tmp_path / "ix.sqlite")
    argv = ["--db", db, "run", "--cwd", str(r), "--", sys.executable, "app.py"]
    rcs = [main(argv) for _ in range(3)]
    assert rcs[-1] == 75  # unchanged retries still stop
    capsys.readouterr()
    (r / "helper.py").write_text("X = 1\n", encoding="utf-8")  # untracked, not ignored
    assert main(argv) == 0
    assert "loop stop" not in capsys.readouterr().err
