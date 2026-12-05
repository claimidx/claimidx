"""A Windows working directory is one loop task whatever its case or separators (the file system ignores case)."""

from __future__ import annotations

import os
import types
from pathlib import Path

import pytest

from claimidx import loopkey
from claimidx.loopkey import canon_path, loop_key, loop_task
from claimidx.store import Store

VARIANTS = [
    r"c:\users\dev\proj",
    r"C:\Users\dev\proj",
    "C:/Users/dev/proj",
    "c:/USERS/dev/proj/",
    r"C:\Users\dev\proj\\",
    r"C:\Users\dev\other\..\proj",
]


@pytest.fixture(autouse=True)
def _no_task_env(monkeypatch):
    monkeypatch.delenv("CLAIMIDX_TASK", raising=False)
    monkeypatch.delenv("CLAIMIDX_SESSION", raising=False)


def test_every_spelling_of_a_windows_cwd_is_one_task():
    assert len({loop_task(v) for v in VARIANTS}) == 1
    assert len({canon_path(v) for v in VARIANTS}) == 1
    assert loop_task(r"C:\Users\dev\proj") != loop_task(r"C:\Users\dev\proj2")
    assert loop_task(r"D:\Users\dev\proj") != loop_task(r"C:\Users\dev\proj")


def test_the_try_counter_does_not_reset_when_the_cwd_case_changes(tmp_path: Path):
    store = Store(tmp_path / "ix.sqlite")
    key = loop_key("ModuleNotFoundError: x", "py t.py", 1, "ModuleNotFoundError: x")
    seen = []
    for cwd in (VARIANTS[0], VARIANTS[1], VARIANTS[0], VARIANTS[2]):
        got = store.loop_bump(key, task=loop_task(cwd), fp="fp", command="py t.py", artifact="a")
        seen.append(got["tries"])
    assert seen == [1, 2, 3, 4]  # the COO run saw 1, 1, 2 before: lower-case cwd was a separate loop


def test_same_repo_ignores_windows_case_and_never_probes_the_posix_cwd():
    from claimidx.localfix import same_repo, work_root

    assert same_repo(VARIANTS[0], VARIANTS[1])
    assert not same_repo(r"C:\a\x", r"D:\b\y")  # used to be True from any non-Windows OS
    assert work_root(r"C:\a\x") == r"C:\a\x"


def test_on_windows_the_path_is_resolved_then_case_folded(monkeypatch):
    shim = types.SimpleNamespace(
        name="nt",
        path=types.SimpleNamespace(**{k: getattr(os.path, k) for k in dir(os.path) if not k.startswith("__")}),
        environ=os.environ,
        getcwd=lambda: r"C:\Users\dev\proj",
    )
    shim.path.realpath = lambda p: p.replace("PROGRA~1", "Program Files")
    monkeypatch.setattr(loopkey, "os", shim)
    assert canon_path(r"c:\PROGRA~1\App") == canon_path(r"C:\program files\app")
    assert loop_task(None) == loop_task(r"c:\USERS\dev\PROJ")  # the process cwd, as COO's lower-case run
    assert canon_path("c:\\") == "c:\\"
    assert canon_path(r"\\Server\Share\Dir") == canon_path(r"\\SERVER\share\dir")


def test_posix_paths_keep_their_case():
    assert canon_path("/tmp/A/b") != canon_path("/tmp/a/b")
    assert canon_path("/tmp/a/b/") == canon_path("/tmp/a/b")


def test_loop_rows_written_before_the_upgrade_keep_their_count(tmp_path: Path, monkeypatch):
    """0.7.33 stored the task with the cwd's own case; opening the index canonicalizes it."""
    db = tmp_path / "ix.sqlite"
    store = Store(db)
    key = loop_key("E: x", "py t.py", 1, "E: x")
    legacy = r"C:\Users\dev\Proj" + "\nsession-a"
    with store._conn() as con:
        con.execute(
            "INSERT INTO loop_entries(key, task, fp, command, first_seen, last_seen, tries, state, artifact, reset_reason, history_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (key, legacy, "fp", "py t.py", "2026-01-01T00:00:00Z", "2026-01-01T00:05:00Z", 2, "open", "a", "", "[]"),
        )
        con.execute(
            "INSERT INTO loop_entries(key, task, fp, command, first_seen, last_seen, tries, state, artifact, reset_reason, history_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("posix-key", "/tmp/Mixed/Case", "fp", "x", "2026-01-01T00:00:00Z", "2026-01-01T00:05:00Z", 1, "open", "a", "", "[]"),
        )
    monkeypatch.setenv("CLAIMIDX_TASK", "session-a")
    task = loop_task(r"c:\users\DEV\proj")
    assert task != legacy
    reopened = Store(db)
    got = reopened.loop_get(key, task)
    assert got and got["tries"] == 2
    assert reopened.loop_bump(key, task=task, fp="fp", command="py t.py", artifact="a")["tries"] == 3
    assert reopened.loop_get("posix-key", "/tmp/Mixed/Case")  # POSIX rows are untouched


def test_loop_rows_that_collide_after_canonicalizing_merge_to_the_newer(tmp_path: Path):
    db = tmp_path / "ix.sqlite"
    store = Store(db)
    key = "k1"
    with store._conn() as con:
        for task, seen, tries in ((r"C:\Users\dev\Proj", "2026-01-01T00:09:00Z", 2), (r"c:\users\dev\proj", "2026-01-01T00:01:00Z", 1)):
            con.execute(
                "INSERT INTO loop_entries(key, task, fp, command, first_seen, last_seen, tries, state, artifact, reset_reason, history_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (key, task, "fp", "c", seen, seen, tries, "open", "a", "", "[]"),
            )
    reopened = Store(db)
    with reopened._conn() as con:
        rows = con.execute("SELECT task, tries FROM loop_entries WHERE key=?", (key,)).fetchall()
    assert [(r[0], r[1]) for r in rows] == [(r"c:\users\dev\proj", 2)]


def test_a_local_fix_kept_with_a_mixed_case_cwd_still_recalls_from_the_lower_case_cwd(tmp_path: Path):
    from claimidx import localfix

    st = Store(tmp_path / "ix.sqlite")
    rec = {"fp": "a" * 40, "err": "E: boom", "command": "pytest -q", "cwd": r"C:\Users\dev\Proj-Tracked", "first_ts": 1_800_000_000.0 - 60}
    assert localfix.record_fix(st, rec, {"ok": True, "fix_k": "pin", "fix_b": "+a==1", "eval": "pytest -q"}, "pytest -q", now=1_800_000_000.0)
    got = localfix.recall_fp(st, "b" * 40, err="E: boom", cwd=r"c:\users\dev\proj-tracked")  # another fingerprint: the weak, same-repo path
    assert got and got["match"] == "error"
    assert localfix.recall_fp(st, "b" * 40, err="E: boom", cwd=r"c:\users\dev\other") is None
    assert localfix.recall_fp(st, "a" * 40, cwd=r"c:\users\dev\anything")["match"] == "fingerprint"


def test_after_run_counts_one_loop_across_cwd_case(tmp_path: Path, monkeypatch):
    """The COO scenario: same failing command from c:\\users\\... then C:\\Users\\... then back."""
    from claimidx.runwrap import after_run

    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("CLAIMIDX_LOCAL_RECALL", "0")
    store = Store(tmp_path / "ix.sqlite")
    out = "Traceback (most recent call last):\nModuleNotFoundError: No module named 'nosuchmod'\n"
    tries = []
    for cwd in (r"c:\users\dev\proj", r"C:\Users\dev\proj", r"c:\users\dev\proj"):
        res = after_run(store, ["python", "t.py"], 1, out, cwd=cwd, emit=False)
        tries.append((res.get("loop") or {}).get("tries"))
    assert tries == [1, 2, 3], tries
