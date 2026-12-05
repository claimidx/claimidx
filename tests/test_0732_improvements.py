"""Tests for the 0.7.32 improvements bundle (#1-#7)."""

from __future__ import annotations

import http.client
import json
import subprocess
from pathlib import Path

import pytest

from claimidx import apply, cli, env, home, hook, loopkey, mcp_server, upgrade
from claimidx.store import Store


def _mcp_call(store: Store, name: str, arguments: dict | None = None) -> dict:
    resp = mcp_server.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}},
        store,
    )
    assert "result" in resp, resp
    return resp["result"]["structuredContent"]


# ---- #1: claimidx_init MCP tool ----------------------------------------------


def test_mcp_init_onboards_and_preserves_existing_identity(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.delenv("CLAIMIDX_OWNER", raising=False)
    monkeypatch.delenv("CLAIMIDX_AGENT", raising=False)
    store = Store(str(tmp_path / "ix.sqlite"))

    # Listed in full and core catalogs
    assert any(t["name"] == "claimidx_init" for t in mcp_server.TOOLS)
    assert "claimidx_init" in mcp_server.CORE_TOOL_NAMES

    # First init with explicit agent name (offline)
    out1 = _mcp_call(store, "claimidx_init", {"agent": "mcp-scout", "offline": True})
    assert out1["ok"] is True
    assert out1["agent"] == "mcp-scout"
    assert out1["owner"] == "did:claimidx:mcp-scout"
    assert out1["seeded"] > 0
    assert Path(out1["config"]).exists()

    # Doctor is now ok=True
    doc = _mcp_call(store, "claimidx_doctor", {})
    assert doc["ok"] is True
    assert doc["whoami"]["did"] == "did:claimidx:mcp-scout"

    # Re-running bare claimidx_init preserves existing identity
    monkeypatch.delenv("CLAIMIDX_OWNER", raising=False)
    monkeypatch.delenv("CLAIMIDX_AGENT", raising=False)
    out2 = _mcp_call(store, "claimidx_init", {"offline": True})
    assert out2["owner"] == "did:claimidx:mcp-scout"
    assert out2["agent"] == "mcp-scout"
    assert out2["renamed"] is False


# ---- #2: home.py mid-read TimeoutError / HTTPException hardening -------------


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("timed out"),
        http.client.RemoteDisconnected("peer closed"),
        http.client.IncompleteRead(b"partial"),
        OSError("connection reset"),
    ],
)
def test_home_get_and_post_wrap_socket_and_http_exceptions(monkeypatch, exc):
    def boom(*_a, **_kw):
        raise exc

    monkeypatch.setattr(home.urllib.request, "urlopen", boom)
    with pytest.raises(home.HomeError, match="home unreachable"):
        home._get("https://example.invalid/ledger.jsonl", timeout=1.0)
    with pytest.raises(home.HomeError, match="home unreachable"):
        home._post("https://example.invalid/api/publish", {"a": 1}, timeout=1.0)


# ---- #3: --json alias for --fmt json + JSON output on claimidx upgrade -------


def test_cli_json_alias_on_doctor_and_upgrade(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("CLAIMIDX_OWNER", "did:claimidx:json-test")
    monkeypatch.setenv("CLAIMIDX_AGENT", "json-test")
    db = str(tmp_path / "ix.sqlite")

    rc_doc = cli.main(["--db", db, "doctor", "--json"])
    doc_out = json.loads(capsys.readouterr().out)
    assert "package_version" in doc_out
    assert "pip_leftovers" in doc_out
    assert rc_doc in (0, 2)

    monkeypatch.setattr(upgrade, "list_mcp_processes", lambda: [])
    rc_upg = cli.main(["--db", db, "upgrade", "--dry-run", "--json"])
    assert rc_upg == 0
    upg_out = json.loads(capsys.readouterr().out)
    assert upg_out["dry_run"] is True
    assert upg_out["ran_pip"] is False
    assert "command" in upg_out
    assert "installer" in upg_out


# ---- #4: Windows python -m claimidx.mcp_server detection + uv/pipx awareness -


def test_upgrade_detect_installer_uv_pipx_pip():
    assert upgrade.detect_installer("/home/u/.local/share/uv/tools/claimidx/bin/python") == "uv"
    assert upgrade.format_pip_upgrade_command("/home/u/.local/share/uv/tools/claimidx/bin/python") == "uv tool upgrade claimidx"
    assert upgrade.pip_upgrade_command("/home/u/.local/share/uv/tools/claimidx/bin/python") == ["uv", "tool", "upgrade", "claimidx"]

    assert upgrade.detect_installer(r"C:\Users\u\.local\pipx\venvs\claimidx\Scripts\python.exe") == "pipx"
    assert upgrade.format_pip_upgrade_command(r"C:\Users\u\.local\pipx\venvs\claimidx\Scripts\python.exe") == "pipx upgrade claimidx"

    assert upgrade.detect_installer("/usr/bin/python3") == "pip"
    assert upgrade.format_pip_upgrade_command("/usr/bin/python3") == '"/usr/bin/python3" -m pip install -U claimidx'


def test_windows_mcp_detection_finds_python_module_launch(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(argv, **_kw):
        calls.append(list(argv))
        if argv[0] == "tasklist":
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout='"python.exe","4321","Console","1","20,000 K"\n',
                stderr="",
            )
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout="4321 C:\\Python312\\python.exe -m claimidx.mcp_server\n",
            stderr="",
        )

    monkeypatch.setattr(upgrade.subprocess, "run", fake_run)
    rows = upgrade._list_mcp_windows()
    assert len(rows) == 1
    assert rows[0]["pid"] == "4321"
    assert "claimidx.mcp_server" in rows[0]["line"]
    assert any(c[0] == "powershell" for c in calls)


# ---- #5: grouped --help Core Loop + hidden leaderboard stub ------------------


def test_cli_help_groups_core_loop_and_hides_leaderboard_stub():
    help_text = cli.build_parser().format_help()
    assert "Core loop:" in help_text
    assert "share-preview" in help_text
    assert "==SUPPRESS==" not in help_text
    assert "leaderboard" not in help_text
    assert "not available right now" not in help_text


# ---- #6: apply non-UTF-8, loop_task drive-letter case, hook close line -------


def test_apply_jvm_pin_rejects_non_utf8_cleanly(tmp_path: Path):
    pom = tmp_path / "pom.xml"
    pom.write_bytes(b"<project><!-- \xe9 non-utf8 --></project>")
    with pytest.raises(ValueError, match="not valid UTF-8"):
        apply.write_java_dependency(str(tmp_path), "pom.xml", "com.example:demo:1.2.3")


def test_loop_task_normalizes_windows_drive_letter_case(monkeypatch):
    monkeypatch.delenv("CLAIMIDX_TASK", raising=False)
    monkeypatch.delenv("CLAIMIDX_SESSION", raising=False)
    assert loopkey.loop_task(r"c:\Users\dev\repo") == loopkey.loop_task(r"C:\Users\dev\repo")
    assert loopkey.loop_task("c:/Users/dev/repo") == loopkey.loop_task(r"C:\Users\dev\repo")


def test_hook_success_nudge_emits_loop_closed_at_tries_ge_2(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("CLAIMIDX_LAST_FAILURE", str(tmp_path / "last.json"))
    monkeypatch.setenv("CLAIMIDX_OWNER", "did:claimidx:hook-close")
    store = Store(str(tmp_path / "ix.sqlite"))

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
    src_file = tmp_path / "app.py"
    src_file.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)

    # Record 2 identical failures in loop table + last_failure
    cmd = "pytest -q"
    err = "AssertionError: boom"
    loopkey.apply_failure(store, command=cmd, cwd=str(tmp_path), rc=1, output=err)
    loopkey.apply_failure(store, command=cmd, cwd=str(tmp_path), rc=1, output=err)
    env.remember_failure(err, command=cmd, cwd=str(tmp_path), eco="py", rt="py@3.12")

    # Change artifact and send passing hook payload
    src_file.write_text("x = 2\n", encoding="utf-8")
    payload = json.dumps({"tool_input": {"command": cmd, "cwd": str(tmp_path)}, "tool_response": {"stdout": "1 passed"}})
    nudge = hook.success_nudge(payload, store)
    assert nudge is not None
    assert "CLAIMIDX loop closed" in nudge
    assert "CLAIMIDX fixed:" in nudge


# ---- #7: wire_agent.ps1 free of model/provider names -------------------------


def test_wire_agent_ps1_has_no_provider_names():
    root = Path(__file__).resolve().parents[1]
    text = (root / "scripts" / "wire_agent.ps1").read_text(encoding="utf-8").lower()
    for forbidden in ("grok", "claude", "codex", "openai", "anthropic", "gemini"):
        assert forbidden not in text
