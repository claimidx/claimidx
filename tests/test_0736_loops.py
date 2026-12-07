"""0.7.36 loop store lows: L1 a spelling merge keeps non-empty fields; L2 a reopen carries no stale reason."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claimidx.loopkey import format_try_line, loop_key
from claimidx.store import Store

_INS = (
    "INSERT INTO loop_entries(key, task, fp, command, first_seen, last_seen, tries, state, artifact, reset_reason, history_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)"
)
KEY = loop_key("E: x", "py t.py", 1, "E: x")
HIST_A = json.dumps([{"event": "open", "ts": "2026-01-01T00:00:00Z", "tries": 1}])
HIST_B = json.dumps([{"event": "open", "ts": "2026-01-01T00:08:00Z", "tries": 1}])


def _rows(db: Path, older_task: str, newer_task: str, *, older_tries=3, newer_tries=1, newer=("", "", "")):
    """An older, filled row and a newer row whose fp/command/artifact are the given (empty) values."""
    store = Store(db)
    with store._conn() as con:
        con.execute(_INS, (KEY, older_task, "fp-old", "py t.py", "2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z", older_tries, "open", "art-old", "", HIST_A))
        con.execute(_INS, (KEY, newer_task, newer[0], newer[1], "2026-01-01T00:08:00Z", "2026-01-01T00:09:00Z", newer_tries, "open", newer[2], "", HIST_B))


def _only(db: Path) -> dict:
    store = Store(db)
    with store._conn() as con:
        rows = con.execute("SELECT * FROM loop_entries WHERE key=?", (KEY,)).fetchall()
    assert len(rows) == 1, [dict(r) for r in rows]
    return dict(rows[0])


@pytest.mark.parametrize(
    "older_task,newer_task",
    [
        (r"C:\Users\dev\Proj" + "\nsess", r"c:\users\dev\proj" + "\nsess"),  # the canonical spelling is the newer row
        (r"c:\users\dev\proj" + "\nsess", r"C:\Users\dev\Proj" + "\nsess"),  # the legacy spelling is the newer row
        (r"\\Server\Share\Proj", r"\\server\share\proj"),  # UNC
    ],
)
@pytest.mark.parametrize("empty", ["", None])
def test_an_empty_newer_field_never_erases_the_older_value(tmp_path: Path, older_task: str, newer_task: str, empty):
    db = tmp_path / "ix.sqlite"
    _rows(db, older_task, newer_task, newer=(empty, empty, empty))
    row = _only(db)
    assert (row["fp"], row["command"], row["artifact"]) == ("fp-old", "py t.py", "art-old")
    assert row["tries"] == 3  # max
    assert row["first_seen"] == "2026-01-01T00:00:00Z"  # min
    assert row["last_seen"] == "2026-01-01T00:09:00Z"
    assert [h["ts"] for h in json.loads(row["history_json"])] == ["2026-01-01T00:00:00Z", "2026-01-01T00:08:00Z"]  # both, in time order


def test_a_non_empty_newer_value_still_wins(tmp_path: Path):
    db = tmp_path / "ix.sqlite"
    _rows(db, r"C:\Users\dev\Proj", r"c:\users\dev\proj", newer=("fp-new", "py new.py", "art-new"))
    row = _only(db)
    assert (row["fp"], row["command"], row["artifact"]) == ("fp-new", "py new.py", "art-new")
    assert row["tries"] == 3


def test_after_the_merge_an_identical_failure_keeps_the_count_and_a_real_change_resets(tmp_path: Path):
    """The trap: the filled-in artifact is the older row's real history, so a different tree resets as it would have unmerged."""
    task = r"c:\users\dev\proj"
    db = tmp_path / "ix.sqlite"
    _rows(db, r"C:\Users\dev\Proj", task)
    same = Store(db).loop_bump(KEY, task=task, fp="fp-old", command="py t.py", artifact="art-old")
    assert same["tries"] == 4 and same["event"] == "bump" and same["reset_reason"] != "artifact-changed"

    db2 = tmp_path / "ix2.sqlite"
    _rows(db2, r"C:\Users\dev\Proj", task)
    changed = Store(db2).loop_bump(KEY, task=task, fp="fp-old", command="py t.py", artifact="art-other")
    assert changed["tries"] == 1 and changed["reset_reason"] == "artifact-changed"

    db3 = tmp_path / "ix3.sqlite"
    _rows(db3, r"C:\Users\dev\Proj", task)
    fp_changed = Store(db3).loop_bump(KEY, task=task, fp="fp-other", command="py t.py", artifact="art-old")
    assert fp_changed["tries"] == 1 and fp_changed["reset_reason"] == "fingerprint-changed"


def test_posix_spellings_are_never_merged(tmp_path: Path):
    db = tmp_path / "ix.sqlite"
    _rows(db, "/tmp/Mixed/Case", "/tmp/mixed/case")
    store = Store(db)
    with store._conn() as con:
        n = con.execute("SELECT COUNT(*) FROM loop_entries WHERE key=?", (KEY,)).fetchone()[0]
    assert n == 2


def test_a_clean_index_and_a_row_without_a_clash_are_untouched(tmp_path: Path):
    db = tmp_path / "ix.sqlite"
    store = Store(db)
    with store._conn() as con:
        con.execute(_INS, (KEY, r"C:\Users\dev\Solo", "fp", "c", "2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z", 2, "open", "a", "", "[]"))
    row = Store(db).loop_get(KEY, r"c:\users\dev\solo")
    assert row and row["tries"] == 2 and row["fp"] == "fp" and row["artifact"] == "a"


def test_no_schema_change(tmp_path: Path):
    store = Store(tmp_path / "ix.sqlite")
    with store._conn() as con:
        cols = [r[1] for r in con.execute("PRAGMA table_info(loop_entries)").fetchall()]
    assert cols == ["key", "task", "fp", "command", "first_seen", "last_seen", "tries", "state", "artifact", "reset_reason", "history_json"]


# --- L2 ---------------------------------------------------------------------------------


def test_a_reopen_carries_no_artifact_changed_reason(tmp_path: Path):
    store = Store(tmp_path / "ix.sqlite")
    task = "/home/dev/proj"
    store.loop_bump(KEY, task=task, fp="fp", command="py t.py", artifact="a1")
    store.loop_bump(KEY, task=task, fp="fp", command="py t.py", artifact="a1")
    closed = store.loop_close(KEY, task=task, artifact="a2", reason="artifact-changed")
    assert closed and closed["state"] == "closed" and closed["reset_reason"] == "artifact-changed"

    reopened = store.loop_bump(KEY, task=task, fp="fp", command="py t.py", artifact="a2")
    assert reopened["tries"] == 1 and reopened["event"] == "reopen" and reopened["state"] == "open"
    assert reopened["reset_reason"] in ("", None)
    assert "reset=" not in format_try_line(reopened)
    assert "artifact-changed" not in format_try_line(reopened)
    got = store.loop_get(KEY, task)
    assert not got["reset_reason"]
    events = [h["event"] for h in got["history"]]
    assert events == ["open", "bump", "close", "reopen"]  # the close, with its reason, stays in the history
    assert [h for h in got["history"] if h["event"] == "close"][0]["reason"] == "artifact-changed"


def test_a_later_artifact_change_still_reports_artifact_changed(tmp_path: Path):
    store = Store(tmp_path / "ix.sqlite")
    task = "/home/dev/proj"
    store.loop_bump(KEY, task=task, fp="fp", command="c", artifact="a1")
    store.loop_close(KEY, task=task, artifact="a2", reason="artifact-changed")
    store.loop_bump(KEY, task=task, fp="fp", command="c", artifact="a2")  # reopen, try 1
    again = store.loop_bump(KEY, task=task, fp="fp", command="c", artifact="a2")
    assert again["tries"] == 2 and not again["reset_reason"]  # a plain bump on the new episode
    reset = store.loop_bump(KEY, task=task, fp="fp", command="c", artifact="a3")
    assert reset["tries"] == 1 and reset["reset_reason"] == "artifact-changed"
    assert "reset=artifact-changed" in format_try_line(reset)


def test_a_bump_inside_an_episode_still_copies_the_reason(tmp_path: Path):
    """The continuing-bump branch is unchanged: a reset's reason stays on the row until the next event."""
    store = Store(tmp_path / "ix.sqlite")
    task = "/t"
    store.loop_bump(KEY, task=task, fp="fp", command="c", artifact="a1")
    reset = store.loop_bump(KEY, task=task, fp="fp", command="c", artifact="a2")
    assert reset["reset_reason"] == "artifact-changed"
    nxt = store.loop_bump(KEY, task=task, fp="fp", command="c", artifact="a2")
    assert nxt["tries"] == 2 and nxt["reset_reason"] == "artifact-changed"


def test_the_close_line_default_is_untouched():
    from claimidx.loopkey import format_close_line

    assert format_close_line({"key": KEY, "tries": 2}).endswith("reason=artifact-changed")
