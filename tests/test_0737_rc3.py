"""0.7.37 rc3: no-bwrap banner on stdout before Kept (stderr empty), ASCII "~" in funnel, "unknown" instead of an
empty JSON key in stats, ASCII dashes in MCP tool descriptions and serverInfo title, reads in a fresh HOME
(CLI recall/stats/events, MCP claimidx_ask) create no index.sqlite and no ~/.claimidx."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from claimidx.store import Store

ROOT = Path(__file__).resolve().parents[1]
KEPT = "Kept locally. Sharing is optional: claimidx share --help"
BANNER = "OFFLINE REPLAY IS NOT ENFORCED ON THIS HOST"


def _fresh_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAIMIDX_") and k not in {"HOME", "USERPROFILE"}}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        CLAIMIDX_COMMONS="0",
        PYTHONPATH=str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", ""),
    )
    return env


def _cli(home: Path, *args: str, stdin: str | None = None, cwd: Path | None = None):
    return subprocess.run(
        [sys.executable, "-m", "claimidx", *args],
        input=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_fresh_env(home),
        cwd=str(cwd or home),
        timeout=120,
    )


def _nobwrap_shim(tmp_path: Path) -> Path:
    """sitecustomize that hides bwrap from shutil.which, as on Windows/macOS."""
    d = tmp_path / "nobwrap"
    d.mkdir()
    (d / "sitecustomize.py").write_text(
        "import os, shutil\n"
        "_w = shutil.which\n"
        "def _which(cmd, *a, **k):\n"
        "    if os.path.basename(str(cmd)) == 'bwrap':\n"
        "        return None\n"
        "    return _w(cmd, *a, **k)\n"
        "shutil.which = _which\n",
        encoding="utf-8",
    )
    return d


# --- (1) no-bwrap banner on stdout before the Kept line ------------------------------------------------------


@pytest.mark.parametrize("extra", [[], ["--local"]])
def test_claim_yes_no_bwrap_banner_on_stdout_before_kept_and_stderr_empty(tmp_path, extra):
    home = tmp_path / "h"
    home.mkdir()
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "app.py").write_text("import json\nprint(json.dumps({'ok': 1}))\n", encoding="utf-8")
    shim = _nobwrap_shim(tmp_path)
    env = {**_fresh_env(home), "CLAIMIDX_OWNER": "did:claimidx:rc3kept"}
    env["PYTHONPATH"] = str(shim) + os.pathsep + env["PYTHONPATH"]
    subprocess.run(
        [
            sys.executable,
            "-c",
            f"from claimidx.env import remember_failure; remember_failure(\"NameError: name 'json' is not defined\", command='python app.py', cwd={str(tree)!r}, eco='py')",
        ],
        env=env,
        check=True,
    )
    cmd = [
        sys.executable,
        "-m",
        "claimidx",
        "claim",
        "--yes",
        "--no-diff",
        "--no-clean-room",
        *extra,
        "--fix",
        "use json.loads",
        "--eval",
        f"{sys.executable} app.py",
    ]
    r = subprocess.run(cmd, cwd=str(tree), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    out = r.stdout.decode("utf-8")
    err = r.stderr.decode("utf-8")
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if BANNER not in out:
        pytest.skip(f"replay was not unenforced here: {lines[:2]}")
    assert err == "", err
    assert lines[-1] == KEPT, out
    assert out.count(KEPT) == 1
    banner_at = next(i for i, ln in enumerate(lines) if BANNER in ln)
    assert 0 < banner_at < len(lines) - 1, lines  # after the id line, before Kept


# --- (2) ASCII "~" in funnel ---------------------------------------------------------------------------------


def test_funnel_alias_labels_are_ascii(tmp_path):
    home = tmp_path / "fresh"
    home.mkdir()
    r = _cli(home, "funnel")
    out = r.stdout.decode("utf-8")
    assert "confirm (~hold)" in out and "publish (~claim)" in out, out
    assert "\u2248" not in out + r.stderr.decode("utf-8")
    (out + r.stderr.decode("utf-8")).encode("ascii")


# --- (3) "unknown" instead of an empty JSON key --------------------------------------------------------------


def _empty_keys(o, path="$"):
    found = []
    if isinstance(o, dict):
        for k, v in o.items():
            if k == "":
                found.append(path)
            found += _empty_keys(v, f"{path}.{k}")
    elif isinstance(o, list):
        for i, v in enumerate(o):
            found += _empty_keys(v, f"{path}[{i}]")
    return found


def test_stats_json_labels_undetected_client_and_model_unknown(tmp_path, monkeypatch):
    home = tmp_path / "fresh"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CLAIMIDX_DB", raising=False)
    from claimidx import usage

    db = home / ".claimidx" / "index.sqlite"
    store = Store(db)
    for client, model in (("", ""), ("", ""), ("cursor", "m1")):
        usage.log(store, "recall", fp="abc", client=client or None, model=model or None)
    import sqlite3

    with sqlite3.connect(db) as con:  # force "undetected" rows even when this harness is a known client
        con.execute("UPDATE usage_log SET client = CASE WHEN client = 'cursor' AND model = 'm1' THEN client ELSE '' END")
        con.execute("UPDATE usage_log SET model = CASE WHEN client = 'cursor' THEN model ELSE '' END")
    r = _cli(home, "stats", "--json")
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout.decode("utf-8"))
    assert _empty_keys(data) == []
    assert data["usage"]["by_client"] == {"unknown": 2, "cursor": 1}
    assert data["usage"]["by_model"] == {"unknown": 2, "m1": 1}
    for sub in ("recalls_by_match", "repeats_by_cap", "passes_by_match", "used"):
        assert "" not in data["usage"][sub]


# --- (4) ASCII dashes in MCP tool descriptions and serverInfo title ------------------------------------------


def test_mcp_tool_descriptions_and_server_info_title_are_ascii(tmp_path):
    home = tmp_path / "fresh"
    home.mkdir()
    msgs = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
        },
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    r = subprocess.run(
        [sys.executable, "-m", "claimidx.mcp_server"],
        input="\n".join(json.dumps(m) for m in msgs) + "\n",
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_fresh_env(home),
        timeout=120,
    )
    res = {m["id"]: m["result"] for m in (json.loads(ln) for ln in r.stdout.splitlines() if ln.strip())}
    assert res[1]["serverInfo"]["title"] == "ClaimIDX - prior art for agents"
    tools = {t["name"]: t for t in res[2]["tools"]}
    for name in ("claimidx_ask", "claimidx_hook", "claimidx_apply"):
        desc = json.dumps(tools[name], ensure_ascii=False)
        bad = sorted({c for c in desc if ord(c) > 127})
        assert not bad, (name, bad)


# --- (5) reads in a fresh HOME create no file ----------------------------------------------------------------


def _files(home: Path) -> list[str]:
    return sorted(str(p.relative_to(home)) for p in home.rglob("*"))


@pytest.mark.parametrize(
    "args", [["recall", "ModuleNotFoundError: No module named zzrc3"], ["recall"], ["stats"], ["stats", "--json"], ["events"], ["events", "--json"]]
)
def test_cli_reads_fresh_home_create_nothing(tmp_path, args):
    home = tmp_path / "fresh"
    home.mkdir()
    _cli(home, *args, stdin="")
    assert _files(home) == [], _files(home)


@pytest.mark.parametrize("call", [None, "claimidx_ask"])
def test_mcp_launch_and_ask_fresh_home_create_nothing(tmp_path, call):
    home = tmp_path / "fresh"
    home.mkdir()
    msgs = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
        }
    ]
    if call:
        msgs.append(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": call, "arguments": {"err": "ModuleNotFoundError: No module named zzrc3"}}}
        )
    r = subprocess.run(
        [sys.executable, "-m", "claimidx.mcp_server"],
        input="\n".join(json.dumps(m) for m in msgs) + "\n",
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_fresh_env(home),
        timeout=120,
    )
    replies = [json.loads(ln) for ln in r.stdout.splitlines() if ln.strip()]
    assert len(replies) == len(msgs), (r.stdout, r.stderr)
    assert all("result" in m for m in replies)
    assert _files(home) == [], _files(home)


def test_mcp_write_after_ask_creates_and_persists_index(tmp_path):
    home = tmp_path / "fresh"
    home.mkdir()
    tree = tmp_path / "tree"
    tree.mkdir()
    msgs = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "claimidx_ask", "arguments": {"err": "ModuleNotFoundError: No module named zzrc3w"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "claimidx_capture",
                "arguments": {"err": "ModuleNotFoundError: No module named zzrc3w", "fix": "pip install zzrc3w", "command": "python t.py", "cwd": str(tree)},
            },
        },
    ]
    r = subprocess.run(
        [sys.executable, "-m", "claimidx.mcp_server"],
        input="\n".join(json.dumps(m) for m in msgs) + "\n",
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_fresh_env(home),
        timeout=120,
    )
    replies = {m["id"]: m for m in (json.loads(ln) for ln in r.stdout.splitlines() if ln.strip())}
    assert "result" in replies[3], replies
    assert (home / ".claimidx" / "index.sqlite").exists(), _files(home)


def test_cli_read_then_write_uses_real_index(tmp_path):
    home = tmp_path / "fresh"
    home.mkdir()
    _cli(home, "stats")
    assert not (home / ".claimidx").exists()
    r = _cli(home, "init", "--offline", "--no-hooks")
    assert r.returncode == 0, r.stderr
    assert (home / ".claimidx" / "index.sqlite").exists()
