"""0.7.35 loop guard: an upgrade keeps the count, a merge never lowers it, a pass starts a new episode."""

from __future__ import annotations

from pathlib import Path

import pytest

from claimidx import loopkey
from claimidx.loopkey import apply_failure, apply_success, loop_key, loop_task
from claimidx.store import Store

_INS = (
    "INSERT INTO loop_entries(key, task, fp, command, first_seen, last_seen, tries, state, artifact, reset_reason, history_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)"
)


@pytest.fixture(autouse=True)
def _no_task_env(monkeypatch):
    monkeypatch.delenv("CLAIMIDX_TASK", raising=False)
    monkeypatch.delenv("CLAIMIDX_SESSION", raising=False)


def _legacy(db: Path, task: str, key: str, *, tries: int, artifact: str = "digest-0733") -> None:
    """An index as an older release left it: a loop row with its own digest and no artifact-algorithm marker."""
    store = Store(db)
    with store._conn() as con:
        con.execute("DELETE FROM metadata WHERE key='loop_artifact_algo'")
        con.execute(_INS, (key, task, "fp", "py t.py", "2026-01-01T00:00:00Z", "2026-01-01T00:05:00Z", tries, "open", artifact, "", "[]"))


@pytest.mark.parametrize("task", ["/home/dev/proj", r"c:\users\dev\proj"])
def test_upgrade_mid_loop_keeps_tries_when_the_digest_algorithm_changed(tmp_path: Path, task: str):
    db = tmp_path / "ix.sqlite"
    key = loop_key("E: x", "py t.py", 1, "E: x")
    _legacy(db, task, key, tries=2)
    reopened = Store(db)
    got = reopened.loop_get(key, task)
    assert got and got["tries"] == 2 and got["artifact"] == ""  # the old digest is not compared with the new one
    nxt = reopened.loop_bump(key, task=task, fp="fp", command="py t.py", artifact="digest-0734")  # same tree, new algorithm
    assert nxt["tries"] == 3 and nxt["stop"] is True
    assert nxt["reset_reason"] != "artifact-changed"
    assert nxt["event"] == "bump"


def test_the_migration_runs_once_and_a_real_tree_change_still_resets(tmp_path: Path):
    db = tmp_path / "ix.sqlite"
    key = loop_key("E: y", "py t.py", 1, "E: y")
    task = "/home/dev/proj"
    _legacy(db, task, key, tries=2)
    store = Store(db)
    store.loop_bump(key, task=task, fp="fp", command="py t.py", artifact="d1")  # tries 3, stores d1
    again = Store(db)  # opening it again must not clear d1
    assert again.loop_get(key, task)["artifact"] == "d1"
    reset = again.loop_bump(key, task=task, fp="fp", command="py t.py", artifact="d2")
    assert reset["tries"] == 1 and reset["reset_reason"] == "artifact-changed"


def test_a_fresh_index_is_unaffected(tmp_path: Path):
    store = Store(tmp_path / "ix.sqlite")
    key = loop_key("E: z", "c", 1, "E: z")
    store.loop_bump(key, task="/t", fp="fp", command="c", artifact="a")
    store.loop_bump(key, task="/t", fp="fp", command="c", artifact="a")
    assert Store(tmp_path / "ix.sqlite").loop_get(key, "/t")["artifact"] == "a"


def test_no_schema_change_beyond_the_marker(tmp_path: Path):
    store = Store(tmp_path / "ix.sqlite")
    with store._conn() as con:
        cols = [r[1] for r in con.execute("PRAGMA table_info(loop_entries)").fetchall()]
        marker = con.execute("SELECT value FROM metadata WHERE key='loop_artifact_algo'").fetchone()
    assert cols == ["key", "task", "fp", "command", "first_seen", "last_seen", "tries", "state", "artifact", "reset_reason", "history_json"]
    assert marker and marker[0] == "2"


def test_a_canonicalizing_merge_keeps_the_higher_count_when_the_newer_row_has_fewer(tmp_path: Path):
    db = tmp_path / "ix.sqlite"
    store = Store(db)
    key = "k1"
    older_hist = '[{"event": "bump", "ts": "2026-01-01T00:01:00Z", "tries": 3}]'
    newer_hist = '[{"event": "reset", "ts": "2026-01-01T00:09:00Z", "tries": 1}]'
    with store._conn() as con:
        con.execute(_INS, (key, r"C:\Users\dev\Proj", "fp", "c", "2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z", 3, "open", "a", "", older_hist))
        con.execute(_INS, (key, r"c:\users\dev\proj", "fp", "c", "2026-01-01T00:08:00Z", "2026-01-01T00:09:00Z", 1, "open", "a", "", newer_hist))
    reopened = Store(db)
    with reopened._conn() as con:
        rows = con.execute("SELECT task, tries, first_seen, last_seen FROM loop_entries WHERE key=?", (key,)).fetchall()
    assert [tuple(r) for r in rows] == [(r"c:\users\dev\proj", 3, "2026-01-01T00:00:00Z", "2026-01-01T00:09:00Z")]
    got = reopened.loop_get(key, r"c:\users\dev\proj")
    assert [h["tries"] for h in got["history"]] == [3, 1]  # both histories, in time order
    assert reopened.loop_bump(key, task=r"c:\users\dev\proj", fp="fp", command="c", artifact="a")["tries"] == 4


def test_a_merge_of_equal_or_newer_higher_rows_is_unchanged(tmp_path: Path):
    db = tmp_path / "ix.sqlite"
    store = Store(db)
    with store._conn() as con:
        con.execute(_INS, ("k2", r"C:\Users\dev\Proj", "fp", "c", "2026-01-01T00:00:00Z", "2026-01-01T00:09:00Z", 2, "open", "a", "", "[]"))
        con.execute(_INS, ("k2", r"c:\users\dev\proj", "fp", "c", "2026-01-01T00:00:30Z", "2026-01-01T00:01:00Z", 1, "open", "a", "", "[]"))
    with Store(db)._conn() as con:
        rows = con.execute("SELECT task, tries FROM loop_entries WHERE key='k2'").fetchall()
    assert [tuple(r) for r in rows] == [(r"c:\users\dev\proj", 2)]


def _fail(store: Store, cwd: str) -> dict:
    return apply_failure(store, command="py t.py", rc=1, output="E: boom\n", cwd=cwd, fp="fp")


def test_fail_twice_pass_with_a_changed_tree_then_fail_again_is_try_one(tmp_path: Path, monkeypatch):
    store = Store(tmp_path / "ix.sqlite")
    cwd = str(tmp_path)
    digest = {"v": "tree-a"}
    monkeypatch.setattr(loopkey, "artifact_digest", lambda command, cwd: digest["v"])
    assert _fail(store, cwd)["tries"] == 1
    second = _fail(store, cwd)
    assert second["tries"] == 2 and second["stop"] is True
    digest["v"] = "tree-b"  # the fix
    closed = apply_success(store, command="py t.py", cwd=cwd)
    assert closed and closed["state"] == "closed" and closed["tries"] == 2
    again = _fail(store, cwd)
    assert again["tries"] == 1 and again["state"] == "open" and again["stop"] is False
    assert again["event"] == "reopen"
    events = [h["event"] for h in again["history"]]
    assert "close" in events and events.count("bump") >= 1  # the close is still in the history


def test_a_pass_with_an_unchanged_tree_does_not_close_so_the_count_carries(tmp_path: Path, monkeypatch):
    store = Store(tmp_path / "ix.sqlite")
    cwd = str(tmp_path)
    monkeypatch.setattr(loopkey, "artifact_digest", lambda command, cwd: "same-tree")
    _fail(store, cwd)
    _fail(store, cwd)
    assert apply_success(store, command="py t.py", cwd=cwd) is None  # flaky pass, nothing changed: same loop
    assert _fail(store, cwd)["tries"] == 3


def test_unchanged_retries_still_stop_at_the_limit(tmp_path: Path, monkeypatch):
    store = Store(tmp_path / "ix.sqlite")
    cwd = str(tmp_path)
    monkeypatch.setattr(loopkey, "artifact_digest", lambda command, cwd: "same-tree")
    _fail(store, cwd)
    _fail(store, cwd)
    assert loopkey.refuse_entry(store, command="py t.py", cwd=cwd) is not None
    assert loop_task(cwd)
