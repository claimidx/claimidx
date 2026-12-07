"""0.7.37 (4): local-only usage log + `claimidx stats --json`. Never synced, shared or exported."""

from __future__ import annotations

import json
import time

import pytest

from claimidx import privsync, usage
from claimidx.cli import main
from claimidx.runwrap import after_run
from claimidx.store import Store

OUT = "Traceback (most recent call last):\nAttributeError: module 'json' has no attribute 'usagefp0737'\n"
MARK = "usage-leak-marker-0737"


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("CLAIMIDX_COMMONS", "0")
    monkeypatch.delenv("CLAIMIDX_LOCAL_RECALL", raising=False)
    monkeypatch.delenv("CLAIMIDX_USAGE_LOG", raising=False)
    for k in ("CLAUDECODE", "CURSOR_TRACE_ID", "GEMINI_CLI", "GROK_SESSION_ID", "CLINE_TASK_ID", "CLAIMIDX_CLIENT", "CLAIMIDX_MODEL"):
        monkeypatch.delenv(k, raising=False)
    usage.set_mcp_client(None)


def _cycle(st, cwd, repeats=3):
    after_run(st, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)
    after_run(st, ["python", "t.py"], 0, "ok", cwd=cwd, emit=False)
    for _ in range(repeats):
        after_run(st, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)
    after_run(st, ["python", "t.py"], 0, "ok", cwd=cwd, emit=False)


def test_rows_for_recall_repeat_and_pass(tmp_path):
    st = Store(tmp_path / "ix.sqlite")
    _cycle(st, str(tmp_path))
    rows = st.usage_rows()
    ev = [r["event"] for r in rows]
    assert ev == ["recall", "repeat", "repeat", "pass"]
    assert rows[0]["cap"] == "full" and rows[0]["match"] == "exact" and rows[0]["surface"] == "run"
    assert rows[1]["cap"] == "note"
    p = rows[-1]
    assert p["outcome"] == "pass" and p["used"] in {"none", "rerun_changed_tree"} and p["tries"] >= 1
    assert p["wall_s"] is not None and p["wall_s"] >= 0
    assert rows[0]["command_norm"] == "python t.py"


def test_recall_json_marks_used(tmp_path):
    st = Store(tmp_path / "ix.sqlite")
    cwd = str(tmp_path)
    after_run(st, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)
    after_run(st, ["python", "t.py"], 0, "ok", cwd=cwd, emit=False)
    after_run(st, ["python", "t.py"], 1, OUT, cwd=cwd, emit=False)
    from claimidx.localfix import recall

    got = recall(OUT, command="python t.py", cwd=cwd, store=st)
    assert got.get("hit") or got.get("text")
    after_run(st, ["python", "t.py"], 0, "ok", cwd=cwd, emit=False)
    rows = st.usage_rows()
    assert "query" in [r["event"] for r in rows]
    assert rows[-1]["event"] == "pass" and rows[-1]["used"] == "recall_json"


def test_opt_out(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_USAGE_LOG", "0")
    st = Store(tmp_path / "ix.sqlite")
    _cycle(st, str(tmp_path))
    assert st.usage_rows() == []


def test_client_detection(monkeypatch):
    assert usage.detect_client()[0] in {"", "terminal"} or usage.detect_client()[0]
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("ANTHROPIC_MODEL", "some-model")
    c, _, m = usage.detect_client()
    assert c == "claude-code" and m == "some-model"
    usage.set_mcp_client({"name": "cursor-vscode", "version": "1.2"})
    c, v, _ = usage.detect_client()
    assert c == "cursor-vscode" and v == "1.2"


def test_retention_prunes(tmp_path, monkeypatch):
    st = Store(tmp_path / "ix.sqlite")
    old = time.time() - (usage.RETENTION_DAYS + 5) * 86400
    usage.log(st, "recall", now=old, fp="old")
    monkeypatch.setattr(usage, "_PRUNE_EVERY", 1)
    usage.log(st, "recall", fp="new")
    assert [r["fp"] for r in st.usage_rows()] == ["new"]


def test_usage_log_never_leaves_the_machine(tmp_path, monkeypatch):
    st = Store(tmp_path / "ix.sqlite")
    _cycle(st, str(tmp_path))
    usage.log(st, "recall", fp=MARK, command_norm=MARK, cwd=MARK, client=MARK, model=MARK)
    assert any(r["fp"] == MARK for r in st.usage_rows())
    # private sync payload
    for rec in privsync._outgoing(st, {"group": "g", "machine": "m"}):
        assert MARK not in json.dumps(rec, default=str)
        assert "usage" not in rec and "client" not in rec and "model" not in rec
    # export
    out = tmp_path / "x.jsonl"
    st.export_jsonl(out)
    assert MARK not in out.read_text(encoding="utf-8")
    # index stats (served by home API /stats) and event log
    assert MARK not in json.dumps(st.stats(), default=str)
    assert MARK not in json.dumps(st.events(limit=1000), default=str)


def test_home_api_has_no_usage(tmp_path):
    from claimidx import api

    src = open(api.__file__, encoding="utf-8").read()
    assert "usage_log" not in src and "usage_rows" not in src
    src = open(privsync.__file__, encoding="utf-8").read()
    assert "usage_log" not in src and "usage_rows" not in src


def test_stats_json_schema(tmp_path, capsys, monkeypatch):
    import re

    monkeypatch.setattr(usage, "_TEST_PATH", re.compile(r"ci-smoke-0737-only"))  # tmp_path itself is pytest-of-*
    db = tmp_path / "ix.sqlite"
    st = Store(db)
    _cycle(st, str(tmp_path / "proj"), repeats=3)
    st.log("hook", "did:claimidx:test-bot", "", {"fp": "abc", "hit": False})
    st.log("hook", "did:claimidx:agent-real", "", {"fp": "abd", "hit": True})
    capsys.readouterr()
    assert main(["--db", str(db), "stats", "--json", "--since", "7d"]) == 0
    s = json.loads(capsys.readouterr().out)
    assert set(s) >= {
        "v",
        "host",
        "since",
        "until",
        "excluded",
        "lookups",
        "failures_captured",
        "distinct_fps",
        "kept_fixes",
        "recalls",
        "recall_pass",
        "recall_to_pass_s_median",
        "loop_rows_at_limit",
        "usage",
        "top_repeated_fps",
        "index",
    }
    assert s["v"] == 1
    assert s["excluded"]["test_dids"] >= 1 and s["lookups"] == 1 and s["lookup_hits"] == 1  # D5: test DIDs filtered
    u = s["usage"]
    assert u["recalls_by_match"] == {"exact": 1} and u["repeats_by_cap"].get("note") == 1
    assert u["passes"] == 1 and u["open_episodes"] == 0
    assert s["kept_fixes"] == 1 and s["recalls"] >= 1 and s["recall_pass"] >= 1
    # the same store with the default filter drops pytest paths (D5: test rows never count)
    monkeypatch.setattr(usage, "_TEST_PATH", re.compile(r"pytest-of-|ci-smoke"))
    assert usage.stats(st)["usage"]["rows"] == 0
    # human output is plain
    assert main(["--db", str(db), "stats"]) == 0
    assert capsys.readouterr().out.startswith("ClaimIDX local stats since ")
