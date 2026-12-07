from __future__ import annotations

import os
from pathlib import Path

import pytest

# Git exports GIT_DIR / GIT_WORK_TREE / GIT_INDEX_FILE to hooks. Tests that `git init` / `git commit` in a temp tree
# would then write into the checkout that ran the hook (once: core.bare=true and test commits on the branch).
# Strip them before any test runs so every subprocess git finds only its own temp repo.
_GIT_REPO_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_QUARANTINE_PATH",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
)
for _key in list(os.environ):
    if _key in _GIT_REPO_ENV or _key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
        del os.environ[_key]


# 0.7.37 (E): fail the run if the operator's real index changes while tests run (an identity minted into it, a
# claim written to it). Captured at import, before any test moves HOME. Read-only; other processes on the
# machine (real hooks) may add ask events, so only inits, distinct actors and claims are compared.
def _account_home() -> str:
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_dir  # the account's real home, even when HOME is a throwaway dir
    except Exception:
        return os.environ.get("USERPROFILE") or os.path.expanduser("~")


_REAL_INDEXES = sorted({str(Path(_account_home()) / ".claimidx" / "index.sqlite"), "/home/box/.claimidx/index.sqlite"})


def _real_index_snapshot() -> dict[str, tuple]:
    import sqlite3

    out: dict[str, tuple] = {}
    for path in _REAL_INDEXES:
        if not os.path.exists(path):
            out[path] = ("absent",)
            continue
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            try:
                inits = con.execute("SELECT COUNT(*) FROM events WHERE kind = 'init'").fetchone()[0]
                actors = con.execute("SELECT COUNT(DISTINCT actor) FROM events").fetchone()[0]
                claims = con.execute("SELECT COUNT(*) FROM claims").fetchone()[0]
            finally:
                con.close()
            out[path] = (inits, actors, claims)
        except Exception as e:  # unreadable or locked: do not fail the run on the guard itself
            out[path] = ("unreadable", type(e).__name__)
    return out


def pytest_sessionstart(session):
    session.config._claimidx_real_index = _real_index_snapshot()


def pytest_sessionfinish(session, exitstatus):
    before = getattr(session.config, "_claimidx_real_index", None)
    if before is None or os.environ.get("CLAIMIDX_REAL_INDEX_GUARD") == "0":
        return
    after = _real_index_snapshot()
    changed = {
        p: (before.get(p), after.get(p)) for p in after if before.get(p) != after.get(p) and "unreadable" not in (before.get(p) or ()) + (after.get(p) or ())
    }
    if changed:
        import sys

        print(f"\nREAL INDEX CHANGED DURING TESTS (inits, actors, claims): {changed}", file=sys.stderr)
        session.exitstatus = 1


@pytest.fixture(autouse=True)
def isolate_claimidx(tmp_path, monkeypatch):
    """Keep tests off the operator's ~/.claimidx config, last-failure store, and live home API.

    Path overrides inherited from the shell (CLAIMIDX_LAST_FAILURE, CLAIMIDX_DB,
    CLAIMIDX_VERIFY_SEEN, …) must be redirected too: hook's 3s debounce reads
    last_failure.json, and a shared file makes later hook tests appear silent.
    """
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("CLAIMIDX_OUTBOX", str(tmp_path / "outbox.jsonl"))
    monkeypatch.setenv("CLAIMIDX_LAST_FAILURE", str(tmp_path / "last_failure.json"))
    monkeypatch.setenv("CLAIMIDX_DB", str(tmp_path / "index.sqlite"))
    monkeypatch.setenv("CLAIMIDX_VERIFY_SEEN", str(tmp_path / "verify-seen.json"))
    monkeypatch.setenv("CLAIMIDX_OWNER", "did:claimidx:test")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.delenv("CLAIMIDX_SCRATCH_DIR", raising=False)
    monkeypatch.delenv("CLAIMIDX_HOME_API", raising=False)
    monkeypatch.delenv("CLAIMIDX_HOME_TOKEN", raising=False)
    monkeypatch.delenv("CLAIMIDX_SHARE", raising=False)
    # The commons is a real public home. Tests that exercise it set CLAIMIDX_COMMONS=1 and stub the transport.
    monkeypatch.setenv("CLAIMIDX_COMMONS", "0")
    monkeypatch.delenv("CLAIMIDX_COMMONS_API", raising=False)
    monkeypatch.delenv("CLAIMIDX_CURSOR_MCP", raising=False)
    monkeypatch.delenv("CLAIMIDX_GROK_CONFIG", raising=False)
    monkeypatch.delenv("CLAIMIDX_OPENCODE_CONFIG", raising=False)
    monkeypatch.delenv("CLAIMIDX_VSCODE_MCP", raising=False)
    monkeypatch.delenv("CLAIMIDX_GEMINI_CONFIG", raising=False)
    monkeypatch.delenv("CLAIMIDX_CODEX_CONFIG", raising=False)
    monkeypatch.delenv("CLAIMIDX_CODEX_HOOKS", raising=False)
    monkeypatch.delenv("CLAIMIDX_CLINE_MCP", raising=False)
    monkeypatch.delenv("CLAIMIDX_CONTINUE_MCP", raising=False)
    monkeypatch.delenv("CLAIMIDX_WINDSURF_MCP", raising=False)
    monkeypatch.delenv("CLAIMIDX_COPILOT_HOOKS", raising=False)
    monkeypatch.delenv("COPILOT_HOME", raising=False)

    def _cursor():
        override = os.environ.get("CLAIMIDX_CURSOR_MCP")
        return Path(override) if override else tmp_path / "absent-cursor" / "mcp.json"

    def _grok():
        override = os.environ.get("CLAIMIDX_GROK_CONFIG")
        return Path(override) if override else tmp_path / "absent-grok" / "config.toml"

    def _opencode():
        override = os.environ.get("CLAIMIDX_OPENCODE_CONFIG")
        return Path(override) if override else tmp_path / "absent-opencode" / "opencode.json"

    def _vscode():
        override = os.environ.get("CLAIMIDX_VSCODE_MCP")
        return Path(override) if override else tmp_path / "absent-vscode" / "mcp.json"

    def _gemini():
        override = os.environ.get("CLAIMIDX_GEMINI_CONFIG")
        return Path(override) if override else tmp_path / "absent-gemini" / "settings.json"

    def _codex():
        override = os.environ.get("CLAIMIDX_CODEX_CONFIG")
        return Path(override) if override else tmp_path / "absent-codex" / "config.toml"

    def _codex_hooks():
        override = os.environ.get("CLAIMIDX_CODEX_HOOKS")
        return Path(override) if override else _codex().parent / "hooks.json"

    def _cline():
        override = os.environ.get("CLAIMIDX_CLINE_MCP")
        return Path(override) if override else tmp_path / "absent-cline" / "data" / "settings" / "cline_mcp_settings.json"

    def _continue():
        override = os.environ.get("CLAIMIDX_CONTINUE_MCP")
        return Path(override) if override else tmp_path / "absent-continue" / "mcpServers" / "claimidx.json"

    def _windsurf():
        override = os.environ.get("CLAIMIDX_WINDSURF_MCP")
        return Path(override) if override else tmp_path / "absent-windsurf" / "mcp_config.json"

    def _copilot_home():
        override = os.environ.get("COPILOT_HOME")
        return Path(override) if override else tmp_path / "absent-copilot"

    def _copilot():
        override = os.environ.get("CLAIMIDX_COPILOT_HOOKS")
        if override:
            return Path(override)
        return _copilot_home() / "hooks" / "claimidx.json"

    monkeypatch.setattr("claimidx.hook.cursor_mcp_path", _cursor)
    monkeypatch.setattr("claimidx.hook.grok_config_path", _grok)
    monkeypatch.setattr("claimidx.hook.opencode_config_path", _opencode)
    monkeypatch.setattr("claimidx.hook.vscode_mcp_path", _vscode)
    monkeypatch.setattr("claimidx.hook.gemini_settings_path", _gemini)
    monkeypatch.setattr("claimidx.hook.codex_config_path", _codex)
    monkeypatch.setattr("claimidx.hook.codex_hooks_path", _codex_hooks)
    monkeypatch.setattr("claimidx.hook.cline_mcp_path", _cline)
    monkeypatch.setattr("claimidx.hook.continue_mcp_path", _continue)
    monkeypatch.setattr("claimidx.hook.windsurf_mcp_path", _windsurf)
    monkeypatch.setattr("claimidx.hook._copilot_home", _copilot_home)
    monkeypatch.setattr("claimidx.hook.copilot_hooks_path", _copilot)
