"""Claude Code plugin: manifests are valid, hooks call only real entry points, and nothing shares."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MARKET = ROOT / ".claude-plugin" / "marketplace.json"
PLUGIN = ROOT / "plugins" / "claimidx"
MANIFEST = PLUGIN / ".claude-plugin" / "plugin.json"
HOOKS = PLUGIN / "hooks" / "hooks.json"
MCP = PLUGIN / ".mcp.json"
LAUNCHER = PLUGIN / "scripts" / "claimidx-hook.sh"


def _load(p: Path) -> dict:
    data = json.loads(p.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _pyproject_version() -> str:
    m = re.search(r'(?m)^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert m
    return m.group(1)


def _tools_only_bin(tmp_path: Path) -> Path:
    """A PATH holding only the coreutils the launcher needs: no uvx, no claimidx."""
    d = tmp_path / "corebin"
    d.mkdir()
    for tool in ("cat", "sed", "head", "mkdir", "printf"):
        found = shutil.which(tool)
        if found:
            (d / tool).symlink_to(found)
    return d


def _plugin_files() -> list[Path]:
    return [MARKET, *(p for p in PLUGIN.rglob("*") if p.is_file() and p.suffix != ".png")]


def test_marketplace_has_required_fields_and_points_at_the_plugin():
    m = _load(MARKET)
    assert m["name"] == "claimidx"
    assert m["owner"]["name"]
    entries = m["plugins"]
    assert [e["name"] for e in entries] == ["claimidx"]
    src = entries[0]["source"]
    assert src.startswith("./") and ".." not in src
    assert (ROOT / src).resolve() == PLUGIN.resolve()


def test_plugin_manifest_matches_entry_and_package_version():
    p = _load(MANIFEST)
    assert p["name"] == "claimidx"  # entry name and manifest name must match
    assert p["version"] == _pyproject_version()
    assert p["author"]["name"]
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", p["name"])


def test_hooks_are_only_the_failure_and_pass_events():
    h = _load(HOOKS)["hooks"]
    assert set(h) == {"PostToolUseFailure", "PostToolUse"}  # no SessionStart brief, no Stop reminder
    for groups in h.values():
        for g in groups:
            assert g["matcher"] == "Bash|PowerShell"
            for hook in g["hooks"]:
                assert hook["type"] == "command"
                assert hook["command"] == 'sh "${CLAUDE_PLUGIN_ROOT}/scripts/claimidx-hook.sh"'
                assert "onFailure" not in hook  # a failed hook never blocks the host


def test_launcher_and_mcp_call_only_real_entry_points():
    scripts = set(re.findall(r'(?m)^(\S+) = "claimidx\.', (ROOT / "pyproject.toml").read_text(encoding="utf-8")))
    assert {"claimidx", "claimidx-mcp"} <= scripts
    body = LAUNCHER.read_text(encoding="utf-8")
    calls = re.findall(r"(?:claimidx hook|uvx --quiet --from \"\$SPEC\" claimidx hook)", body)
    assert calls, "launcher must run `claimidx hook`"
    for cmd in re.findall(r"\| (?:uvx [^|]*?)?(claimidx(?:-mcp)?) (\w+)", body):
        assert cmd == ("claimidx", "hook")
    from claimidx.cli import build_parser

    sub = build_parser()._subparsers._group_actions[0].choices  # type: ignore[union-attr]
    assert "hook" in sub
    server = _load(MCP)["mcpServers"]["claimidx"]
    assert server["command"] == "uvx"
    assert server["args"][-1] == "claimidx-mcp" and server["args"][-1] in scripts
    assert server["env"] == {"CLAIMIDX_MCP_TOOLS": "core"}


def test_mcp_core_set_includes_init():
    from claimidx import mcp_server

    assert "claimidx_init" in mcp_server.CORE_TOOL_NAMES


def test_launcher_pins_track_the_package_version():
    v = _pyproject_version()
    for p in (LAUNCHER, MCP):
        pins = re.findall(r"claimidx>=(\d+\.\d+\.\d+)", p.read_text(encoding="utf-8"))
        assert pins and set(pins) == {v}, p


def test_no_share_or_publish_anywhere_in_the_plugin():
    banned = re.compile(r"--share|share-yes|share_yes|--yes\b|\bpublish\b|home-push|home_push|\bsync\b|CLAIMIDX_SHARE|CLAIMIDX_COMMONS", re.I)
    for p in _plugin_files():
        text = p.read_text(encoding="utf-8")
        hits = [m.group(0) for m in banned.finditer(text)]
        assert not hits, f"{p.relative_to(ROOT)}: {hits}"


@pytest.mark.skipif(os.name == "nt" or not shutil.which("sh"), reason="needs a POSIX sh")
def test_launcher_exits_zero_with_nothing_installed_and_hints_once(tmp_path):
    payload = json.dumps({"hook_event_name": "PostToolUseFailure", "tool_name": "Bash", "tool_response": "ModuleNotFoundError: No module named zz\n"})
    env = {"PATH": str(_tools_only_bin(tmp_path)), "CLAUDE_PLUGIN_DATA": str(tmp_path / "data")}
    first = subprocess.run([str(shutil.which("sh")), str(LAUNCHER)], input=payload, capture_output=True, text=True, env=env, timeout=30)
    assert first.returncode == 0
    hint = json.loads(first.stdout)
    assert hint["hookSpecificOutput"]["hookEventName"] == "PostToolUseFailure"
    assert "pip install claimidx" in hint["hookSpecificOutput"]["additionalContext"]
    second = subprocess.run([str(shutil.which("sh")), str(LAUNCHER)], input=payload, capture_output=True, text=True, env=env, timeout=30)
    assert second.returncode == 0 and second.stdout == ""


@pytest.mark.skipif(os.name == "nt" or not shutil.which("sh"), reason="needs a POSIX sh")
def test_launcher_runs_the_installed_cli(tmp_path):
    shim = tmp_path / "bin"
    shim.mkdir()
    exe = shim / "claimidx"
    exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m claimidx "$@"\n', encoding="utf-8")
    exe.chmod(0o755)
    env = {
        "PATH": f"{shim}{os.pathsep}{_tools_only_bin(tmp_path)}",
        "PYTHONPATH": os.pathsep.join(p for p in sys.path if p),
        "CLAIMIDX_CONFIG": str(tmp_path / "config.json"),
        "CLAIMIDX_DB": str(tmp_path / "index.sqlite"),
        "CLAIMIDX_LAST_FAILURE": str(tmp_path / "last_failure.json"),
        "CLAIMIDX_OWNER": "did:claimidx:test",
        "CLAIMIDX_COMMONS": "0",
        "HOME": str(tmp_path),
    }
    payload = json.dumps(
        {
            "hook_event_name": "PostToolUseFailure",
            "tool_name": "Bash",
            "tool_input": {"command": "python t.py"},
            "cwd": str(tmp_path),
            "tool_response": "Traceback (most recent call last):\nModuleNotFoundError: No module named zz_plugin_probe\n",
        }
    )
    r = subprocess.run([str(shutil.which("sh")), str(LAUNCHER)], input=payload, capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0
    ctx = json.loads(r.stdout)["hookSpecificOutput"]
    assert ctx["hookEventName"] == "PostToolUseFailure"
    assert "CLAIMIDX" in ctx["additionalContext"]
    assert not (tmp_path / "outbox.jsonl").exists()
