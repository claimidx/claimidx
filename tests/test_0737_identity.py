"""0.7.37 (I): auto-mint lands beside its identity, one machine one identity, hook/MCP never mint."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from claimidx import team
from claimidx.cli import main
from claimidx.store import DEFAULT_DB, Store, default_db_path


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for k in ("CLAIMIDX_OWNER", "CLAIMIDX_AGENT", "CLAIMIDX_CONFIG", "CLAIMIDX_DB"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(team, "_NO_MINT", False)
    monkeypatch.setattr(team, "_NO_MINT_HINTED", False)
    monkeypatch.setattr(team, "_INIT_DB", None)
    return home


def _inits(db) -> list[str]:
    return [e["actor"] for e in Store(db).events(limit=1000) if e["kind"] == "init"]


def test_default_db_resolves_per_call(fresh):
    assert default_db_path() == fresh / ".claimidx" / "index.sqlite"
    assert str(DEFAULT_DB) == str(fresh / ".claimidx" / "index.sqlite")
    assert Store().path == fresh / ".claimidx" / "index.sqlite"


def test_init_event_follows_config_dir(fresh, tmp_path, monkeypatch):
    cfg = tmp_path / "iso" / "config.json"
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(cfg))
    own = team.resolve_owner(None)
    assert own.startswith("did:claimidx:agent-")
    assert _inits(cfg.parent / "index.sqlite") == [own]
    assert not (fresh / ".claimidx" / "index.sqlite").exists()


def test_cli_db_flag_gets_the_init(fresh, tmp_path, capsys):
    db = tmp_path / "explicit.sqlite"
    from claimidx.env import remember_failure

    tree = tmp_path / "tree"
    tree.mkdir()
    remember_failure("ModuleNotFoundError: No module named 'json'", cwd=str(tree), eco="py")
    main(["--db", str(db), "--fmt", "json", "claim", "--yes", "--no-diff", "--no-clean-room", "--fix", "pip install json"])
    capsys.readouterr()
    assert len(_inits(db)) == 1
    real = fresh / ".claimidx" / "index.sqlite"
    assert not real.exists() or _inits(real) == []


def test_name_from_key_and_readopt(fresh, monkeypatch):
    first = team.auto_identity(quiet=True)
    key = json.loads((fresh / ".claimidx" / "identity.json").read_text())["did"]
    assert first["agent"] == team.default_agent_name(key)
    # config.json lost its owner: the same identity comes back, no second DID, no second init
    (fresh / ".claimidx" / "config.json").write_text("{}")
    monkeypatch.delenv("CLAIMIDX_OWNER", raising=False)
    monkeypatch.delenv("CLAIMIDX_AGENT", raising=False)
    again = team.auto_identity(quiet=True)
    assert again["owner"] == first["owner"]
    assert _inits(fresh / ".claimidx" / "index.sqlite") == [first["owner"]]


def test_duplicate_init_skipped(fresh):
    own = team.auto_identity(quiet=True)["owner"]
    team._log_init_once(own)
    team._log_init_once(own)
    assert _inits(fresh / ".claimidx" / "index.sqlite") == [own]


def test_no_mint_mode_stays_anon_with_hint(fresh, capsys):
    team.set_no_mint(True)
    try:
        assert team.resolve_owner(None) == "did:claimidx:anon"
        assert team.resolve_owner(None) == "did:claimidx:anon"
    finally:
        team.set_no_mint(False)
    err = capsys.readouterr().err
    assert err.count("claimidx init") == 1
    assert not (fresh / ".claimidx" / "identity.json").exists()


def test_no_mint_still_readopts(fresh, monkeypatch):
    first = team.auto_identity(quiet=True)
    (fresh / ".claimidx" / "config.json").write_text("{}")
    monkeypatch.delenv("CLAIMIDX_OWNER", raising=False)
    monkeypatch.delenv("CLAIMIDX_AGENT", raising=False)
    team.set_no_mint(True)
    try:
        assert team.resolve_owner(None) == first["owner"]
    finally:
        team.set_no_mint(False)


def _payload(cwd, rc, stderr):
    return json.dumps(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "python t.py"},
            "tool_response": {"exit_code": rc, "stdout": "" if rc else "ok", "stderr": stderr},
            "cwd": str(cwd),
        }
    )


def test_hook_on_fresh_machine_keeps_fix_and_mints_nothing(fresh, tmp_path):
    """The first-run kept-fix path the falsifier uses: hook only, no init, no identity minted."""
    proj = tmp_path / "proj"
    proj.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAIMIDX_")}
    env.update(HOME=str(fresh), CLAIMIDX_COMMONS="0", CLAIMIDX_LAST_FAILURE=str(tmp_path / "lf.json"))
    err = "Traceback (most recent call last):\nModuleNotFoundError: No module named 'zzfirstrun0737'\n"
    run = lambda body: subprocess.run([sys.executable, "-m", "claimidx", "hook"], input=body, text=True, capture_output=True, env=env, cwd=proj)  # noqa: E731
    a = run(_payload(proj, 1, err))
    b = run(_payload(proj, 0, ""))
    assert a.returncode == 0 and b.returncode == 0
    assert "kept this fix" in b.stdout
    assert "claimidx init" in a.stderr
    assert not (fresh / ".claimidx" / "identity.json").exists()
    assert not (fresh / ".claimidx" / "config.json").exists()
    assert _inits(fresh / ".claimidx" / "index.sqlite") == []
    c = run(_payload(proj, 1, err))
    assert "already solved" in c.stdout


def test_doctor_warns_on_split_state_dir(fresh, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "elsewhere" / "config.json"))
    monkeypatch.setenv("CLAIMIDX_OWNER", "did:claimidx:test")
    main(["--fmt", "json", "doctor"])
    out = capsys.readouterr().out
    rows = json.loads(out[out.index("{") :]) if out.strip().startswith("{") else {}
    text = json.dumps(rows) if rows else out
    assert "state-dir" in text and "CLAIMIDX_DB" in text


def test_real_index_guard_is_installed():
    # the guard lives in tests/conftest.py (sessionstart/finish)
    assert (Path(__file__).parent / "conftest.py").read_text().count("REAL INDEX CHANGED") == 1


# --- COO follow-up: only explicit MCP write tools (claimidx_claim, claimidx_capture) may mint ---------------

HINT = "Run `claimidx init` once, or set CLAIMIDX_OWNER to a DID"


def _mcp(store, name, args=None):
    from claimidx import mcp_server as m

    r = m.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}}, store)
    return r["result"]


def _text(res) -> str:
    return res["content"][0]["text"]


@pytest.fixture
def mcp_no_mint(monkeypatch):
    monkeypatch.setattr(team, "_NO_MINT", True)  # as the MCP server main loop sets it


def test_mcp_read_on_fresh_machine_stays_anon_and_names_init(fresh, mcp_no_mint):
    st = Store(fresh / ".claimidx" / "index.sqlite")
    res = _mcp(st, "claimidx_ask", {"err": "ModuleNotFoundError: No module named 'zzmcp0737'"})
    body = json.loads(_text(res))
    assert HINT in body.get("no_identity_hint", "")
    assert not (fresh / ".claimidx" / "identity.json").exists()
    assert _inits(st.path) == []


def test_mcp_claim_mints_once_and_writes_init_to_its_store(fresh, tmp_path, mcp_no_mint, monkeypatch):
    db = fresh / ".claimidx" / "index.sqlite"
    st = Store(db)
    tree = tmp_path / "tree"
    tree.mkdir()
    from claimidx.env import remember_failure

    remember_failure("ModuleNotFoundError: No module named 'zzclaim0737'", cwd=str(tree), eco="py")
    res = _mcp(st, "claimidx_claim", {"yes": True, "fix": "pip install zzclaim0737", "no_diff": True, "no_clean_room": True, "cwd": str(tree)})
    body = json.loads(_text(res))
    assert "anonymous writes refused" not in _text(res), _text(res)[:300]
    key_path = fresh / ".claimidx" / "identity.json"
    assert key_path.exists()
    own = json.loads((fresh / ".claimidx" / "config.json").read_text())["owner"]
    assert _inits(db) == [own]
    # next explicit write re-adopts: same DID, no second init, no second key
    monkeypatch.delenv("CLAIMIDX_OWNER", raising=False)
    monkeypatch.delenv("CLAIMIDX_AGENT", raising=False)
    _mcp(st, "claimidx_capture", {"error_text": "ModuleNotFoundError: No module named 'zzcap0737'", "fix": "pip install zzcap0737"})
    assert json.loads((fresh / ".claimidx" / "config.json").read_text())["owner"] == own
    assert _inits(db) == [own]
    assert body  # claim result returned


def test_mcp_capture_mints_once(fresh, mcp_no_mint):
    st = Store(fresh / ".claimidx" / "index.sqlite")
    _mcp(st, "claimidx_capture", {"error_text": "ModuleNotFoundError: No module named 'zzcap0737'", "fix": "pip install zzcap0737"})
    assert (fresh / ".claimidx" / "identity.json").exists()
    assert len(_inits(st.path)) == 1


def test_mcp_hook_never_mints(fresh, tmp_path, mcp_no_mint):
    st = Store(fresh / ".claimidx" / "index.sqlite")
    _mcp(st, "claimidx_hook", {"input": _payload(tmp_path, 1, "ModuleNotFoundError: No module named 'zzhook0737'")})
    assert not (fresh / ".claimidx" / "identity.json").exists()
    assert _inits(st.path) == []


def test_mcp_refused_write_names_init(fresh, mcp_no_mint, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_AUTO_IDENTITY", "0")
    st = Store(fresh / ".claimidx" / "index.sqlite")
    res = _mcp(st, "claimidx_publish", {"err": "RuntimeError: zz", "fix_k": "patch", "fix_b": "x", "eval": "python -c pass", "local": True})
    t = _text(res)
    assert "claimidx init" in t and "CLAIMIDX_OWNER" in t, t[:300]
