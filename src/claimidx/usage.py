"""Local usage log (0.7.37): one row per recall event on this machine, and `claimidx stats`.

Local only. The `usage_log` table lives in the local index next to the claims, but nothing reads it except
`claimidx stats` on this machine: it is never synced (private sync projects a fixed field list from local
drafts), never shared, exported, pushed to a home or returned by the home API, and it is not part of any
claim. It may hold the client and model names a harness exposes (env vars, MCP clientInfo); those never
appear in public copy. ``CLAIMIDX_USAGE_LOG=0`` turns it off. Rows older than 90 days, or beyond the newest
50,000, are pruned.
"""

from __future__ import annotations

import os
import re
import statistics
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

RETENTION_DAYS = 90
MAX_ROWS = 50_000
_PRUNE_EVERY = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    event TEXT NOT NULL,
    fp TEXT NOT NULL DEFAULT '',
    command_norm TEXT NOT NULL DEFAULT '',
    surface TEXT NOT NULL DEFAULT '',
    via TEXT NOT NULL DEFAULT '',
    match TEXT NOT NULL DEFAULT '',
    cap TEXT NOT NULL DEFAULT '',
    shown INTEGER NOT NULL DEFAULT 0,
    has_fix_text INTEGER NOT NULL DEFAULT 0,
    used TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    tries INTEGER NOT NULL DEFAULT 0,
    wall_s REAL,
    client TEXT NOT NULL DEFAULT '',
    client_ver TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT ''
)
"""

UNKNOWN = "unknown"

_MCP_CLIENT: dict[str, str] = {}

# Harness markers in the environment. The value is what `stats` shows locally; never public.
_CLIENT_ENV: tuple[tuple[str, str], ...] = (
    ("CLAUDECODE", "claude-code"),
    ("CLAUDE_CODE_ENTRYPOINT", "claude-code"),
    ("CURSOR_TRACE_ID", "cursor"),
    ("CURSOR_AGENT", "cursor"),
    ("CODEX_SANDBOX", "codex"),
    ("CODEX_HOME", "codex"),
    ("GEMINI_CLI", "gemini"),
    ("GROK_SESSION_ID", "grok"),
    ("CLINE_TASK_ID", "cline"),
)
_MODEL_ENV = ("CLAIMIDX_MODEL", "ANTHROPIC_MODEL", "CLAUDE_MODEL", "OPENAI_MODEL", "CODEX_MODEL", "GEMINI_MODEL", "GROK_MODEL")


def enabled() -> bool:
    return (os.environ.get("CLAIMIDX_USAGE_LOG") or "").strip().lower() not in {"0", "false", "no", "off"}


def set_mcp_client(info: Any) -> None:
    """Remember MCP `initialize.clientInfo` for this server process (local log only)."""
    if not isinstance(info, dict):
        return
    name = str(info.get("name") or "").strip()[:80]
    ver = str(info.get("version") or "").strip()[:40]
    if name:
        _MCP_CLIENT["name"] = name
        _MCP_CLIENT["version"] = ver


def detect_client() -> tuple[str, str, str]:
    """(client, client_ver, model) from MCP clientInfo or harness env vars, when exposed. Empty otherwise."""
    client = _MCP_CLIENT.get("name") or ""
    ver = _MCP_CLIENT.get("version") or ""
    if not client:
        override = (os.environ.get("CLAIMIDX_CLIENT") or "").strip()
        if override:
            client = override[:80]
        else:
            for key, name in _CLIENT_ENV:
                if os.environ.get(key):
                    client = name
                    break
    model = ""
    for key in _MODEL_ENV:
        val = (os.environ.get(key) or "").strip()
        if val:
            model = val[:80]
            break
    return client, ver, model


def _now_iso(now: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if now is None else now, UTC).isoformat(timespec="seconds")


def log(store, event: str, *, now: float | None = None, **fields: Any) -> None:
    """Append one local usage row. Fail-open: never breaks a hook."""
    if not enabled() or store is None:
        return
    try:
        client, ver, model = detect_client()
        row = {
            "ts": _now_iso(now),
            "event": event,
            "fp": str(fields.get("fp") or "")[:64],
            "command_norm": str(fields.get("command_norm") or "")[:400],
            "surface": str(fields.get("surface") or ""),
            "via": str(fields.get("via") or ""),
            "match": str(fields.get("match") or ""),
            "cap": str(fields.get("cap") or ""),
            "shown": int(fields.get("shown") or 0),
            "has_fix_text": 1 if fields.get("has_fix_text") else 0,
            "used": str(fields.get("used") or ""),
            "outcome": str(fields.get("outcome") or ""),
            "tries": int(fields.get("tries") or 0),
            "wall_s": None if fields.get("wall_s") is None else float(fields["wall_s"]),
            "client": str(fields.get("client") or client),
            "client_ver": str(fields.get("client_ver") or ver),
            "model": str(fields.get("model") or model),
            "cwd": str(fields.get("cwd") or "")[:400],
        }
        store.usage_append(row)
    except Exception:
        pass


def match_label(via: str) -> str:
    """The `match` a recall row records: exact, alias or error (weak)."""
    return {"fingerprint": "exact", "alias": "alias", "error": "error"}.get(via or "", via or "")


def queried_since(store, fp: str, ts_iso: str) -> bool:
    """True when `claimidx recall` (CLI or MCP) was asked for this fingerprint since `ts_iso`."""
    try:
        rows = store.usage_rows(since=ts_iso, event="query")
    except Exception:
        return False
    return any(str(r.get("fp") or "")[:12] == (fp or "")[:12] for r in rows)


# --- stats ---------------------------------------------------------------------------------------------------
# 0.7.37 rc2: only known test locations / identities. A folder or command that merely contains "smoke" (for example
# a smokehouse project) and a DID that merely contains "test" (for example did:claimidx:latest) are real usage.
_SEP = r"(?:^|[\\/\s=:\"'(])"
_TEST_PATH = re.compile(
    _SEP + r"(?:ci-smoke|cix-smoke|smoke-test|test-smoke|pathb-falsifier|falsifier)[-_\w.]*"
    r"|pytest-of-|/tmp/lt\b|\\temp\\lt\b|claimidx-07\d\d-test|win-test",
    re.I,
)
_TEST_DID = re.compile(r"(?i)^did:claimidx:(?:test(?:[-_].*)?|falsifier(?:[-_].*)?|smoke-test(?:[-_].*)?|ci-smoke(?:[-_].*)?|pytest(?:[-_].*)?)$")


def _d(e: dict) -> dict:
    d = e.get("detail")
    return d if isinstance(d, dict) else {}


def _med(xs: list[float]) -> float | None:
    return round(statistics.median(xs), 1) if xs else None


def test_dids(store) -> set[str]:
    """DIDs that are throwaway test identities: test-named, or auto-minted ones that never did anything
    but init/install (falsifier and test runs write those into the real index). Never deleted, only filtered."""
    seen: dict[str, set[str]] = defaultdict(set)
    auto: set[str] = set()
    for ev in store.events(limit=1_000_000):
        actor = str(ev.get("actor") or "")
        kind = str(ev.get("kind") or ev.get("ev") or "")
        if not actor:
            continue
        seen[actor].add(kind)
        if kind == "init" and _d(ev).get("auto"):
            auto.add(actor)
    out = {a for a in seen if _TEST_DID.search(a)}
    out |= {a for a in auto if seen[a] <= {"init", "install"}}
    return out


def stats(store, *, since_days: float = 7.0, now: float | None = None) -> dict[str, Any]:
    """The per-host value metrics the 0.7.37 value check used, from this machine's local index only."""
    import json
    import platform

    from .config import load as load_config

    now = time.time() if now is None else now
    since = datetime.fromtimestamp(now, UTC) - timedelta(days=since_days)
    since_iso = since.isoformat(timespec="seconds")
    tests = test_dids(store)
    try:
        cfg = load_config() or {}
    except Exception:
        cfg = {}
    owner = str(cfg.get("owner") or "")
    tests.discard(owner)

    drafts = {}
    test_fps: set[str] = set()
    for d in store.iter_drafts("fix_", limit=100_000):
        fp12 = str(d.get("fp") or "")[:12]
        drafts[fp12] = d
        if _TEST_PATH.search(str(d.get("cwd") or "") + " " + str(d.get("command") or "")):
            test_fps.add(fp12)

    evs = [e for e in store.events(limit=1_000_000) if str(e.get("ts") or "") >= since_iso]
    excluded_events = 0
    kept: list[dict] = []
    for e in evs:
        if str(e.get("actor") or "") in tests:
            excluded_events += 1
            continue
        fp12 = str(_d(e).get("fp") or "")[:12]
        if fp12 and fp12 in test_fps:
            excluded_events += 1
            continue
        kept.append(e)

    def kind(e: dict) -> str:
        return str(e.get("kind") or e.get("ev") or "")

    asks = [e for e in kept if kind(e) in {"ask", "hook"}]
    recalls = [e for e in kept if kind(e) == "local-recall"]
    passes = [e for e in kept if kind(e) == "local-recall-pass" and _d(e).get("via") != "capture"]
    keeps = [e for e in kept if kind(e) == "local-fix"]

    def actionable(e: dict) -> bool:
        return bool(str((drafts.get(str(_d(e).get("fp") or "")[:12]) or {}).get("fix_b") or "").strip())

    failures: list[tuple[str, str]] = []
    loops_over = 0
    beyond = 0
    excluded_loops = 0
    for row in store.loop_rows():
        if _TEST_PATH.search(str(row.get("task") or "") + " " + str(row.get("command") or "")):
            excluded_loops += 1
            continue
        hist = row.get("history") or []
        recent = [h for h in hist if str(h.get("ts") or "") >= since_iso]
        for h in recent:
            if h.get("event") in {"open", "bump", "reopen"}:
                failures.append((str(h.get("fp") or row.get("fp") or "")[:12], str(h.get("ts") or "")))
        if recent and int(row.get("tries") or 0) >= 3:
            loops_over += 1
            beyond += max(0, int(row.get("tries") or 0) - 2)

    usage = [r for r in store.usage_rows(since=since_iso) if not _TEST_PATH.search(str(r.get("cwd") or "") + " " + str(r.get("command_norm") or ""))]
    recall_rows = [r for r in usage if r.get("event") in {"recall", "repeat"}]
    pass_rows = [r for r in usage if r.get("event") == "pass"]
    open_eps = {(r.get("fp"), r.get("command_norm")) for r in recall_rows if r.get("cap") == "full"} - {(r.get("fp"), r.get("command_norm")) for r in pass_rows}
    fail_count = Counter(fp for fp, _ in failures)
    recall_count = Counter(str(_d(e).get("fp") or "")[:12] for e in recalls)
    out: dict[str, Any] = {
        "v": 1,
        "host": platform.node() or "",
        "since": since_iso,
        "until": _now_iso(now),
        "excluded": {"test_dids": len(tests), "test_events": excluded_events, "test_loop_rows": excluded_loops},
        "lookups": len(asks),
        "lookup_distinct_fps": len({str(_d(e).get("fp") or "")[:12] for e in asks}),
        "lookup_hits": sum(1 for e in asks if _d(e).get("hit")),
        "failures_captured": len(failures),
        "distinct_fps": len(fail_count),
        "kept_fixes": len(keeps),
        "kept_with_fix_text": sum(1 for e in keeps if _d(e).get("has_fix")),
        "recalls": len(recalls),
        "recalls_with_fix_text": sum(1 for e in recalls if actionable(e)),
        "recall_pass": len(passes),
        "recall_pass_with_fix_text": sum(1 for e in passes if actionable(e)),
        "recall_to_pass_s_median": _med([float(_d(e).get("recall_to_pass_s") or 0) for e in passes]),
        "loop_rows_at_limit": loops_over,
        "loop_runs_beyond_limit": beyond,
        "usage": {
            "rows": len(usage),
            "recalls_by_match": dict(Counter(str(r.get("match") or "") or UNKNOWN for r in recall_rows if r.get("event") == "recall")),
            "repeats_by_cap": dict(Counter(str(r.get("cap") or "") or UNKNOWN for r in recall_rows if r.get("event") == "repeat")),
            "recalls_with_fix_text": sum(1 for r in recall_rows if r.get("event") == "recall" and r.get("has_fix_text")),
            "passes": len(pass_rows),
            "passes_by_match": dict(Counter(str(r.get("match") or "") or UNKNOWN for r in pass_rows)),
            "used": dict(Counter(str(r.get("used") or "") or UNKNOWN for r in pass_rows)),
            "pass_tries_median": _med([float(r.get("tries") or 0) for r in pass_rows if r.get("tries")]),
            "pass_wall_s_median": _med([float(r["wall_s"]) for r in pass_rows if r.get("wall_s") is not None]),
            "open_episodes": len(open_eps),
            "queries": sum(1 for r in usage if r.get("event") == "query"),
            # 0.7.37 rc3: an undetected client/model is "unknown", never an empty key (PS5.1 ConvertFrom-Json rejects "").
            "by_client": dict(Counter(str(r.get("client") or "") or UNKNOWN for r in usage)),
            "by_model": dict(Counter(str(r.get("model") or "") or UNKNOWN for r in usage)),
        },
        "top_repeated_fps": [{"fp": fp, "failures": n, "recalls": recall_count.get(fp, 0)} for fp, n in fail_count.most_common(10) if n >= 2],
    }
    json.dumps(out)  # always serializable
    return out


def format_stats(s: dict[str, Any]) -> str:
    u = s.get("usage") or {}
    lines = [
        f"ClaimIDX local stats since {s['since']} (this machine only; never shared)",
        f"lookups {s['lookups']} ({s['lookup_distinct_fps']} fps, {s['lookup_hits']} claim hits)",
        f"failures captured {s['failures_captured']} ({s['distinct_fps']} fps)",
        f"kept fixes {s['kept_fixes']} ({s['kept_with_fix_text']} with fix text)",
        f"recalls {s['recalls']} ({s['recalls_with_fix_text']} with fix text); pass after recall {s['recall_pass']} ({s['recall_pass_with_fix_text']} with fix text)",
        f"recall matches {u.get('recalls_by_match') or {}}; passes used {u.get('used') or {}}; open episodes {u.get('open_episodes', 0)}",
        f"loop rows at limit {s['loop_rows_at_limit']} ({s['loop_runs_beyond_limit']} runs beyond)",
        f"excluded test DIDs {s['excluded']['test_dids']}, test events {s['excluded']['test_events']}, test loop rows {s['excluded']['test_loop_rows']}",
    ]
    return "\n".join(lines)
