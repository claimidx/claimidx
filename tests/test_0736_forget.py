"""0.7.36 (i): the local forget tombstone records why it was dropped and a hash of what was dropped."""

from __future__ import annotations

import json
from pathlib import Path

from claimidx import localfix, privsync
from claimidx.cli import main
from claimidx.store import Store

NOW = 1_800_000_000.0
RAW_FIX = "+secretish-fix-body==9.9.9"
RAW_ERR = "E: boom-from-the-failing-run"


def _keep(st: Store, fp: str, cwd: str, *, fix_b: str = RAW_FIX, eval_: str = "pytest -q", fix_k: str = "pin") -> None:
    rec = {"fp": fp, "err": RAW_ERR, "command": "pytest -q", "cwd": cwd, "first_ts": NOW - 60}
    assert localfix.record_fix(st, rec, {"ok": True, "fix_k": fix_k, "fix_b": fix_b, "eval": eval_}, "pytest -q", now=NOW)


def _repo(tmp: Path, name: str) -> Path:
    r = tmp / name
    (r / ".git").mkdir(parents=True)
    return r


def _tomb(st: Store, fp: str) -> dict:
    data = st.get_draft("fxt_" + fp[:24])
    assert data is not None
    return data


def test_tombstone_carries_reason_hash_and_dropped_at_but_no_fix_text(tmp_path):
    st = Store(tmp_path / "i.sqlite")
    _keep(st, "a" * 40, str(_repo(tmp_path, "r")))
    res = localfix.forget("aaaaaaaa", store=st)
    t = _tomb(st, "a" * 40)
    assert t["kind"] == "local_fix_forgotten" and t["fp"] == "a" * 40
    assert t["reason"] == "fingerprint"
    assert len(t["hash"]) == 32 and all(c in "0123456789abcdef" for c in t["hash"])
    assert t["dropped_at"] and t["ts"] >= t["dropped_at"]
    raw = json.dumps(t)
    assert RAW_FIX not in raw and RAW_ERR not in raw and "secretish" not in raw and "pytest" not in raw
    item = res["forgotten"][0]
    assert item["reason"] == "fingerprint" and item["hash"] == t["hash"]


def test_the_hash_is_stable_per_fix_and_differs_between_fixes(tmp_path):
    r = str(_repo(tmp_path, "r"))
    hashes = []
    for i, body in enumerate((RAW_FIX, RAW_FIX, "+another==1.0")):
        st = Store(tmp_path / f"i{i}.sqlite")
        _keep(st, "b" * 40, r, fix_b=body)
        hashes.append(localfix.forget("bbbbbbbb", store=st)["forgotten"][0]["hash"])
    assert hashes[0] == hashes[1] != hashes[2]
    import hashlib

    assert hashes[0] == hashlib.sha256("\0".join(["pin", RAW_FIX, "pytest -q"]).encode()).hexdigest()[:32]


def test_a_fix_with_no_body_hashes_the_empty_string_deterministically(tmp_path):
    st = Store(tmp_path / "i.sqlite")
    _keep(st, "c" * 40, str(_repo(tmp_path, "r")), fix_b="", eval_="", fix_k="")
    assert localfix.forget("cccccccc", store=st)["forgotten"][0]["hash"] == localfix._fix_hash({})


def test_selectors_are_recorded(tmp_path):
    st = Store(tmp_path / "i.sqlite")
    r1, r2 = _repo(tmp_path, "r1"), _repo(tmp_path, "r2")
    _keep(st, "1" * 40, str(r1))
    _keep(st, "2" * 40, str(r2))
    localfix.forget(repo=str(r1), store=st)
    assert _tomb(st, "1" * 40)["reason"] == "repo"
    localfix.forget(all_fixes=True, store=st)
    assert _tomb(st, "2" * 40)["reason"] == "all"


def test_reason_is_one_line_redacted_and_capped(tmp_path):
    st = Store(tmp_path / "i.sqlite")
    token = "ghp_" + "A1b2C3d4E5" * 4
    _keep(st, "d" * 40, str(_repo(tmp_path, "r")))
    localfix.forget("dddddddd", store=st, note=f"smoke\ntest   {token}")
    t = _tomb(st, "d" * 40)
    assert t["reason"].startswith("fingerprint: smoke test ") and "\n" not in t["reason"]
    assert token not in json.dumps(t) and "A1b2C3d4E5A1b2C3" not in json.dumps(t)
    _keep(st, "e" * 40, str(_repo(tmp_path, "r2")))
    localfix.forget("eeeeeeee", store=st, note="x" * 500)
    assert len(_tomb(st, "e" * 40)["reason"]) == 120


def test_cli_reason_flag_and_json(tmp_path, capsys):
    db = tmp_path / "i.sqlite"
    st = Store(db)
    _keep(st, "f" * 40, str(_repo(tmp_path, "r")))
    assert main(["--db", str(db), "forget", "ffffffff", "--reason", "wrong repo", "--fmt", "json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["reason"] == "forgotten"  # the top-level status key is unchanged
    assert out["forgotten"][0]["reason"] == "fingerprint: wrong repo" and len(out["forgotten"][0]["hash"]) == 32
    assert _tomb(Store(db), "f" * 40)["reason"] == "fingerprint: wrong repo"


def test_text_output_is_unchanged_without_reason(tmp_path, capsys):
    db = tmp_path / "i.sqlite"
    _keep(Store(db), "9" * 40, str(_repo(tmp_path, "r")))
    assert main(["--db", str(db), "forget", "99999999"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "forgot 999999999999  pytest -q"
    assert out[1] == "CLAIMIDX forgot 1 kept fix(es) on this machine, removed 1 impact row(s). Local only."
    assert len(out) == 2


def test_tombstone_ts_and_the_no_reimport_rule_are_unchanged(tmp_path, monkeypatch):
    st = Store(tmp_path / "i.sqlite")
    _keep(st, "7" * 40, str(_repo(tmp_path, "r")))
    assert localfix.tombstone_ts(st, "7" * 40) == ""
    localfix.forget("77777777", store=st, note="why")
    assert localfix.tombstone_ts(st, "7" * 40) == _tomb(st, "7" * 40)["ts"] != ""
    # an old-style tombstone (no reason/hash/dropped_at) still reads
    st.put_draft("fxt_" + "8" * 24, "8" * 40, {"kind": "local_fix_forgotten", "fp": "8" * 40, "ts": "2026-01-01T00:00:00Z"}, "2026-01-01T00:00:00Z")
    assert localfix.tombstone_ts(st, "8" * 40) == "2026-01-01T00:00:00Z"


def test_a_forgotten_fix_is_still_not_reimported_and_nothing_of_the_tombstone_syncs(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "a" / "config.json"))
    sa = Store(tmp_path / "a.sqlite")
    _cfg, code = privsync.init(str(shared), "desk")
    _keep(sa, "d" * 40, "/x/proj")
    privsync.run(sa)
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "b" / "config.json"))
    sb = Store(tmp_path / "b.sqlite")
    privsync.join(code, str(shared), "hub")
    assert privsync.run(sb)["imported"] == 1
    localfix.forget("dddddddd", store=sb, note="not mine")
    before = sorted(p.name for p in shared.rglob("*") if p.is_file())
    assert privsync.run(sb)["imported"] == 0
    assert localfix.recall_fp(sb, "d" * 40) is None
    after = sorted(p.name for p in shared.rglob("*") if p.is_file())
    assert after == before  # forgetting writes nothing to the sync folder
    blob = b"".join(p.read_bytes() for p in shared.rglob("*") if p.is_file())
    for needle in (b"local_fix_forgotten", b"not mine", b"fxt_"):
        assert needle not in blob
    assert privsync.preview(sb)["records"] == []  # a tombstone is not an outgoing record
