"""0.7.37 rc2: MCP write mint-once, read-only commands never mint or create the index, identity lock,
init re-adoption, Kept line last on a merged 2>&1 stream, ASCII console punctuation, stats test filter."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from claimidx import team
from claimidx.store import Store

ROOT = Path(__file__).resolve().parents[1]
KEPT = "Kept locally. Sharing is optional: claimidx share --help"


def _fresh_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAIMIDX_") and k not in {"HOME", "USERPROFILE"}}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        CLAIMIDX_COMMONS="0",
        PYTHONPATH=str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", ""),
    )
    return env


def _cli(home: Path, *args: str, stdin: str | None = None, cwd: Path | None = None, merge: bool = False):
    return subprocess.run(
        [sys.executable, "-m", "claimidx", *args],
        input=stdin,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if merge else subprocess.PIPE,
        env=_fresh_env(home),
        cwd=str(cwd or home),
        timeout=120,
    )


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
    monkeypatch.setattr(team, "_READ_ONLY", False)
    monkeypatch.setattr(team, "_INIT_DB", None)
    return home


def _init_events(db: Path) -> list[str]:
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return [r[0] for r in con.execute("SELECT actor FROM events WHERE kind = 'init'")]
    finally:
        con.close()


# --- (3) read-only commands: 'no identity yet; run claimidx init', write nothing ---------------------------


@pytest.mark.parametrize(
    "args", [["doctor"], ["doctor", "--json"], ["whoami"], ["impact", "--offline"], ["ask", "ModuleNotFoundError: No module named zzrc2ro"]]
)
def test_read_only_commands_report_no_identity_and_write_nothing(tmp_path, args):
    home = tmp_path / "fresh"
    home.mkdir()
    r = _cli(home, *args)
    assert team.READ_ONLY_NO_IDENTITY == "no identity yet; run claimidx init"
    assert "no identity yet; run claimidx init" in (r.stderr or ""), (r.stdout[-500:], r.stderr[-500:])
    assert not (home / ".claimidx").exists(), sorted(p.name for p in (home / ".claimidx").iterdir())


def test_read_only_flag_does_not_leak_to_later_calls(fresh):
    from claimidx.cli import main

    main(["doctor"])
    assert team._READ_ONLY is False and team._NO_MINT is False


# --- (4) identity lock + init re-adoption -------------------------------------------------------------------


def test_eight_parallel_first_runs_mint_one_identity(tmp_path):
    home = tmp_path / "fresh"
    home.mkdir()
    procs = [
        subprocess.Popen(
            [sys.executable, "-m", "claimidx", "run", "--", sys.executable, "-c", f"import sys; sys.stderr.write('ValueError: boom{i}\\n'); sys.exit(1)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=_fresh_env(home),
            cwd=str(home),
        )
        for i in range(8)
    ]
    for p in procs:
        p.wait(timeout=120)
    owners = {json.loads((home / ".claimidx" / "config.json").read_text())["owner"]}
    assert len(owners) == 1
    inits = _init_events(home / ".claimidx" / "index.sqlite")
    assert len(inits) == 1 and inits[0] in owners, inits


def test_eight_parallel_inits_mint_one_identity_and_one_init_event(tmp_path):
    home = tmp_path / "fresh"
    home.mkdir()
    procs = [
        subprocess.Popen(
            [sys.executable, "-m", "claimidx", "init", "--offline", "--no-hooks"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=_fresh_env(home),
            cwd=str(home),
        )
        for _ in range(8)
    ]
    for p in procs:
        p.wait(timeout=120)
    owner = json.loads((home / ".claimidx" / "config.json").read_text())["owner"]
    assert _init_events(home / ".claimidx" / "index.sqlite") == [owner]


def test_repeated_init_readopts_without_duplicate_init_event(tmp_path):
    home = tmp_path / "fresh"
    home.mkdir()
    owners = []
    for _ in range(3):
        r = _cli(home, "init", "--offline", "--no-hooks")
        assert r.returncode == 0, r.stderr
        owners.append(json.loads((home / ".claimidx" / "config.json").read_text())["owner"])
    assert len(set(owners)) == 1
    assert _init_events(home / ".claimidx" / "index.sqlite") == [owners[0]]


# --- (1) MCP: explicit claim/capture mint once and persist identity.json; hook never mints ------------------


def _mcp(store, name, args=None):
    from claimidx import mcp_server as m

    r = m.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}}, store)
    return r["result"]["content"][0]["text"]


def test_mcp_capture_then_claim_share_one_persisted_identity(fresh, tmp_path, monkeypatch):
    monkeypatch.setattr(team, "_NO_MINT", True)  # MCP server default
    st = Store(fresh / ".claimidx" / "index.sqlite")
    _mcp(st, "claimidx_capture", {"error_text": "ModuleNotFoundError: No module named 'zzrc2mcp'", "fix": "pip install zzrc2mcp"})
    key = fresh / ".claimidx" / "identity.json"
    assert key.exists()
    own = json.loads((fresh / ".claimidx" / "config.json").read_text())["owner"]
    before = key.read_bytes()
    tree = tmp_path / "tree"
    tree.mkdir()
    from claimidx.env import remember_failure

    remember_failure("ModuleNotFoundError: No module named 'zzrc2mcp2'", cwd=str(tree), eco="py")
    _mcp(st, "claimidx_claim", {"yes": True, "fix": "pip install zzrc2mcp2", "no_diff": True, "no_clean_room": True, "cwd": str(tree)})
    assert key.read_bytes() == before
    assert json.loads((fresh / ".claimidx" / "config.json").read_text())["owner"] == own
    assert _init_events(st.path) == [own]
    # sensors/reads after that still do not mint a second identity
    _mcp(st, "claimidx_ask", {"err": "ModuleNotFoundError: No module named 'zzrc2mcp3'"})
    assert json.loads((fresh / ".claimidx" / "config.json").read_text())["owner"] == own


# --- (5) nothing on stderr after the Kept line -------------------------------------------------------------


def _seed_failure(home: Path, tree: Path, mod: str) -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            f"from claimidx.env import remember_failure; remember_failure('ModuleNotFoundError: No module named {mod}', command='python t.py', cwd={str(tree)!r}, eco='py')",
        ],
        env={**_fresh_env(home), "CLAIMIDX_OWNER": "did:claimidx:rc2kept"},
        check=True,
    )


@pytest.mark.parametrize("extra", [[], ["--local"]])
def test_claim_yes_merged_stream_ends_on_kept_and_stderr_is_empty(tmp_path, extra):
    home = tmp_path / "h"
    home.mkdir()
    tree = tmp_path / "tree"
    tree.mkdir()
    mod = "zzkept" + ("l" if extra else "a")
    _seed_failure(home, tree, mod)
    env = {**_fresh_env(home), "CLAIMIDX_OWNER": "did:claimidx:rc2kept"}
    base = [sys.executable, "-m", "claimidx", "claim", "--yes", "--no-diff", "--no-clean-room", *extra, "--fix", f"pip install {mod}"]
    merged = subprocess.run(base, cwd=str(tree), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
    lines = [ln for ln in merged.stdout.splitlines() if ln.strip()]
    assert lines[-1] == KEPT, merged.stdout
    assert merged.stdout.count(KEPT) == 1
    _seed_failure(home, tree, mod + "b")
    split = subprocess.run(
        [sys.executable, "-m", "claimidx", "claim", "--yes", "--no-diff", "--no-clean-room", *extra, "--fix", f"pip install {mod}b"],
        cwd=str(tree),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=120,
    )
    assert split.stderr == "", split.stderr
    assert split.stdout.rstrip().splitlines()[-1] == KEPT


# --- (6) ASCII console punctuation --------------------------------------------------------------------------


def test_console_output_has_no_em_dash_or_arrows(tmp_path):
    home = tmp_path / "fresh"
    home.mkdir()
    blob = ""
    for args in (
        ["--help"],
        ["doctor"],
        ["whoami"],
        ["ask", "ModuleNotFoundError: No module named zzascii"],
        ["init", "--offline", "--no-hooks"],
        ["funnel"],
        ["stats"],
    ):
        r = _cli(home, *args)
        blob += (r.stdout or "") + (r.stderr or "")
    tree = tmp_path / "tree"
    tree.mkdir()
    _seed_failure(home, tree, "zzascii2")
    r = subprocess.run(
        [sys.executable, "-m", "claimidx", "claim", "--yes", "--no-diff", "--no-clean-room", "--fix", "pip install zzascii2"],
        cwd=str(tree),
        env={**_fresh_env(home), "CLAIMIDX_OWNER": "did:claimidx:rc2kept"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=120,
    )
    blob += r.stdout
    for ch in ("\u2014", "\u2192", "\u2026"):  # the funnel legend keeps its documented (≈hold) labels
        assert ch not in blob, (ch, [ln for ln in blob.splitlines() if ch in ln][:3])


# --- (7) stats test filter ----------------------------------------------------------------------------------


def test_stats_filter_only_known_test_identities_and_homes():
    from claimidx import usage

    for did in ("did:claimidx:latest", "did:claimidx:tester", "did:claimidx:contest", "did:claimidx:agent-e6f17f"):
        assert not usage._TEST_DID.search(did), did
    for did in ("did:claimidx:test", "did:claimidx:test-bot", "did:claimidx:falsifier-0737-py311"):
        assert usage._TEST_DID.search(did), did
    for path in ("/home/joe/Projects/smokehouse", "/home/joe/src/latest-app"):
        assert not usage._TEST_PATH.search(path), path
    for path in ("/workspace/pathb-falsifier-0.7.37rc1-20261207/x", "/tmp/pytest-of-runner/pytest-1/t", "C:\\Users\\Administrator\\claimidx-0737-win-test\\r"):
        assert usage._TEST_PATH.search(path), path
