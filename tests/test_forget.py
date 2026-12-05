"""`claimidx forget`: remove kept fixes and their impact rows from this machine. Local only."""

from __future__ import annotations

import json
from pathlib import Path

from claimidx import impact, localfix, privsync
from claimidx.cli import main
from claimidx.store import Store


def _keep(st: Store, fp: str, cwd: str, now: float = 1_800_000_000.0) -> None:
    rec = {"fp": fp, "err": "E: boom", "command": "pytest -q", "cwd": cwd, "first_ts": now - 60}
    assert localfix.record_fix(st, rec, {"ok": True, "fix_k": "pin", "fix_b": "+a==1", "eval": "pytest -q"}, "pytest -q", now=now)


def _repo(tmp: Path, name: str) -> Path:
    r = tmp / name
    (r / ".git").mkdir(parents=True)
    return r


def _claims(st: Store) -> int:
    with st._conn() as con:
        return int(con.execute("SELECT COUNT(*) FROM claims").fetchone()[0])


def test_forget_by_fingerprint_removes_fix_and_impact_rows(tmp_path):
    st = Store(tmp_path / "i.sqlite")
    r = _repo(tmp_path, "r")
    _keep(st, "a" * 40, str(r))
    _keep(st, "b" * 40, str(r))
    assert localfix.recall_fp(st, "a" * 40)
    before = impact.compute(st) if hasattr(impact, "compute") else None
    claims = _claims(st)
    res = localfix.forget("aaaaaaaa", store=st)
    assert res["ok"] and res["reason"] == "forgotten" and [f["fp"] for f in res["forgotten"]] == ["a" * 40]
    assert res["events_removed"] == 2  # local-fix + local-recall
    assert localfix.recall_fp(st, "a" * 40) is None
    assert localfix.recall_fp(st, "b" * 40)
    assert _claims(st) == claims
    del before


def test_forget_repo_and_all(tmp_path):
    st = Store(tmp_path / "i.sqlite")
    r1, r2 = _repo(tmp_path, "r1"), _repo(tmp_path, "r2")
    _keep(st, "1" * 40, str(r1 / "sub"))
    _keep(st, "2" * 40, str(r2))
    res = localfix.forget(repo=str(r1), store=st)
    assert [f["fp"] for f in res["forgotten"]] == ["1" * 40]
    res = localfix.forget(all_fixes=True, store=st)
    assert [f["fp"] for f in res["forgotten"]] == ["2" * 40]
    with st._conn() as con:
        left = con.execute("SELECT COUNT(*) FROM events WHERE kind LIKE 'local-%'").fetchone()[0]
    assert left == 0
    assert localfix.forget(all_fixes=True, store=st)["reason"] == "none"


def test_forget_bad_input(tmp_path):
    st = Store(tmp_path / "i.sqlite")
    for kw in ({}, {"fingerprint": "abc"}, {"fingerprint": "zzzzzzzzzz"}):
        res = localfix.forget(store=st, **kw)
        assert res["ok"] is False and res["reason"] == "bad-input"


def test_forget_cli_json_and_rc(tmp_path, capsys):
    db = tmp_path / "i.sqlite"
    st = Store(db)
    _keep(st, "c" * 40, str(tmp_path))
    assert main(["--db", str(db), "forget", "cccccccc", "--fmt", "json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["forgotten"][0]["fp"] == "c" * 40
    assert main(["--db", str(db), "forget", "cccccccc", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "none"
    assert main(["--db", str(db), "forget"]) == 2


def test_forgotten_fix_is_not_reimported_by_private_sync(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "a" / "config.json"))
    sa = Store(tmp_path / "a.sqlite")
    _cfg, code = privsync.init(str(shared), "desk")
    _keep(sa, "d" * 40, "/x/proj", now=1_800_000_000.0)
    privsync.run(sa)
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "b" / "config.json"))
    sb = Store(tmp_path / "b.sqlite")
    privsync.join(code, str(shared), "hub")
    assert privsync.run(sb)["imported"] == 1
    localfix.forget("dddddddd", store=sb)
    assert privsync.run(sb)["imported"] == 0
    assert localfix.recall_fp(sb, "d" * 40) is None


def test_recall_exposes_the_kept_fp_that_forget_matches(tmp_path, capsys):
    st = Store(tmp_path / "i.sqlite")
    r = _repo(tmp_path, "r")
    kept = "4ce6914dacfd" + "0" * 28
    _keep(st, kept, str(r))
    got = localfix.recall("E: boom", command="pytest -q", cwd=str(r), store=st)
    assert got["hit"] and got["match"] == "error"  # a weak match: this failure's own fp differs from the kept fix's
    assert got["fp"] != kept and got["kept_fp"] == kept and got["fix"]["fp"] == kept
    miss = localfix.forget(got["fp"][:12], store=st)  # the failure's fp is not a kept fix: say so, and say what is
    assert miss["reason"] == "none" and miss["kept_total"] == 1 and miss["kept_fps"] == [kept[:12]]
    assert kept[:12] in miss["hint"] or "kept_fps" in miss["hint"]
    assert main(["--db", str(tmp_path / "i.sqlite"), "forget", got["kept_fp"][:12].upper(), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["forgotten"][0]["fp"] == kept
    assert localfix.recall_fp(st, kept) is None


def test_forget_on_a_machine_with_nothing_kept_says_why(tmp_path, capsys):
    db = str(tmp_path / "b.sqlite")
    assert main(["--db", db, "forget", "--all", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["reason"] == "none" and out["forgotten"] == [] and out["kept_total"] == 0
    assert "sync-private run" in out["hint"]
    assert main(["--db", db, "forget", "4ce6914dacfd"]) == 1
    assert "no fixes are kept" in capsys.readouterr().err
