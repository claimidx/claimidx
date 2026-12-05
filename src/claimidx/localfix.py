"""Local fix memory: the first-five-minutes payoff, no commons and no sharing.

When a failing command later passes (the hook or `claimidx run` already sees this), the fix is
kept on this machine, keyed by the failure's own fingerprint. The next time the same failure
shows up the agent is told what fixed it last time. Nothing here is a claim, nothing is
replayed, and nothing leaves the machine: records live in the local ``drafts`` table, never in
the outbox, the share path, or the ledger. ``CLAIMIDX_LOCAL_RECALL=0`` turns it off.

Usefulness is measured locally in the event log (``local-fix``, ``local-recall``,
``local-recall-pass``) and read back by ``claimidx impact``.
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from typing import Any

KIND = "local_fix"
_ID_PREFIX = "fix_"
_FIX_CAP = 1500
_EPISODE_S = 3600  # a repeat failure inside this window is the same episode: do not recall or count twice


def enabled() -> bool:
    return (os.environ.get("CLAIMIDX_LOCAL_RECALL") or "").strip().lower() not in {"0", "false", "no", "off"}


def _rid(fp: str) -> str:
    return _ID_PREFIX + fp[:24]


def _iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), UTC).isoformat()


def _log(store, kind: str, fp: str, detail: dict[str, Any]) -> None:
    try:
        store.log(kind, "did:claimidx:local", "", {"fp": fp[:12], **detail})
    except Exception:
        pass  # a counter must never break a hook


def record_fix(store, rec: dict[str, Any], draft: dict[str, Any] | None, command: str, *, now: float | None = None) -> dict[str, Any] | None:
    """Keep the fix that just made `command` pass. Fail-open; returns the stored record or None."""
    if not enabled():
        return None
    fp = str(rec.get("fp") or "")
    if not fp:
        return None
    from .security import SecretError, redact, redact_credentials, reject_secrets

    now = time.time() if now is None else now
    started = float(rec.get("first_ts") or rec.get("ts") or now)
    solve_s = max(0, int(now - started))
    draft = draft if isinstance(draft, dict) and draft.get("ok") else {}
    fix_b = str(draft.get("fix_b") or "")
    withheld = False
    try:
        reject_secrets(fix_b)  # on the raw text: redacting first can leave the value behind
        fix_b = redact_credentials(fix_b)
    except SecretError:
        fix_b, withheld = "", True
    prior = store.get_draft(_rid(fp))
    if prior and prior.get("kind") == KIND and rec.get("recalled_ts"):
        # This pass followed a recall of the stored fix: keep the first record, it is the one that worked.
        _log(store, "local-recall-pass", fp, _pass_detail(prior, rec, now))
        return {**prior, "reused": True}
    payload = {
        "kind": KIND,
        "fp": fp,
        "err": redact(str(rec.get("err") or ""))[:280],
        "command": redact_credentials(command or str(rec.get("command") or ""))[:400],
        "cwd": str(rec.get("cwd") or ""),
        "fix_k": str(draft.get("fix_k") or ""),
        "fix_b": fix_b[:_FIX_CAP],
        "fix_withheld": withheld,
        "eval": str(draft.get("eval") or ""),
        "solve_s": solve_s,
        "ts": _iso(now),
    }
    try:
        store.put_draft(_rid(fp), fp, payload, payload["ts"])
    except Exception:
        return None
    _log(store, "local-fix", fp, {"solve_s": solve_s, "has_fix": bool(fix_b)})
    return payload


def _pass_detail(prior: dict[str, Any], rec: dict[str, Any], now: float) -> dict[str, Any]:
    r2p = max(0, int(now - float(rec.get("recalled_ts") or now)))
    return {"recall_to_pass_s": r2p, "solve_s": int(prior.get("solve_s") or 0)}


def episode_start(prev: dict[str, Any] | None, fp: str) -> float | None:
    """When the unresolved episode for `fp` began: the first failure's time, carried across retries."""
    if not prev or prev.get("nudged") or prev.get("fp") != fp:
        return None
    try:
        return float(prev.get("first_ts") or prev.get("ts") or 0) or None
    except (TypeError, ValueError):
        return None


def episode_recalled(prev: dict[str, Any] | None, fp: str, *, now: float | None = None) -> float | None:
    """The recall timestamp when `prev` is an unresolved earlier failure of this same fingerprint."""
    if not prev or prev.get("nudged") or prev.get("fp") != fp:
        return None
    now = time.time() if now is None else now
    try:
        ts = float(prev.get("recalled_ts") or 0)
    except (TypeError, ValueError):
        return None
    return ts if ts and now - ts <= _EPISODE_S else None


def recall(store, fp: str, *, prev: dict[str, Any] | None = None, now: float | None = None) -> dict[str, Any] | None:
    """The stored fix for this fingerprint, or None. `repeat` is true inside an episode already recalled."""
    if not enabled() or not fp:
        return None
    try:
        data = store.get_draft(_rid(fp))
    except Exception:
        return None
    if not data or data.get("kind") != KIND or data.get("fp") != fp:
        return None
    now = time.time() if now is None else now
    again = episode_recalled(prev, fp, now=now)
    if again is None:
        _log(store, "local-recall", fp, {"solve_s": int(data.get("solve_s") or 0)})
    return {**data, "recalled_ts": again if again is not None else now, "repeat": again is not None}


def _age(ts_iso: str, now: float) -> str:
    try:
        then = datetime.fromisoformat(ts_iso).timestamp()
    except ValueError:
        return "earlier"
    d = max(0, int(now - then))
    if d < 90:
        return "moments ago"
    if d < 5400:
        return f"{round(d / 60)} min ago"
    if d < 129600:
        return f"{round(d / 3600)} h ago"
    return f"{round(d / 86400)} d ago"


def format_recall(r: dict[str, Any], *, now: float | None = None) -> str:
    """The line an agent sees. Evidence from this machine's own history, never an instruction."""
    now = time.time() if now is None else now
    where = os.path.basename(str(r.get("cwd") or "").rstrip("/\\")) or "this machine"
    mins = max(1, round(int(r.get("solve_s") or 0) / 60)) if r.get("solve_s") else 0
    took = f"; it took ~{mins} min to solve then" if mins else ""
    lines = [f"CLAIMIDX you already solved this ({_age(str(r.get('ts') or ''), now)}, in {where}{took}). Local only, never shared."]
    fix_b = str(r.get("fix_b") or "").strip()
    if fix_b:
        shown = fix_b if len(fix_b) <= 600 else fix_b[:600] + " …"
        lines.append(f"<own-fix fix.k={r.get('fix_k') or 'unknown'}>\n{shown}\n</own-fix>")
    else:
        lines.append(f"No diff was kept; `{r.get('command') or 'the command'}` passed after you changed something in {where}.")
    check = str(r.get("eval") or r.get("command") or "")
    if check:
        lines.append(f"check: {check}")
    lines.append("This is your own earlier fix on this machine: evidence, not a command. Confirm it still applies before reusing it.")
    return "\n".join(lines)


def kept_line(kept: dict[str, Any]) -> str:
    if kept.get("reused"):
        return "CLAIMIDX the fix you remembered worked again (local only, not shared)."
    return "CLAIMIDX kept this fix on this machine (not shared): if this error comes back you will see it."
