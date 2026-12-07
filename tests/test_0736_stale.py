"""0.7.36 (h): a kept fix is marked stale (soft wording, nothing hidden) when a lockfile changed since it was kept."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from claimidx import localfix, privsync
from claimidx.cli import main
from claimidx.store import Store

NOW = 1_800_000_000.0
ERR = "E: boom"
FP = "a" * 40
LINE_START = "CLAIMIDX this fix may be stale: "


def _repo(tmp: Path, name: str = "r") -> Path:
    r = tmp / name
    (r / ".git").mkdir(parents=True)
    return r


def _keep(st: Store, cwd: Path | str, fp: str = FP, *, recalled: bool = False) -> dict:
    rec = {"fp": fp, "err": ERR, "command": "pytest -q", "cwd": str(cwd), "first_ts": NOW - 60}
    if recalled:
        rec["recalled_ts"] = NOW - 5
    got = localfix.record_fix(st, rec, {"ok": True, "fix_k": "pin", "fix_b": "+a==1", "eval": "pytest -q"}, "pytest -q", now=NOW)
    assert got
    return got


def _recall(st: Store, cwd: Path | str) -> dict:
    return localfix.recall(ERR, command="pytest -q", cwd=str(cwd), store=st)


def _fresh(res: dict) -> None:
    assert res["hit"] and "stale" not in res and "stale_files" not in res and "stale" not in res["fix"]
    assert LINE_START not in res["text"]


def _setup(tmp_path: Path, name: str = "uv.lock") -> tuple[Store, Path]:
    repo = _repo(tmp_path)
    (repo / name).write_text("version = 1\n")
    st = Store(tmp_path / "i.sqlite")
    _keep(st, repo)
    return st, repo


def test_fresh_then_stale_after_an_edit_with_the_fix_and_check_still_shown(tmp_path):
    st, repo = _setup(tmp_path)
    _fresh(_recall(st, repo))
    (repo / "uv.lock").write_text("version = 2\n")
    res = _recall(st, repo)
    assert res["hit"] and res["stale"] is True and res["stale_files"] == ["uv.lock"]
    assert res["fix"]["stale"] is True and res["fix"]["stale_files"] == ["uv.lock"]
    text = res["text"]
    assert f"{LINE_START}uv.lock changed since it was kept. Re-run the check before reusing it." in text
    assert "+a==1" in text and "check: pytest -q" in text  # nothing hidden
    assert text.rstrip().endswith("Confirm it still applies before reusing it.")
    assert res["fix"]["fix_b"] == "+a==1" and res["fix"]["check"] == "pytest -q"
    assert text.splitlines()[0].startswith(("CLAIMIDX you already solved this", "CLAIMIDX similar error"))  # the header stays first
    assert text.splitlines()[1].startswith(LINE_START)


def test_touch_crlf_rewrite_and_a_round_trip_are_not_stale(tmp_path):
    st, repo = _setup(tmp_path)
    lock = repo / "uv.lock"
    os.utime(lock, (NOW, NOW))  # mtime differs, bytes do not
    _fresh(_recall(st, repo))
    lock.write_bytes(b"version = 1\r\n")  # line endings only
    _fresh(_recall(st, repo))
    lock.write_text("branch switch\n")
    assert _recall(st, repo)["stale"] is True
    lock.write_text("version = 1\n")  # and back
    _fresh(_recall(st, repo))


def test_a_deleted_lockfile_is_stale_and_a_new_one_is_not(tmp_path):
    st, repo = _setup(tmp_path)
    (repo / "poetry.lock").write_text("added after the fix was kept\n")
    _fresh(_recall(st, repo))  # no baseline for it
    (repo / "uv.lock").unlink()
    res = _recall(st, repo)
    assert res["stale"] is True and res["stale_files"] == ["uv.lock"]


@pytest.mark.parametrize("name", localfix.LOCKFILES)
def test_every_lockfile_in_the_set_triggers(tmp_path, name):
    st, repo = _setup(tmp_path, name)
    _fresh(_recall(st, repo))
    (repo / name).write_text("changed\n")
    assert _recall(st, repo)["stale_files"] == [name]


def test_the_set_is_lockfiles_only():
    for manifest in ("requirements.txt", "constraints.txt", "pyproject.toml", "package.json", "go.mod", "Cargo.toml"):
        assert manifest not in localfix.LOCKFILES


@pytest.mark.parametrize("name", ["requirements.txt", "pyproject.toml", "package.json", "go.mod", "Cargo.toml"])
def test_editing_a_manifest_is_not_stale(tmp_path, name):
    repo = _repo(tmp_path)
    (repo / name).write_text("one\n")
    (repo / "uv.lock").write_text("x\n")
    st = Store(tmp_path / "i.sqlite")
    _keep(st, repo)
    (repo / name).write_text("two\n")
    _fresh(_recall(st, repo))


def test_no_lockfile_at_keep_time_means_nothing_is_stored_or_marked(tmp_path):
    repo = _repo(tmp_path)
    st = Store(tmp_path / "i.sqlite")
    got = _keep(st, repo)
    assert "lock" not in got and "lock" not in st.get_draft("fix_" + FP[:24])
    (repo / "uv.lock").write_text("later\n")
    _fresh(_recall(st, repo))


def test_a_record_kept_before_0_7_36_is_never_marked(tmp_path):
    st, repo = _setup(tmp_path)
    old = st.get_draft(localfix._rid(FP))
    assert old and "lock" in old
    del old["lock"]
    st.put_draft(localfix._rid(FP), FP, old, old["ts"])
    (repo / "uv.lock").write_text("changed\n")
    _fresh(_recall(st, repo))


def test_lockfile_in_the_git_root_above_the_cwd(tmp_path):
    repo = _repo(tmp_path)
    sub = repo / "pkg" / "app"
    sub.mkdir(parents=True)
    (repo / "uv.lock").write_text("root\n")
    (sub / "package-lock.json").write_text("{}\n")
    st = Store(tmp_path / "i.sqlite")
    stamp = _keep(st, sub)["lock"]
    assert sorted(stamp) == ["../../uv.lock", "package-lock.json"]
    _fresh(_recall(st, sub))
    (repo / "uv.lock").write_text("root changed\n")
    res = _recall(st, sub)
    # 0.7.37: shown relative to the repo root; the stamp keys stay as stored.
    assert res["stale_files"] == ["uv.lock"]
    (sub / "package-lock.json").write_text('{"a": 1}\n')
    assert sorted(_recall(st, sub)["stale_files"]) == ["pkg/app/package-lock.json", "uv.lock"]
    assert sorted(st.get_draft(localfix._rid(FP))["lock"]) == ["../../uv.lock", "package-lock.json"]


def test_nothing_deeper_is_walked(tmp_path):
    repo = _repo(tmp_path)
    (repo / "pkg").mkdir()
    (repo / "pkg" / "uv.lock").write_text("sub-package\n")
    st = Store(tmp_path / "i.sqlite")
    assert "lock" not in _keep(st, repo)  # a monorepo sub-package lockfile is not looked at from the root


def test_more_than_three_names_are_summarised(tmp_path):
    repo = _repo(tmp_path)
    names = ["uv.lock", "poetry.lock", "Pipfile.lock", "pdm.lock", "yarn.lock"]
    for n in names:
        (repo / n).write_text("1\n")
    st = Store(tmp_path / "i.sqlite")
    _keep(st, repo)
    for n in names:
        (repo / n).write_text("2\n")
    res = _recall(st, repo)
    assert len(res["stale_files"]) == 5
    assert f"{LINE_START}uv.lock, poetry.lock, Pipfile.lock and 2 more changed since it was kept." in res["text"]


def test_a_moved_directory_is_not_marked(tmp_path):
    st, repo = _setup(tmp_path)
    got = st.get_draft(localfix._rid(FP))
    got["cwd"] = str(tmp_path / "gone")
    st.put_draft(localfix._rid(FP), FP, got, got["ts"])
    assert "stale_files" not in (localfix.recall_fp(st, FP, cwd=str(tmp_path)) or {})
    assert localfix.stale_files(got["lock"], got["cwd"]) == []
    assert localfix.stale_files(got["lock"], "relative/dir") == []
    assert localfix.stale_files(None, str(repo)) == [] and localfix.stale_files({"x": 1}, str(repo)) == []


def test_a_pass_after_a_stale_recall_refreshes_the_stamp(tmp_path):
    st, repo = _setup(tmp_path)
    (repo / "uv.lock").write_text("version = 2\n")
    assert _recall(st, repo)["stale"] is True
    again = _keep(st, repo, recalled=True)  # the check passed after the recall (the hook's local-recall-pass path)
    assert again["reused"] is True
    _fresh(_recall(st, repo))
    assert st.get_draft(localfix._rid(FP))["fix_b"] == "+a==1"  # the first kept fix is the one that stays


def test_a_pass_in_another_repo_does_not_refresh(tmp_path):
    st, repo = _setup(tmp_path)
    other = _repo(tmp_path, "other")
    (repo / "uv.lock").write_text("version = 2\n")
    _keep(st, other, recalled=True)
    assert _recall(st, repo)["stale"] is True


def test_a_pre_0_7_36_record_gains_a_baseline_on_a_recalled_pass(tmp_path):
    st, repo = _setup(tmp_path)
    old = st.get_draft(localfix._rid(FP))
    del old["lock"]
    st.put_draft(localfix._rid(FP), FP, old, old["ts"])
    _keep(st, repo, recalled=True)
    assert "uv.lock" in st.get_draft(localfix._rid(FP))["lock"]
    (repo / "uv.lock").write_text("changed\n")
    assert _recall(st, repo)["stale"] is True


def test_the_stale_flag_is_counted_in_the_local_recall_event(tmp_path):
    st, repo = _setup(tmp_path)
    _recall(st, repo)
    (repo / "uv.lock").write_text("changed\n")
    _recall(st, repo)
    with st._conn() as con:
        rows = [json.loads(r[0]) for r in con.execute("SELECT detail FROM events WHERE kind='local-recall' ORDER BY id").fetchall()]
    assert len(rows) == 2 and "stale" not in rows[0] and rows[1]["stale"] is True


def test_a_miss_never_touches_the_lockfiles(tmp_path, monkeypatch):
    st, repo = _setup(tmp_path)
    monkeypatch.setattr(localfix, "stale_files", lambda *a, **k: pytest.fail("stale check ran on a miss"))
    res = localfix.recall("E: something else entirely", command="other", cwd=str(tmp_path), store=st)
    assert res["hit"] is False


def test_a_large_lockfile_is_not_read_when_size_and_mtime_match(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    big = repo / "package-lock.json"
    big.write_bytes(b"x" * (5 << 20))
    st = Store(tmp_path / "i.sqlite")
    _keep(st, repo)
    monkeypatch.setattr(localfix, "_lock_hash", lambda p: pytest.fail("hashed an unchanged file"))
    t0 = time.perf_counter()
    _fresh(_recall(st, repo))
    assert time.perf_counter() - t0 < 2.0
    monkeypatch.undo()
    big.write_bytes(b"y" * (5 << 20))
    t0 = time.perf_counter()
    assert _recall(st, repo)["stale"] is True
    assert time.perf_counter() - t0 < 5.0


def test_a_file_over_the_hash_limit_is_stamped_by_size_and_mtime(tmp_path, monkeypatch):
    monkeypatch.setattr(localfix, "_LOCK_HASH_MAX", 8)
    repo = _repo(tmp_path)
    (repo / "yarn.lock").write_text("0123456789abcdef")
    st = Store(tmp_path / "i.sqlite")
    stamp = _keep(st, repo)["lock"]["yarn.lock"]
    assert stamp["h"] == "" and stamp["s"] == 16
    _fresh(_recall(st, repo))
    (repo / "yarn.lock").write_text("0123456789abcdeX")
    os.utime(repo / "yarn.lock", (NOW, NOW))
    assert _recall(st, repo)["stale"] is True


def test_a_synced_fix_is_never_marked_and_the_lock_never_travels(tmp_path, monkeypatch):
    assert "lock" not in privsync._FIELDS and privsync._FIELDS == ("fp", "err", "command", "fix_k", "fix_b", "eval", "solve_s", "ts", "fix_withheld")
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "a" / "config.json"))
    sa = Store(tmp_path / "a.sqlite")
    _cfg, code = privsync.init(str(shared), "desk")
    repo = _repo(tmp_path)
    (repo / "uv.lock").write_text("a\n")
    _keep(sa, repo)
    assert "lock" in sa.get_draft(localfix._rid(FP))
    assert all("lock" not in r for r in privsync.preview(sa)["records"])
    privsync.run(sa)
    blob = b"".join(p.read_bytes() for p in shared.rglob("*") if p.is_file())
    assert b'"lock"' not in blob and b"uv.lock" not in blob
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "b" / "config.json"))
    sb = Store(tmp_path / "b.sqlite")
    privsync.join(code, str(shared), "hub")
    assert privsync.run(sb)["imported"] == 1
    row = sb.get_draft(localfix._rid(FP))
    assert row and row["synced"] is True and "lock" not in row
    got = localfix.recall_fp(sb, FP)
    assert got and got["match"] == "fingerprint" and "stale" not in got and "stale_files" not in got
    assert LINE_START not in localfix.format_recall(got)


def test_cli_recall_shows_it_in_text_and_json(tmp_path, capsys):
    st, repo = _setup(tmp_path)
    (repo / "uv.lock").write_text("changed\n")
    db = str(tmp_path / "i.sqlite")
    assert main(["--db", db, "recall", "--fmt", "json", "--command", "pytest -q", "--cwd", str(repo), ERR]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["stale"] is True and out["stale_files"] == ["uv.lock"] and out["fix"]["stale_files"] == ["uv.lock"]
    assert main(["--db", db, "recall", "--command", "pytest -q", "--cwd", str(repo), ERR]) == 0
    text = capsys.readouterr().out
    assert f"{LINE_START}uv.lock changed since it was kept. Re-run the check before reusing it." in text and "+a==1" in text


def test_mcp_recall_shows_it_and_declares_it(tmp_path):
    from claimidx import mcp_server

    st, repo = _setup(tmp_path)
    args = {"command": "pytest -q", "error_text": ERR, "cwd": str(repo)}
    assert "stale" not in mcp_server._call("claimidx_recall", args, st)
    (repo / "uv.lock").write_text("changed\n")
    res = mcp_server._call("claimidx_recall", args, st)
    assert res["stale"] is True and res["stale_files"] == ["uv.lock"] and LINE_START in res["text"]
    tool = next(t for t in mcp_server.TOOLS if t["name"] == "claimidx_recall")
    props = tool["outputSchema"]["properties"]
    assert "stale" in props and "stale_files" in props
    assert "stale_files" in tool["description"] and "lockfile" in tool["description"]


def test_the_run_wrapper_text_path_shows_it(tmp_path):
    st, repo = _setup(tmp_path)
    (repo / "uv.lock").write_text("changed\n")
    got = localfix.recall_fp(st, FP, cwd=str(repo))
    assert got and got["stale_files"] == ["uv.lock"]
    assert LINE_START in localfix.format_recall(got)
    assert LINE_START not in localfix.format_recall({k: v for k, v in got.items() if k not in ("stale", "stale_files")})


def test_local_recall_off_is_unchanged(tmp_path, monkeypatch):
    st, repo = _setup(tmp_path)
    (repo / "uv.lock").write_text("changed\n")
    monkeypatch.setenv("CLAIMIDX_LOCAL_RECALL", "0")
    res = _recall(st, repo)
    assert res["hit"] is False and res["reason"] == "disabled" and "stale" not in res


def test_no_change_to_the_fingerprint_or_the_record_fields(tmp_path):
    st, repo = _setup(tmp_path)
    (repo / "uv.lock").write_text("changed\n")
    base = localfix.failure_key(ERR, command="pytest -q", cwd=str(repo))
    again = localfix.failure_key(ERR, command="pytest -q", cwd=str(repo))
    assert base and base == again
    row = st.get_draft(localfix._rid(FP))
    assert set(row) == {"kind", "fp", "err", "command", "cwd", "fix_k", "fix_b", "fix_withheld", "eval", "solve_s", "ts", "lock"}
    with st._conn() as con:
        assert con.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0
