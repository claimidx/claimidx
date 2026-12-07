"""Private sync of local fix memory: opt-in per machine, end-to-end encrypted, never the public commons."""

from __future__ import annotations

import ast
import io
import json
import socket
import sys
from pathlib import Path

import pytest

from claimidx import localfix, privsync
from claimidx.cli import main
from claimidx.store import Store

FP = "a" * 40
FIX = "-requests==2.31.0\n+requests==2.32.3"


class Machine:
    """One of the user's machines: its own config dir and its own index."""

    def __init__(self, root: Path, name: str):
        self.dir = root / name
        self.dir.mkdir(parents=True)
        self.config = self.dir / "config.json"
        self.db = self.dir / "index.sqlite"
        self.name = name

    def use(self, monkeypatch) -> Store:
        monkeypatch.setenv("CLAIMIDX_CONFIG", str(self.config))
        return Store(self.db)


def _keep(store: Store, fp: str = FP, fix: str = FIX, *, cwd: str = "/home/joe/work/proj", now: float = 1_800_000_000.0) -> dict:
    rec = {"fp": fp, "err": "ImportError: cannot import name 'x'", "command": "pytest -q", "cwd": cwd, "first_ts": now - 120}
    draft = {"ok": True, "fix_k": "pin", "fix_b": fix, "eval": "pytest -q"}
    saved = localfix.record_fix(store, rec, draft, "pytest -q", now=now)
    assert saved
    return saved


def _claims(store: Store) -> int:
    with store._conn() as con:
        return int(con.execute("SELECT COUNT(*) FROM claims").fetchone()[0])


def _events(store: Store) -> int:
    with store._conn() as con:
        return int(con.execute("SELECT COUNT(*) FROM events").fetchone()[0])


@pytest.fixture
def no_network(monkeypatch):
    def _refuse(*a, **k):
        raise AssertionError("private sync must never touch the network")

    monkeypatch.setattr(socket.socket, "connect", _refuse)
    monkeypatch.setattr(socket, "create_connection", _refuse)


@pytest.fixture
def pair(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    a, b = Machine(tmp_path, "desk"), Machine(tmp_path, "hub")
    sa = a.use(monkeypatch)
    _cfg, code = privsync.init(str(shared), "desk")
    return a, b, sa, code, shared


def test_off_by_default_and_disabled_machine_neither_reads_nor_writes(tmp_path, monkeypatch, no_network):
    shared = tmp_path / "shared"
    shared.mkdir()
    poison = shared / privsync._SUBDIR / ("0" * 32)
    poison.mkdir(parents=True)
    (poison / ("1" * 32 + ".bin")).write_bytes(b"x" * 100)
    m = Machine(tmp_path, "solo")
    st = m.use(monkeypatch)
    _keep(st)
    assert privsync.enabled() is False
    assert not privsync.config_file().exists()
    before = sorted(p.name for p in shared.rglob("*"))
    calls: list[str] = []
    real_read = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: calls.append(str(self)) or real_read(self))
    res = privsync.run(st)
    assert res == {"enabled": False, "exported": 0, "imported": 0, "rejected": 0}
    assert privsync.preview(st) == {"enabled": False, "records": []}
    assert calls == []  # read nothing from the folder
    assert sorted(p.name for p in shared.rglob("*")) == before  # wrote nothing
    assert not privsync.state_file().exists()


def test_no_env_var_turns_it_on(tmp_path, monkeypatch):
    for k in ("CLAIMIDX_PRIVATE_SYNC", "CLAIMIDX_SYNC_PRIVATE", "CLAIMIDX_SYNC", "CLAIMIDX_SHARE"):
        monkeypatch.setenv(k, "1")
    Machine(tmp_path, "m").use(monkeypatch)
    assert privsync.enabled() is False


def test_encrypted_round_trip_between_two_machines(pair, monkeypatch, no_network):
    a, b, sa, code, shared = pair
    _keep(sa)
    assert privsync.run(sa)["exported"] == 1
    files = list((shared / privsync._SUBDIR).rglob("*.bin"))
    assert len(files) == 1
    blob = files[0].read_bytes()
    for plain in (FP.encode(), b"requests", b"pytest", b"ImportError", b"/home/joe", b"desk"):
        assert plain not in blob  # the folder only ever sees ciphertext
    assert FP[:12] not in files[0].name

    sb = b.use(monkeypatch)
    privsync.join(code, str(shared), "hub")
    assert localfix.recall_fp(sb, FP) is None
    res = privsync.run(sb)
    assert res["imported"] == 1 and res["rejected"] == 0
    got = localfix.recall_fp(sb, FP)
    assert got and got["fix_b"] == FIX and got["match"] == "fingerprint"
    assert got["cwd"] == "proj" and got["origin"] == "desk"  # no absolute path travels
    text = localfix.format_recall(got)
    assert "on your machine desk" in text and FIX.splitlines()[1] in text
    assert privsync.run(sb)["exported"] == 0  # an imported fix is not echoed back


def test_tampered_or_foreign_data_is_rejected(pair, monkeypatch, no_network):
    a, b, sa, code, shared = pair
    _keep(sa)
    privsync.run(sa)
    f = next((shared / privsync._SUBDIR).rglob("*.bin"))
    raw = bytearray(f.read_bytes())
    raw[-5] ^= 0x01
    f.write_bytes(bytes(raw))
    gdir = f.parent
    (gdir / ("f" * 32 + ".bin")).write_bytes(b"CIXPS1" + b"\0" * 64)  # forged
    (gdir / "not-a-record.bin").write_bytes(b"junk")
    sb = b.use(monkeypatch)
    privsync.join(code, str(shared), "hub")
    res = privsync.run(sb)
    assert res["imported"] == 0 and res["rejected"] == 3
    assert localfix.recall_fp(sb, FP) is None


def test_renamed_record_and_wrong_key_are_rejected(pair, monkeypatch):
    a, b, sa, code, shared = pair
    cfg = privsync.load_config()
    key, group = privsync._key(cfg), cfg["group"]
    rid = privsync.record_id(key, FP)
    blob = privsync.seal(key, group, rid, {"v": 1, "fp": FP})
    assert privsync.open_sealed(key, group, rid, blob) == {"v": 1, "fp": FP}
    assert privsync.open_sealed(key, group, "b" * 32, blob) is None  # moved onto another id
    assert privsync.open_sealed(b"\x01" * 32, group, rid, blob) is None  # another group's key
    assert privsync.open_sealed(key, "c" * 32, rid, blob) is None  # another group id


def test_join_code_validation():
    code = privsync.make_code("ab" * 16, b"\x07" * 32)
    assert privsync.parse_code(code) == ("ab" * 16, b"\x07" * 32)
    for bad in ("", "nope", code[:-1] + ("0" if code[-1] != "0" else "1"), code[:20], "cixps1-AAAA-000000"):
        with pytest.raises(privsync.SyncError):
            privsync.parse_code(bad)


def test_commons_stays_untouched(pair, monkeypatch, tmp_path, no_network):
    a, b, sa, code, shared = pair
    outbox = Path(str(tmp_path / "outbox.jsonl"))
    _keep(sa)
    claims_a, events_a = _claims(sa), _events(sa)
    privsync.run(sa)
    sb = b.use(monkeypatch)
    privsync.join(code, str(shared), "hub")
    claims_b = _claims(sb)
    privsync.run(sb)
    assert _claims(sa) == claims_a and _claims(sb) == claims_b
    assert _events(sa) == events_a  # no share/publish/stage events
    assert not outbox.exists()
    with sb._conn() as con:
        kinds = {r[0] for r in con.execute("SELECT kind FROM events")}
    assert not kinds & {"publish", "share", "commons-push", "home-push"}
    assert all(r.get("kind") == localfix.KIND for r in sb.iter_drafts(localfix._ID_PREFIX))


def test_privsync_imports_no_commons_code_and_nothing_imports_it():
    src = Path(privsync.__file__).read_text(encoding="utf-8")
    mods: set[str] = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ImportFrom):
            mods.add((node.module or "").lstrip("."))
            mods.update(a.name for a in node.names if not node.module)
        elif isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
    assert mods <= {
        "__future__",
        "base64",
        "hashlib",
        "hmac",
        "json",
        "os",
        "re",
        "secrets",
        "time",
        "pathlib",
        "typing",
        "config",
        "perms",
        "security",
        "localfix",
        "cryptography.exceptions",
        "cryptography.hazmat.primitives.ciphers.aead",
    }, mods
    pkg = Path(privsync.__file__).parent
    for py in pkg.glob("*.py"):
        if py.name in {"privsync.py", "cli.py"}:
            continue
        text = py.read_text(encoding="utf-8")
        assert "privsync" not in text, py.name  # share/home/public/hook never reach private sync


def test_secrets_never_travel_and_nosync_repo_is_skipped(pair, monkeypatch, tmp_path):
    a, b, sa, code, shared = pair
    repo = tmp_path / "secret-repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / ".claimidx-nosync").write_text("", encoding="utf-8")
    _keep(sa, fp="b" * 40, cwd=str(repo / "sub"))
    _keep(sa, fp="c" * 40, fix="+X=1")
    sa.put_draft(
        localfix._rid("d" * 40), "d" * 40, {"kind": localfix.KIND, "fp": "d" * 40, "fix_b": "token=ghp_" + "A" * 36, "ts": "2027-01-01T00:00:00+00:00"}, "2027"
    )
    shown = privsync.preview(sa)["records"]
    assert [r["fp"] for r in shown] == ["c" * 12]
    assert privsync.run(sa)["exported"] == 1


def test_merge_rule_newer_wins_but_empty_never_replaces_a_fix(pair, monkeypatch):
    a, b, sa, code, shared = pair
    _keep(sa, now=1_800_000_000.0)
    privsync.run(sa)
    sb = b.use(monkeypatch)
    privsync.join(code, str(shared), "hub")
    _keep(sb, fix="+mine", now=1_900_000_000.0)  # hub's own newer fix
    assert privsync.run(sb)["imported"] == 0
    assert sb.get_draft(localfix._rid(FP))["fix_b"] == "+mine"
    sa2 = a.use(monkeypatch)
    assert privsync.run(sa2)["imported"] == 1  # desk takes hub's newer fix
    assert sa2.get_draft(localfix._rid(FP))["fix_b"] == "+mine"
    assert privsync._accept({"kind": localfix.KIND, "ts": "1", "fix_b": "+x"}, {"ts": "2", "fix_b": ""}) is False


def test_cli_init_join_run_off(tmp_path, monkeypatch, capsys, no_network):
    shared = tmp_path / "shared"
    shared.mkdir()
    a, b = Machine(tmp_path, "desk"), Machine(tmp_path, "hub")
    sa = a.use(monkeypatch)
    _keep(sa)
    assert main(["--db", str(a.db), "sync-private", "init", "--folder", str(shared), "--machine", "desk"]) == 0
    out = capsys.readouterr().out
    code = next(ln for ln in out.splitlines() if ln.startswith(privsync.CODE_PREFIX))
    assert main(["--db", str(a.db), "sync-private", "run"]) == 0
    assert "sent 1" in capsys.readouterr().out
    assert main(["sync-private", "status", "--json"]) == 0
    st = capsys.readouterr().out
    assert code not in st and privsync.load_config()["key"] not in st
    b.use(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(code + "\n"))
    assert main(["--db", str(b.db), "sync-private", "join", "-", "--folder", str(shared), "--machine", "hub"]) == 0
    capsys.readouterr()
    assert main(["--db", str(b.db), "sync-private", "run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["imported"] == 1
    assert main(["sync-private", "off"]) == 0
    capsys.readouterr()
    assert privsync.enabled() is False and "key" not in privsync.load_config()
    assert main(["--db", str(b.db), "sync-private", "run"]) == 0
    assert "is off" in capsys.readouterr().out
    assert main(["sync-private", "join", "garbage", "--folder", str(shared)]) == 2


def test_rotate_locks_out_the_old_key(pair, monkeypatch):
    a, b, sa, code, shared = pair
    _keep(sa)
    _cfg, new_code = privsync.rotate()
    assert new_code != code
    privsync.run(sa)
    sb = b.use(monkeypatch)
    privsync.join(code, str(shared), "hub")  # old code
    assert privsync.run(sb)["imported"] == 0
    privsync.join(new_code, str(shared), "hub")
    assert privsync.run(sb)["imported"] == 1


def test_config_file_is_private(pair):
    import os
    import stat

    if os.name == "nt":
        pytest.skip("POSIX modes")
    assert stat.S_IMODE(privsync.config_file().stat().st_mode) == 0o600


def test_synced_fix_carries_the_failing_error_and_the_passing_check(pair, monkeypatch, no_network):
    """0.7.35 (j): a synced fix arrives with err, command and eval, and recall shows them, not only the diff."""
    a, b, sa, code, shared = pair
    _keep(sa)
    assert privsync.run(sa)["exported"] == 1
    sb = b.use(monkeypatch)
    privsync.join(code, str(shared), "hub")
    assert privsync.run(sb)["imported"] == 1
    got = localfix.recall_fp(sb, FP)
    assert got
    assert got["err"] == "ImportError: cannot import name 'x'"
    assert got["command"] == "pytest -q" and got["eval"] == "pytest -q"
    assert got["fix_b"] == FIX
    text = localfix.format_recall(got)
    assert "failed with: ImportError: cannot import name 'x'" in text
    assert "check: pytest -q" in text
    assert FIX.splitlines()[1] in text
    assert "on your machine desk" in text
    # the private record is not a claim: nothing was added to the claims table
    assert _claims(sb) == 0


def test_recall_without_a_stored_error_has_no_failed_with_line():
    text = localfix.format_recall({"fp": FP, "fix_k": "pin", "fix_b": FIX, "eval": "pytest -q", "ts": "2026-12-07T00:00:00+00:00"}, now=1_800_000_000.0)
    assert "failed with:" not in text and "check: pytest -q" in text


def test_failed_with_line_is_one_short_line():
    long_err = "Boom: " + "x" * 400 + "\nsecond line"
    text = localfix.format_recall({"fp": FP, "err": long_err, "fix_b": FIX, "ts": "2026-12-07T00:00:00+00:00"}, now=1_800_000_000.0)
    line = next(ln for ln in text.splitlines() if ln.startswith("failed with:"))
    assert len(line) < 190 and "second line" not in line
