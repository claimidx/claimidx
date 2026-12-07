"""0.7.37 (6): an empty first_seen/state never wins a canonicalizing loop-row merge."""

from __future__ import annotations

from pathlib import Path

import pytest

from claimidx.store import Store

_INS = (
    "INSERT INTO loop_entries(key, task, fp, command, first_seen, last_seen, tries, state, artifact, reset_reason, history_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)"
)


@pytest.fixture(autouse=True)
def _no_task_env(monkeypatch):
    monkeypatch.delenv("CLAIMIDX_TASK", raising=False)
    monkeypatch.delenv("CLAIMIDX_SESSION", raising=False)


def _merged(tmp_path: Path, older: tuple, newer: tuple) -> dict:
    db = tmp_path / "ix.sqlite"
    store = Store(db)
    with store._conn() as con:
        con.execute(_INS, ("k", r"C:\Users\dev\Proj", "fp", "c", *older, "a", "", "[]"))
        con.execute(_INS, ("k", r"c:\users\dev\proj", "fp", "c", *newer, "a", "", "[]"))
    with Store(db)._conn() as con:
        rows = con.execute("SELECT first_seen, last_seen, tries, state FROM loop_entries WHERE key='k'").fetchall()
    assert len(rows) == 1
    return dict(rows[0])


@pytest.mark.parametrize(
    "older,newer,first,state",
    [
        # (first_seen, last_seen, tries, state)
        (("", "2026-01-01T00:01:00Z", 2, "open"), ("2026-01-01T00:05:00Z", "2026-01-01T00:09:00Z", 1, "open"), "2026-01-01T00:05:00Z", "open"),
        (("2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z", 2, "stopped"), ("", "2026-01-01T00:09:00Z", 1, ""), "2026-01-01T00:00:00Z", "stopped"),
        (
            ("2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z", 2, "open"),
            ("2026-01-01T00:05:00Z", "2026-01-01T00:09:00Z", 1, "stopped"),
            "2026-01-01T00:00:00Z",
            "stopped",
        ),
    ],
)
def test_empty_first_seen_and_state_never_win(tmp_path: Path, older, newer, first, state):
    got = _merged(tmp_path, older, newer)
    assert got["first_seen"] == first
    assert got["state"] == state
    assert got["last_seen"] == "2026-01-01T00:09:00Z"
    assert got["tries"] == 2


def test_both_empty_stays_empty():
    assert Store._earliest_seen("", None, " ") == ""
    assert Store._earliest_seen("2026-01-02", "", "2026-01-01") == "2026-01-01"
