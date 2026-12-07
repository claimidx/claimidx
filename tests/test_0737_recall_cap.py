"""0.7.37 (5): repeat recalls per fingerprint + command per episode are capped."""

from __future__ import annotations

import io
import json
import sys

import pytest

from claimidx import localfix
from claimidx.cli import main
from claimidx.localfix import REPEAT_NOTE, recall_cap, repeat_count_line
from claimidx.runwrap import after_run
from claimidx.store import Store

OUT = "Traceback (most recent call last):\nAttributeError: module 'json' has no attribute 'capfp0737'\n"


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("CLAIMIDX_COMMONS", "0")
    monkeypatch.delenv("CLAIMIDX_LOCAL_RECALL", raising=False)


def test_the_schedule():
    caps = [recall_cap(n) for n in range(1, 151)]
    assert caps[0] == "full" and caps[1] == "note"
    assert [n for n, c in enumerate(caps, 1) if c == "count"] == [10, 25, 50, 100, 150]
    assert caps.count("full") == 1 and caps.count("note") == 1
    assert REPEAT_NOTE == "CLAIMIDX same failure again; your kept fix was shown above (`claimidx recall --json` for it again). Local only, never shared."
    assert repeat_count_line(10).startswith("CLAIMIDX same failure x10 this episode")


def _keep(st, cwd):
    after_run(st, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)
    assert "kept this fix" in (after_run(st, ["python", "t.py"], 0, "ok", cwd=cwd, emit=False).get("advice") or "")


def test_86_interleaved_repeats_print_six_lines(tmp_path):
    st = Store(tmp_path / "ix.sqlite")
    cwd = str(tmp_path)
    _keep(st, cwd)
    printed = []
    for i in range(86):
        got = after_run(st, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)
        if got.get("advice"):
            printed.append(got["advice"])
        assert "no prior art" not in (got.get("advice") or "") and "Miss" not in (got.get("advice") or "")
        # Unrelated commands in between (one failing) do not start a new episode.
        after_run(st, ["ls"], 0, "", cwd=cwd, emit=False)
        after_run(st, ["python", "other.py"], 1, f"ValueError: other {i}\n", cwd=cwd, emit=False)
    assert len(printed) == 1 + 1 + 3  # full, note, x10, x25, x50 (86 < 100)
    assert "you already solved this" in printed[0]
    assert printed[1].startswith(REPEAT_NOTE)
    assert [p.split(" this episode")[0] for p in printed[2:]] == [f"CLAIMIDX same failure x{n}" for n in (10, 25, 50)]
    kinds = [e.get("kind") or e.get("ev") for e in st.events(limit=500)]
    assert kinds.count("local-recall") == 1  # logged once per episode


def test_a_pass_ends_the_episode(tmp_path):
    st = Store(tmp_path / "ix.sqlite")
    cwd = str(tmp_path)
    _keep(st, cwd)
    assert "you already solved this" in after_run(st, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)["advice"]
    assert after_run(st, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)["advice"].startswith(REPEAT_NOTE)
    after_run(st, ["python", "t.py"], 0, "ok", cwd=cwd, emit=False)
    assert "you already solved this" in after_run(st, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)["advice"]


def test_six_quiet_hours_end_the_episode(tmp_path, monkeypatch):
    st = Store(tmp_path / "ix.sqlite")
    cwd = str(tmp_path)
    _keep(st, cwd)
    t0 = __import__("time").time()
    monkeypatch.setattr("time.time", lambda: t0)
    after_run(st, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)
    monkeypatch.setattr("time.time", lambda: t0 + 3600)
    assert after_run(st, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)["advice"].startswith(REPEAT_NOTE)
    monkeypatch.setattr("time.time", lambda: t0 + 3600 + 6 * 3600 + 1)
    assert "you already solved this" in after_run(st, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)["advice"]


def test_another_command_with_the_same_fp_is_its_own_episode(tmp_path):
    st = Store(tmp_path / "ix.sqlite")
    cwd = str(tmp_path)
    _keep(st, cwd)
    assert "you already solved this" in after_run(st, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)["advice"]
    assert "you already solved this" in after_run(st, ["python", "-u", "t.py"], 1, OUT, cwd=cwd, emit=False)["advice"]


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


def test_hook_path_goes_silent_after_the_note(tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "ix.sqlite")
    cwd = str(tmp_path)
    _hook(db, cwd, False, monkeypatch, capsys)
    _hook(db, cwd, True, monkeypatch, capsys)
    t = [__import__("time").time()]

    def tick():
        t[0] += 5
        return t[0]

    monkeypatch.setattr("time.time", tick)
    outs = [_hook(db, cwd, False, monkeypatch, capsys) for _ in range(12)]
    assert "you already solved this" in outs[0]
    assert REPEAT_NOTE in outs[1]
    assert all("Miss." not in o and "no prior art" not in o for o in outs)
    assert "CLAIMIDX same failure x10" in outs[9]
    silent = [o for i, o in enumerate(outs) if i not in (0, 1, 9)]
    assert all("same failure" not in o and "already solved" not in o for o in silent)


def test_episode_file_is_local_and_capped(tmp_path):
    for i in range(300):
        localfix._episode_bump(f"fp{i}", "pytest -q", str(tmp_path), now=float(i))
    data = json.loads(localfix.recall_episodes_path().read_text(encoding="utf-8"))
    assert len(data) == 256
    from claimidx.env import last_failure_path

    assert localfix.recall_episodes_path().parent == last_failure_path().parent
