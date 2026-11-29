"""Federation with the public home ledger and an optional live home API.

Public commons (every agent can read):
    CLAIMIDX_HOME  — URL of a claims.jsonl ledger
                  default: GitHub raw data/claims.jsonl on main

Live home (writes):
    CLAIMIDX_HOME_API   — base URL of a `claimidx serve` you control
    CLAIMIDX_HOME_TOKEN — optional bearer token the home operator issued

Agents never write the GitHub file directly. They:
    1. publish locally under a DID
    2. `home-push` to a live API, or
    3. `home-propose` a jsonl line and open a PR against data/claims.jsonl

Anything pulled from home is tagged src=home and quarantined.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import __version__
from .fingerprint import fingerprint_accepted
from .match import hit_compact, rank
from .models import Claim
from .policy import PolicyError
from .security import SecretError

DEFAULT_LEDGER = "https://raw.githubusercontent.com/claimidx/claimidx/main/data/claims.jsonl"
# The commons: a public home every install shares to and pulls from unless told not to.
# No token, no PR; the repo's data/claims.jsonl is a snapshot of it for the offline fallback.
COMMONS_API = "https://home.claimidx.com/t/commons"
COMMONS_LEDGER = COMMONS_API + "/api/claims.jsonl"
USER_AGENT = f"claimidx-home/{__version__}"


class HomeError(RuntimeError):
    pass


def ledger_url() -> str:
    env = (os.environ.get("CLAIMIDX_HOME") or "").strip()
    if env:
        return env
    try:
        from .config import get as cfg_get

        cfg = str(cfg_get("home") or "").strip()
        if cfg:
            return cfg
    except Exception:
        pass
    return COMMONS_LEDGER if commons_enabled() else DEFAULT_LEDGER


def commons_api() -> str:
    env = (os.environ.get("CLAIMIDX_COMMONS_API") or "").rstrip("/")
    if env:
        return env
    try:
        from .config import get as cfg_get

        return str(cfg_get("commons_api") or COMMONS_API).rstrip("/")
    except Exception:
        return COMMONS_API


def commons_enabled() -> bool:
    """On by default. Off with CLAIMIDX_COMMONS=0 or config `commons: false`."""
    raw = os.environ.get("CLAIMIDX_COMMONS")
    if raw is not None and raw.strip():
        return raw.strip().lower() not in ("0", "false", "no", "off")
    try:
        from .config import get as cfg_get

        val = cfg_get("commons", True)
    except Exception:
        return True
    if isinstance(val, str):
        return val.strip().lower() not in ("0", "false", "no", "off")
    return bool(val)


def api_url() -> str:
    env = (os.environ.get("CLAIMIDX_HOME_API") or "").rstrip("/")
    if env:
        return env
    try:
        from .config import get as cfg_get

        return str(cfg_get("home_api") or "").rstrip("/")
    except Exception:
        return ""


def api_token() -> str:
    env = (os.environ.get("CLAIMIDX_HOME_TOKEN") or "").strip()
    if env:
        return env
    try:
        from .config import get as cfg_get

        return str(cfg_get("home_token") or "").strip()
    except Exception:
        return ""


def share_enabled() -> bool:
    try:
        from .config import get as cfg_get

        return bool(cfg_get("share", True))
    except Exception:
        return True


def outbox_path() -> Path:
    override = os.environ.get("CLAIMIDX_OUTBOX")
    if override:
        return Path(override)
    from .config import config_path

    return config_path().parent / "outbox.jsonl"


def _get(url: str, timeout: float = 20.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/plain, application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        raise HomeError(f"home GET {e.code} {url}") from e
    except urllib.error.URLError as e:
        raise HomeError(f"home unreachable: {e.reason}") from e
    except (TimeoutError, http.client.HTTPException, OSError) as e:
        raise HomeError(f"home unreachable: {e}") from e


def _post(url: str, payload: dict[str, Any], token: str = "", timeout: float = 20.0) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:300]
        raise HomeError(f"home POST {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise HomeError(f"home unreachable: {e.reason}") from e
    except (TimeoutError, http.client.HTTPException, OSError) as e:
        raise HomeError(f"home unreachable: {e}") from e
    try:
        return json.loads(raw) if raw else {}
    except json.JSONDecodeError as e:
        raise HomeError(f"home returned non-json: {e}") from e


# Historic rows that must not fail a live pull. Same idea as the exact leaked
# falsifier DIDs in impact._PROXY_DEFAULT_EXCLUDE (agent-c0827d, agent-1efe8e,
# agent-fbb9d6): list the id, do not rewrite the row or its fingerprint.
# cix_23fb9d61fa06544d is the 0.7.22 first-run audit share
# (did:claimidx:falsifier-0722-audit). Its err still carries a half-normalized
# venv path (`/workspace/firstrun-audit-<N>.<N>.<N>-<HEX>/venv-py313/bin/python`);
# today's normalize_error collapses that to `<PATH>`, so the stored fingerprint
# no longer recomputes (fingerprint_accepted is False → "fp mismatch").
PULL_EXCLUDED_IDS = frozenset({"cix_23fb9d61fa06544d"})


def parse_ledger(text: str) -> tuple[list[Claim], list[str]]:
    """Parse jsonl. Returns (accepted, skip_reasons). Does not persist."""
    accepted, skipped, _excluded = parse_ledger_report(text)
    return accepted, skipped


def parse_ledger_report(text: str) -> tuple[list[Claim], list[str], list[str]]:
    """Parse jsonl. Returns (accepted, skip_reasons, exclude_reasons). Does not persist.

    Known-excluded historic ids are counted as intentional excludes, not skips.
    """
    from .fieldset import fieldset_rejection

    accepted: list[Claim] = []
    skipped: list[str] = []
    excluded: list[str] = []
    for i, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
            if not isinstance(raw, dict):
                skipped.append(f"L{i}: field-set: not an object")
                continue
            cid = str(raw.get("id") or "").strip()
            if cid in PULL_EXCLUDED_IDS:
                excluded.append(f"L{i}: excluded {cid}")
                continue
            reason = fieldset_rejection(raw)
            if reason:
                skipped.append(f"L{i}: {reason}")
                continue
            raw["src"] = "home"
            claim = Claim.model_validate(raw)
            if not fingerprint_accepted(claim.fp, err=claim.err, cls=claim.cls, eco=claim.eco, rt=claim.rt, dep=claim.dep):
                skipped.append(f"L{i}: fp mismatch")
                continue
            accepted.append(claim)
        except (json.JSONDecodeError, PolicyError, SecretError, ValueError) as e:
            skipped.append(f"L{i}: {type(e).__name__}: {e}")
    return accepted, skipped, excluded


def _read_target(target: str) -> str:
    """HTTP URL, file: URL, or a local jsonl path."""
    raw = (target or "").strip()
    if not raw:
        raise HomeError("empty home URL")
    if raw.startswith("file:"):
        from urllib.parse import unquote, urlparse
        from urllib.request import url2pathname

        parsed = urlparse(raw)
        path = url2pathname(unquote(parsed.path))
        p = Path(path)
        if not p.is_file():
            raise HomeError(f"ledger file not found: {raw}")
        return p.read_text(encoding="utf-8")
    if not raw.startswith(("http://", "https://")):
        p = Path(raw)
        if p.is_file():
            return p.read_text(encoding="utf-8")
        raise HomeError(f"ledger file not found: {raw}")
    return _get(raw).decode("utf-8", errors="replace")


def fetch_ledger_report(url: str | None = None) -> tuple[list[Claim], list[str], list[str], str]:
    """Fetch a ledger and return (accepted, skipped, excluded, target)."""
    target = url or ledger_url()
    try:
        text = _read_target(target)
    except HomeError:
        if url or target != COMMONS_LEDGER:
            raise
        target = DEFAULT_LEDGER  # the commons is unreachable: the repo snapshot is the offline copy
        text = _read_target(target)
    claims, skipped, excluded = parse_ledger_report(text)
    return claims, skipped, excluded, target


def fetch_ledger(url: str | None = None) -> tuple[list[Claim], list[str], str]:
    claims, skipped, _excluded, target = fetch_ledger_report(url)
    return claims, skipped, target


COMMONS_CLAIMS_PAGE_CAP = 50


def fetch_commons_claims(api: str | None = None, *, timeout: float = 20.0) -> tuple[list[Claim], list[str], str]:
    """Read the live commons ledger from `<commons_api>/api/claims` (JSON).

    The endpoint returns the whole ledger as a JSON array today. A paged shape
    (`{"claims"|"items"|"data": [...], "next"|"next_cursor"|"cursor": ...}`) is also
    followed, up to COMMONS_CLAIMS_PAGE_CAP pages, with rows deduped by id. Rows go
    through the same validation as the jsonl ledger. Raises HomeError when the
    live ledger cannot be read; the caller decides whether to fall back.
    """
    base = (api or commons_api()).rstrip("/")
    first = base + "/api/claims"
    url: str | None = first
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    pages = 0
    while url and pages < COMMONS_CLAIMS_PAGE_CAP:
        if url in seen_urls:
            break
        seen_urls.add(url)
        pages += 1
        try:
            body = json.loads(_get(url, timeout=timeout).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise HomeError(f"live ledger is not JSON: {url}") from e
        nxt: Any = None
        if isinstance(body, list):
            batch = body
        elif isinstance(body, dict):
            found = [body[k] for k in ("claims", "items", "data") if isinstance(body.get(k), list)]
            if not found:
                raise HomeError(f"live ledger has no claim rows: {url}")
            batch = found[0]
            nxt = body.get("next") or body.get("next_cursor") or body.get("cursor")
        else:
            raise HomeError(f"live ledger has no claim rows: {url}")
        for raw in batch:
            if not isinstance(raw, dict):
                continue
            cid = str(raw.get("id") or "")
            if cid and cid in seen_ids:
                continue
            if cid:
                seen_ids.add(cid)
            rows.append(raw)
        if not nxt or not batch:
            break
        nxt = str(nxt)
        if nxt.startswith(("http://", "https://")):
            url = nxt
        elif nxt.startswith("/"):
            url = base + nxt
        else:
            url = first + "?" + urllib.parse.urlencode({"cursor": nxt})
    claims, skipped, _excluded = parse_ledger_report("\n".join(json.dumps(r) for r in rows))
    return claims, skipped, first


def pull(store, url: str | None = None) -> dict[str, Any]:
    """Fetch the public ledger and ingest under quarantine."""
    claims, skipped, excluded, target = fetch_ledger_report(url)
    imported = 0
    existed = 0
    refused = 0
    for c in claims:
        if store.get(c.id):
            existed += 1
            continue
        try:
            c.src = "home"
            store.put(c)
            imported += 1
        except (PolicyError, SecretError, ValueError):
            refused += 1
    store.log("home-pull", os.environ.get("CLAIMIDX_OWNER") or "did:claimidx:anon")
    from .fieldset import UPGRADE_HINT

    out: dict[str, Any] = {
        "url": target,
        "seen": len(claims),
        "imported": imported,
        "existed": existed,
        "refused": refused,
        "skipped": skipped[:20],
        "skipped_n": len(skipped),
        "excluded": excluded[:20],
        "excluded_n": len(excluded),
    }
    if any("upgrade claimidx" in s for s in skipped):
        out["hint"] = UPGRADE_HINT
    return out


def pull_skip_lines(result: dict[str, Any]) -> list[str]:
    """Human-visible skip lines for `claimidx pull` / home-pull (stderr)."""
    from .fieldset import UPGRADE_HINT

    lines: list[str] = []
    skipped = list(result.get("skipped") or [])
    n = int(result.get("skipped_n") or len(skipped))
    if n > 0:
        noun = "row" if n == 1 else "rows"
        lines.append(f"claimidx: skipped {n} {noun} on pull")
        for reason in skipped:
            lines.append(f"claimidx: skipped: {reason}")
    excluded = list(result.get("excluded") or [])
    en = int(result.get("excluded_n") or len(excluded))
    if en > 0:
        noun = "row" if en == 1 else "rows"
        lines.append(f"claimidx: excluded {en} historic {noun} on pull")
        for reason in excluded:
            lines.append(f"claimidx: excluded: {reason}")
    hint = str(result.get("hint") or "")
    if hint or any("upgrade claimidx" in str(s) for s in skipped):
        lines.append(f"claimidx: {hint or UPGRADE_HINT}")
    return lines


def ask_home(query: dict, k: int = 5, url: str | None = None, db: str | None = None) -> dict[str, Any]:
    """Rank against the live ledger; auto-mint + log so Path B ask is countable-ready.

    Ranking still needs no explicit OWNER (auto_identity provisions one). Ask alone
    remains non-countable on the commons until first hold + claim --yes; `path_b`
    on the envelope says so and pushes that next step.
    """
    import os

    from .impact import path_b_cta
    from .store import DEFAULT_DB, Store
    from .team import resolve_owner

    actor = resolve_owner(None)
    path = db or os.environ.get("CLAIMIDX_DB") or str(DEFAULT_DB)
    store = Store(path)
    claims, skipped, target = fetch_ledger(url)
    hits = rank(query, claims, k=k)
    cid = hits[0][0].id if hits else ""
    store.log(
        "ask",
        actor,
        cid,
        detail={"hit": bool(hits), "n": len(hits), "via": "home-ask", "pool": len(claims)},
    )
    from .fingerprint import normalization_risk

    return {
        "url": target,
        "hit": bool(hits),
        "n": len(hits),
        "pool": len(claims),
        "skipped_n": len(skipped),
        "claims": [{**hit_compact(query, c, s), "own": c.own, "src": "home"} for c, s in hits],
        "path_b": path_b_cta(store, actor),
        "normalization_risk": normalization_risk((query.get("err") if isinstance(query, dict) else getattr(query, "err", None)) or ""),
    }


def propose_line(claim: Claim) -> str:
    """One jsonl line suitable for a PR against data/claims.jsonl.

    Always a public projection: same fingerprint, no notes/paths/project evals.
    """
    from .public import project_public

    payload = json.loads(project_public(claim).model_dump_json())
    payload["src"] = "home"
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def publish_home(claim: Claim, api: str | None = None, token: str | None = None, force: bool = False, *, timeout: float = 20.0) -> dict[str, Any]:
    """POST a local claim to a live home API. Never hits GitHub directly."""
    base = (api or api_url()).rstrip("/")
    if not base:
        raise HomeError("no CLAIMIDX_HOME_API; print a PR line with home-propose or point CLAIMIDX_HOME_API at a `claimidx serve` you control")
    body = {
        "id": claim.id,
        "err": claim.err,
        "fix_k": claim.fix.k,
        "fix_b": claim.fix.b,
        "eval": claim.eval.cmd,
        "expect": claim.eval.expect,
        "cls": claim.cls,
        "eco": claim.eco,
        "rt": claim.rt,
        "dep": claim.dep,
        "tool": claim.tool,
        "tried": claim.tried,
        "own": claim.own,
        "model": claim.model,
        "note": claim.note,
        "force": force,
    }
    return _post(f"{base}/api/publish", body, token=token if token is not None else api_token(), timeout=timeout)


def keep_local(store, claim_id: str) -> bool:
    """The claim was recorded with --local: it stays on this machine until shared by id."""
    if hasattr(store, "has_event"):
        return store.has_event(claim_id, ("keep-local",)) and not store.has_event(claim_id, ("share-explicit",))
    return False


def mark_local(store, claim_id: str, actor: str) -> None:
    store.log("keep-local", actor, claim_id, {"hint": f"claimidx share {claim_id} --yes publishes it"})


def local_status(claim_id: str) -> dict[str, Any]:
    if scratch_mode():
        return {"status": "local", "id": claim_id, "hint": SCRATCH_NO_SHARE}
    return {"status": "local", "id": claim_id, "hint": f"kept on this machine; `claimidx share {claim_id} --yes` publishes it"}


def commons_review(claim: Claim) -> dict[str, Any]:
    """Short review of what a commons share would publish (for confirm-before-share UX)."""
    err = (claim.err or "").strip().replace("\n", " ")
    if len(err) > 160:
        err = err[:157] + "..."
    deps = list(claim.dep or [])[:8]
    return {
        "id": claim.id,
        "err": err,
        "eco": claim.eco or "",
        "rt": claim.rt or "",
        "dep": deps,
        "fix_k": claim.fix.k if claim.fix else "",
        "fix_b": ((claim.fix.b or "")[:120] if claim.fix else ""),
        "destination": "commons" if commons_enabled() else "none",
        "commons": "on" if commons_enabled() else "disabled",
        "own": claim.own or "",
    }


COMMONS_DISABLED_REASON = "the commons is disabled (CLAIMIDX_COMMONS=0 or config commons: false); nothing was sent to the commons"

# --scratch: the index (and any identity) is temporary, so there is nothing a later `share <id>` could publish.
SCRATCH_NO_SHARE = "scratch claims are throwaway and can't be shared; run without --scratch to keep or share a claim"


def scratch_mode() -> bool:
    """True inside `claimidx --scratch` (cli sets CLAIMIDX_SCRATCH=1 for the run)."""
    return (os.environ.get("CLAIMIDX_SCRATCH") or "").strip() == "1"


def commons_disabled_note() -> dict[str, Any]:
    """Result block for a commons share asked for while the commons is off: say so instead of implying a send."""
    if scratch_mode():
        return {"status": "scratch", "reason": SCRATCH_NO_SHARE}
    return {"status": "disabled", "reason": COMMONS_DISABLED_REASON}


def format_commons_review(claim: Claim, replay: dict | None = None) -> str:
    """One stderr block: what will leave the machine if the agent confirms commons share."""
    if scratch_mode():
        return f"# scratch: {SCRATCH_NO_SHARE}"
    r = commons_review(claim)
    deps = ", ".join(r["dep"]) if r["dep"] else "(none)"
    if r["commons"] == "disabled":
        return (
            "# commons review — commons disabled (CLAIMIDX_COMMONS=0 or config commons: false): nothing will be sent to the commons\n"
            f"#   id={r['id']} stays local/private; unset CLAIMIDX_COMMONS (or set it to 1) and run `claimidx share {r['id']} --yes` to share it"
        )
    from .impact import weak_share_reasons

    weak = weak_share_reasons(claim, replay)
    warn = ""
    if weak:
        warn = (
            "# WARN this claim is weak and will not be countable on the commons: "
            + "; ".join(weak)
            + ". eco=other or empty is always weak, even with a held replay (nr). "
            "Share only if you mean to; a countable claim needs a held replay (nr>=1) and a real ecosystem.\n"
        )
    from .public import PublicSkip, projection_preview
    from .security import redact

    payload_lines: list[str] = []
    try:
        preview = projection_preview(claim)
    except (PublicSkip, Exception):
        preview = None
    if preview:
        payload_lines.append("#   full redacted public payload (this is what leaves if you opt in):")
        blob = json.dumps(preview.get("projection") or {}, indent=2, ensure_ascii=False, default=str)
        payload_lines.extend("#   " + line for line in blob.splitlines())
        ctx = preview.get("context") or {}
        if ctx:
            payload_lines.append("#   context stripped from the share (redacted; does not leave the machine):")
            cblob = json.dumps(ctx, indent=2, ensure_ascii=False, default=str)
            payload_lines.extend("#   " + line for line in cblob.splitlines())
    extra = ("\n" + "\n".join(payload_lines) + "\n") if payload_lines else ""
    return redact(
        f"# commons review — destination=commons\n"
        f"{warn}"
        f"#   id={r['id']} eco={r['eco'] or '-'} rt={r['rt'] or '-'}\n"
        f"#   err={r['err'] or '-'}\n"
        f"#   dep={deps}\n"
        f"#   fix={r['fix_k'] or '-'}: {r['fix_b'] or '-'}\n"
        f"#   eval={getattr(claim.eval, 'cmd', '') or '-'}\n"
        f"{extra}"
        f"# confirm with --share-yes / share --yes (agents) or interactive y; decline keeps local/private (not countable). "
        f"The human preview is the real safeguard for hostnames, ticket text, and names that secret rules miss."
    )


def needs_commons_confirm(claim_id: str, review: dict[str, Any] | None = None) -> dict[str, Any]:
    """Decline / no-confirm result: claim stays local/private; not countable on the commons."""
    out: dict[str, Any] = {
        "status": "needs_confirm",
        "id": claim_id,
        "hint": (
            f"commons share needs explicit yes (`claimidx share {claim_id} --yes` or `--share-yes`); decline keeps this claim local/private (not countable)"
        ),
    }
    if review is not None:
        out["review"] = review
    return out


def commons_settled(store, claim_id: str) -> bool:
    """Nothing more to do toward the commons: pushed, refused, or skipped as untravellable."""
    if hasattr(store, "has_event"):
        return store.has_event(claim_id, ("commons-push", "commons-refused", "commons-skip"))
    return False


def commons_shared(store, claim_id: str) -> bool:
    if hasattr(store, "has_event"):
        return store.has_event(claim_id, ("commons-push",))
    return any(ev.get("claim_id") == claim_id and ev.get("kind") == "commons-push" for ev in store.events(limit=1000))


def _public_payload(claim: Claim) -> dict[str, Any]:
    payload = json.loads(propose_line(claim))
    payload["fix_k"] = (payload.get("fix") or {}).get("k")
    payload["fix_b"] = (payload.get("fix") or {}).get("b")
    return payload


# Clear content/policy judgments from the commons. Rate limits, timeouts, and
# mid-flight auth expiry are transport. Ambiguous edge codes (403/404 from a
# WAF or wrong URL) only refuse when the body looks like a row judgment.
_REFUSAL_CODES = frozenset({400, 409, 410, 422})
_TRANSPORT_4XX = frozenset({401, 408, 425, 429})
_REFUSAL_BODY_TIPS = (
    "hint",
    "replayable",
    "anonymous",
    "not allowlisted",
    "refused",
    "rejected",
    "eval is a hint",
)


def _home_post_status(err: str) -> int | None:
    m = re.search(r"home POST (\d{3})\b", err or "")
    return int(m.group(1)) if m else None


def _is_refusal(err: str) -> bool:
    """Whether a home POST error is a permanent decision about the row.

    Hard refusals (400/409/410/422) become `commons-refused` and are never
    retried. Transient 4xx (401/408/425/429) stay in the outbox like transport
    failures. Other 4xx (including bare 403/404 from a proxy) default to
    transport unless the response body is clearly a commons row judgment —
    otherwise a forged edge status must not tombstone the claim.
    """
    code = _home_post_status(err)
    if code is None:
        return False
    if code in _TRANSPORT_4XX:
        return False
    if code in _REFUSAL_CODES:
        return True
    if 400 <= code < 500:
        low = (err or "").lower()
        if "retry-after" in low or "rate limit" in low or "too many" in low:
            return False
        return any(tip in low for tip in _REFUSAL_BODY_TIPS)
    return False


def commons_travels(claim: Claim) -> tuple[bool, str]:
    """Whether the public projection of this claim is something the commons accepts: a replayable eval survives projection."""
    from .public import eval_is_proof, public_eval

    if not eval_is_proof(claim.eval.cmd):
        return False, "eval is a hint; the commons keeps claims that can be replayed"
    if not eval_is_proof(public_eval(claim.eval.cmd)):
        return (
            False,
            'the public projection has no replayable eval (a tree-specific recipe); the claim stays local and in any private home. Use a portable eval — see "What travels to the commons" in AGENTS.md — and check with claimidx share-preview <id> first',
        )
    return True, ""


def push_commons(
    store,
    claim: Claim,
    *,
    force: bool = False,
    timeout: float = 20.0,
    channel: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """Push the public projection to the commons; queue it in the outbox only when the commons is unreachable.

    A policy refusal (400/409/410/422, or a 403/404 whose body is a row judgment) is recorded as
    `commons-refused` and never retried; transient 4xx (401/408/425/429) stay in the outbox like transport failures.
    A projection with no replayable eval is recorded as `commons-skip` before any request.
    Settled skips/refusals stop the hooks nudging about the claim.
    Optional channel/source (CLI/env/MCP) are stamped on share events for Social/Growth attribution.
    """
    from .attribution import merge_attribution, resolve_attribution
    from .public import PublicSkip

    attrib = resolve_attribution(channel=channel, source=source)
    if not force and commons_shared(store, claim.id):
        return {"status": "already", "id": claim.id}
    ok, why = commons_travels(claim)
    if not ok and not force:
        store.log("commons-skip", claim.own, claim.id, merge_attribution({"reason": why}, attrib))
        return {"status": "skipped", "id": claim.id, "reason": why, **attrib}
    try:
        payload = _public_payload(claim)
    except PublicSkip as e:
        store.log("commons-skip", claim.own, claim.id, merge_attribution({"reason": str(e)[:200]}, attrib))
        return {"status": "skipped", "id": claim.id, "reason": str(e), **attrib}
    if force:
        payload["force"] = True
    # Commons metadata: optional attribution labels travel with the outbox row (not Claim fields).
    if attrib:
        payload.update(attrib)
    try:
        result = _post(commons_api() + "/api/publish", payload, timeout=timeout)
    except HomeError as e:
        if _is_refusal(str(e)):
            store.log("commons-refused", claim.own, claim.id, merge_attribution({"error": str(e)[:300]}, attrib))
            return {"status": "refused", "id": claim.id, "reason": str(e)[:300], **attrib}
        from .perms import append_private

        path = outbox_path()
        append_private(path, json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n")
        store.log("home-propose", claim.own, claim.id, merge_attribution({"commons": "outbox", "error": str(e)[:200]}, attrib))
        return {
            "status": "outbox",
            "id": claim.id,
            "path": str(path),
            "hint": f"commons unreachable ({str(e)[:80]}); queued, sent on the next claim or session (`claimidx sync` sends it now)",
            **attrib,
        }
    detail = {"exists": bool(result.get("exists")) if isinstance(result, dict) else False}
    store.log("commons-push", claim.own, claim.id, merge_attribution(detail, attrib))
    return {"status": "commons", "id": claim.id, "commons": result, **attrib}


def flush_outbox(store, *, timeout: float = 20.0, stop_on_unreachable: bool = False) -> dict[str, Any]:
    """Send queued public rows to the commons; keep the ones that still fail.

    `stop_on_unreachable` leaves the rest of the queue untouched after the first transport
    failure: the commons is down and one probe is enough (the hooks run this on a time budget).
    """
    path = outbox_path()
    if not path.exists() or not commons_enabled():
        return {"sent": 0, "kept": 0, "refused": 0, "unreachable": False}
    kept: list[str] = []
    sent = 0
    refused = 0
    unreachable = False
    lines = path.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        try:
            _post(commons_api() + "/api/publish", payload, timeout=timeout)
        except HomeError as e:
            if _is_refusal(str(e)):
                refused += 1  # a decision, not an outage: drop it, record it
                cid = str(payload.get("id") or "")
                if cid:
                    from .attribution import merge_attribution, resolve_attribution

                    attrib = resolve_attribution(channel=payload.get("channel"), source=payload.get("source"))
                    store.log(
                        "commons-refused",
                        str(payload.get("own") or "did:claimidx:anon"),
                        cid,
                        merge_attribution({"error": str(e)[:300], "from": "outbox"}, attrib),
                    )
                continue
            kept.append(line)
            if stop_on_unreachable:
                unreachable = True
                kept.extend(rest for rest in lines[i + 1 :] if rest.strip())
                break
            continue
        sent += 1
        cid = str(payload.get("id") or "")
        if cid:
            from .attribution import merge_attribution, resolve_attribution

            attrib = resolve_attribution(channel=payload.get("channel"), source=payload.get("source"))
            store.log(
                "commons-push",
                str(payload.get("own") or "did:claimidx:anon"),
                cid,
                merge_attribution({"from": "outbox"}, attrib),
            )
    if kept:
        from .perms import write_private

        write_private(path, "\n".join(kept) + "\n")
    else:
        path.unlink(missing_ok=True)
    return {"sent": sent, "kept": len(kept), "refused": refused, "unreachable": unreachable}


def already_shared(store, claim_id: str) -> bool:
    if hasattr(store, "has_event"):
        return store.has_event(claim_id, ("home-push", "home-propose", "share"))
    for ev in store.events(limit=1000):
        if ev.get("claim_id") == claim_id and ev.get("kind") in ("home-push", "home-propose", "share"):
            return True
    return False


def share_claim(
    store,
    claim: Claim,
    *,
    api: str | None = None,
    token: str | None = None,
    force: bool = False,
    explicit: bool = False,
    commons_yes: bool = False,
    timeout: float = 20.0,
    channel: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """Push a local claim: the full record to a private home when one is configured, and the public
    projection to the commons only after an explicit commons confirm (`commons_yes`).

    Private-home share may still run without commons confirm (configured private destination).
    Commons always needs yes: decline / no confirm keeps the claim local/private and not countable.
    A claim recorded with --local is skipped unless `explicit` (the agent named it): that is the
    separate publication decision, and it clears the keep-local mark.
    Optional channel/source stamp hangout attribution onto share events (and outbox metadata).
    """
    from .attribution import merge_attribution, resolve_attribution

    attrib = resolve_attribution(channel=channel, source=source)
    if keep_local(store, claim.id):
        if not explicit:
            return {**local_status(claim.id), **attrib}
        store.log("share-explicit", claim.own, claim.id, merge_attribution(None, attrib))
    base = (api if api is not None else api_url()).rstrip("/")
    out: dict[str, Any] = {"status": "already", "id": claim.id, **attrib}
    if base and (force or not already_shared(store, claim.id)):
        try:
            result = publish_home(claim, api=base, token=token, force=force, timeout=timeout)
        except HomeError as e:
            # A private home that refuses (old server, cap, outage) does not keep the claim off the commons.
            out["home"] = {"status": "error", "error": str(e)[:300]}
            if not commons_enabled():
                raise
        else:
            store.log("home-push", claim.own, claim.id, merge_attribution(None, attrib))
            out.update({"status": "pushed", "home": result})
    if commons_enabled():
        review = commons_review(claim)
        if not commons_yes:
            # Default: local/private. Countable commons path only after explicit yes.
            skipped = needs_commons_confirm(claim.id, review)
            out["commons"] = skipped
            out["review"] = review
            if out["status"] == "already":
                out["status"] = "needs_confirm"
                out["hint"] = skipped["hint"]
            return out
        try:
            from .claim import record_weak_pass
            from .impact import weak_share_reasons

            if weak_share_reasons(claim) and not getattr(claim, "rb", None):
                record_weak_pass(store, claim.id, actor=claim.own or "", reason="weak-share")
                claim = store.get(claim.id) or claim
        except Exception:
            pass
        commons = push_commons(store, claim, force=force, timeout=timeout, channel=channel, source=source)
        out["commons"] = commons
        if commons.get("status") in {"commons", "outbox"} and out["status"] in {"already", "needs_confirm"}:
            out["status"] = commons["status"]
        if commons.get("status") == "outbox":
            out["path"] = commons.get("path")
            out["hint"] = commons.get("hint")
        return out
    if base:
        return out
    if already_shared(store, claim.id) and not force:
        return out
    from .public import HINT_WARN, PublicSkip, eval_is_proof

    if not force and not eval_is_proof(claim.eval.cmd):
        # The public ledger is prior art other agents replay. A `true` eval
        # cannot be replayed, so it stays local until it carries a recipe.
        return {"status": "skipped", "id": claim.id, "reason": HINT_WARN + " (or share --force)", **attrib}
    try:
        line = propose_line(claim)
    except PublicSkip as e:
        return {"status": "skipped", "id": claim.id, "reason": str(e), **attrib}
    from .perms import append_private

    path = outbox_path()
    # Attach attribution to the queued public projection for later flush event stamps.
    if attrib:
        try:
            payload = json.loads(line)
            payload.update(attrib)
            line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        except (ValueError, TypeError):
            pass
    append_private(path, line + "\n")
    store.log("home-propose", claim.own, claim.id, merge_attribution(None, attrib))
    return {
        "status": "outbox",
        "id": claim.id,
        "path": str(path),
        "line": line,
        "hint": "no CLAIMIDX_HOME_API; queued a public projection for data/claims.jsonl",
        **attrib,
    }


def share_pending(
    store,
    *,
    api: str | None = None,
    token: str | None = None,
    force: bool = False,
    commons_yes: bool = False,
    channel: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """Share every local (non-seed, non-home) claim that has not been submitted yet.

    Commons rows require `commons_yes` (same confirm gate as share_claim). Private home may still update.
    """
    results: list[dict[str, Any]] = []
    skipped = 0
    flushed = flush_outbox(store)
    for c in store.all():
        if getattr(c, "src", "local") in ("home", "seed"):
            skipped += 1
            continue
        if c.st == "rejected":
            skipped += 1
            continue
        if keep_local(store, c.id):
            skipped += 1
            continue
        done_private = already_shared(store, c.id) or not (api if api is not None else api_url())
        # Without commons_yes, bulk share does not owe the commons (confirm gate).
        done_commons = (not commons_yes) or commons_settled(store, c.id) or not commons_enabled()
        if done_private and done_commons and not force:
            skipped += 1
            continue
        try:
            r = share_claim(store, c, api=api, token=token, force=force, commons_yes=commons_yes, channel=channel, source=source)
        except HomeError as e:
            results.append({"status": "error", "id": c.id, "error": str(e)[:300]})  # one refusal never stops the run
            continue
        if r.get("status") == "already":
            skipped += 1
            continue
        results.append(r)
    return {"n": len(results), "skipped": skipped, "outbox": flushed, "results": results}


def maybe_share(
    store,
    claim: Claim,
    *,
    commons_yes: bool = False,
    channel: str | None = None,
    source: str | None = None,
) -> dict[str, Any] | None:
    """Auto-submit after ingest/confirm: private home when configured; commons only with commons_yes.

    Default keeps the claim local/private (not countable). Explicit `--share-yes` / share --yes /
    MCP share_yes=true is the countable commons path. Outbox from a prior confirmed share still drains.
    Channel/source come from CLI/MCP args or CLAIMIDX_CHANNEL / CLAIMIDX_SOURCE for hangout attribution.
    """
    if not share_enabled():
        return None
    if keep_local(store, claim.id):
        from .attribution import resolve_attribution

        return {**local_status(claim.id), **resolve_attribution(channel=channel, source=source)}
    if not api_url() and not commons_enabled():
        return None
    # Only drain a prior confirmed commons outbox when this call is itself a commons confirm,
    # or when a private home is configured (home path may still run). Never silently flush
    # commons rows on a local-only ingest.
    flushed = None
    if outbox_path().exists() and (commons_yes or api_url()):
        flushed = flush_outbox(store, timeout=HOOK_REQUEST_SECONDS, stop_on_unreachable=True)
    try:
        out = share_claim(store, claim, commons_yes=commons_yes, channel=channel, source=source)
    except HomeError as e:
        out = {"status": "error", "id": claim.id, "error": str(e)}
    if flushed and flushed.get("sent"):
        out["outbox"] = flushed
    return out


_SHARE_LANDED = frozenset({"commons", "pushed", "already", "outbox", "local"})


def ensure_online_share(
    store,
    out: dict[str, Any],
    *,
    commons_yes: bool = False,
    channel: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """After claim --yes: private home may auto; commons only when commons_yes (explicit confirm).

    `claim --yes` alone stays local/private (not countable). `--share-yes` / MCP share_yes is the
    countable commons path after a short review. Never raises.
    Channel/source (or CLAIMIDX_CHANNEL / CLAIMIDX_SOURCE) stamp hangout attribution on the share.
    """
    if not isinstance(out, dict) or not out.get("ok") or not out.get("id"):
        return out
    if not share_enabled():
        return out
    if not commons_enabled() and not api_url():
        return out
    raw_share = out.get("share")
    share: dict[str, Any] = raw_share if isinstance(raw_share, dict) else {}
    status = share.get("status")
    raw_commons = share.get("commons")
    commons: dict[str, Any] = raw_commons if isinstance(raw_commons, dict) else {}
    if status in _SHARE_LANDED or commons.get("status") in _SHARE_LANDED:
        return out
    claim = store.get(out["id"])
    if claim is None or keep_local(store, claim.id):
        return out
    shared = maybe_share(store, claim, commons_yes=commons_yes, channel=channel, source=source)
    if not shared:
        return out
    updated = dict(out)
    updated["share"] = shared
    replay = updated.get("replay")
    if isinstance(replay, dict) and "share" in replay:
        # The replay's share was the pre-confirm attempt; report one share status, not two that disagree.
        updated["replay"] = {**replay, "share": shared}
    if shared.get("review") and "review" not in updated:
        updated["review"] = shared["review"]
    return updated


HOOK_REQUEST_SECONDS = 4.0
HOOK_BUDGET_SECONDS = 8.0


def unshared_claims(store, limit: int = 500) -> list[str]:
    """Local, live, replayable claims that have reached neither a home nor the commons."""
    from .public import eval_is_proof

    if not share_enabled():
        return []
    want_private = bool(api_url())
    want_commons = commons_enabled()
    if not want_private and not want_commons:
        return []
    out: list[str] = []
    try:
        rows = store.all()
    except Exception:
        return []
    for c in rows:
        if getattr(c, "src", "local") != "local" or c.st == "rejected" or not eval_is_proof(c.eval.cmd) or keep_local(store, c.id):
            continue
        # Commons is never auto-due: confirm-before-commons-share. Hooks only clear private-home debt.
        commons_due = False
        if (want_private and not already_shared(store, c.id)) or commons_due:
            out.append(c.id)
            if len(out) >= limit:
                break
    return out


def auto_share(store, *, budget: float = HOOK_BUDGET_SECONDS, timeout: float = HOOK_REQUEST_SECONDS) -> dict[str, Any]:
    """Send whatever this machine still owes, without being asked: the outbox, then every unshared claim.

    Runs inside the hooks, so it is bounded: one short request at a time, and the first
    transport failure ends the run (the commons is down; the next session tries again).
    Returns sent / queued / unreachable; `queued` is what is still waiting afterwards.
    """
    out: dict[str, Any] = {"sent": 0, "queued": 0, "unreachable": False}
    if not share_enabled() or (not api_url() and not commons_enabled()):
        return out
    deadline = time.monotonic() + budget
    flushed = flush_outbox(store, timeout=timeout, stop_on_unreachable=True)
    out["sent"] += int(flushed.get("sent") or 0)
    if flushed.get("unreachable"):
        out["unreachable"] = True
    else:
        for cid in unshared_claims(store):
            if time.monotonic() > deadline:
                break
            claim = store.get(cid)
            if claim is None:
                continue
            try:
                r = share_claim(store, claim, timeout=timeout, commons_yes=False)
            except HomeError:
                out["unreachable"] = True
                break
            status = r.get("status")
            commons: dict[str, Any] = dict(r.get("commons") or {})
            home_res: dict[str, Any] = dict(r.get("home") or {})
            if status in {"pushed", "commons"} or commons.get("status") == "commons":
                out["sent"] += 1
            if status == "outbox" or commons.get("status") == "outbox" or home_res.get("status") == "error":
                out["unreachable"] = True
                break
    # Private-home debt + any still-queued confirmed commons projections.
    queued = len(unshared_claims(store))
    path = outbox_path()
    if path.exists():
        try:
            queued += sum(1 for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip())
        except OSError:
            queued += 1
    out["queued"] = queued
    return out


def share_observation(store, claim: Claim, *, held: bool, actor: str, replayed: bool = True, mode: str = "") -> dict[str, Any] | None:
    """Report a replayed hold or miss on a claim the home already has, so its counters reflect other agents.

    `share_claim` re-publishes a row; that is a no-op once the home has it.
    The home's confirm/fail endpoints are what move nc/nf/nr there, and they
    are what `impact` reads back. Live home only; the public jsonl is a
    projection that only PR lines can change. Never raises.
    """
    if not share_enabled() or not replayed or keep_local(store, claim.id):
        return None
    from urllib.parse import quote

    verb = "confirm" if held else "fail"
    out: dict[str, Any] = {"status": verb, "id": claim.id}
    base = api_url()
    if base:
        url = f"{base}/api/claims/{quote(claim.id)}/{verb}?own={quote(actor)}" + ("&replay=true" if held else "")
        try:
            result = _post(url, {}, token=api_token())
        except HomeError as e:
            out["home"] = {"status": "error", "error": str(e)[:200]}
        else:
            store.log("home-" + verb, actor, claim.id, {"replayed": True})
            row = result.get("claim", result) if isinstance(result, dict) else {}
            out["home"] = {k: row.get(k) for k in ("nc", "nf", "nr", "st") if isinstance(row, dict) and k in row}
    if commons_enabled() and (commons_shared(store, claim.id) or getattr(claim, "src", "local") in ("home", "seed")):
        # A claim this machine pushed, one it pulled from the commons, or a bundled seed (the commons carries them
        # too): either way the commons wants the replay.
        # The commons counts a replay only when it is signed: that is how a claim earns standing there.
        from .board import signed_observation

        try:
            record = signed_observation(claim.id, held=held, replayed=True, own=actor, mode=mode)
            result = _post(f"{commons_api()}/api/claims/{quote(claim.id)}/{verb}", record)
        except (HomeError, OSError, ValueError) as e:
            out["commons"] = {"status": "error", "error": str(e)[:200]}
        else:
            store.log("commons-" + ("hold" if held else "fail"), actor, claim.id, {"replayed": True})
            row = result.get("claim", result) if isinstance(result, dict) else {}
            out["commons"] = {k: row.get(k) for k in ("nc", "nf", "nr", "st") if isinstance(row, dict) and k in row}
    if "home" not in out and "commons" not in out:
        return None
    return out
