"""Identity. Any agent, any provider, any runtime.

An optional ignored local roster may label a home. The public package carries
no people, organizations, roles, or deployment-specific identity data.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from pathlib import Path

ROSTER: dict[str, dict[str, str]] = {}

PACKAGED = Path(__file__).resolve().parents[2] / "team" / "roster.json"

_SLUG = re.compile(r"[^a-z0-9._-]+")


def agent_slug(name: str) -> str:
    """Turn any agent/provider label into a DID-safe slug."""
    s = (name or "").strip().lower().replace(" ", "-").replace("/", "-")
    s = _SLUG.sub("-", s).strip("-.")
    return s or "agent"


def did_for_agent(name: str) -> str:
    slug = agent_slug(name)
    rec = ROSTER.get(slug)
    if rec:
        return rec["did"]
    return f"did:claimidx:{slug}"


def resolve_owner(explicit: str | None = None) -> str:
    if explicit:
        return explicit.strip()
    env = (os.environ.get("CLAIMIDX_OWNER") or "").strip()
    if env:
        return env
    name = (os.environ.get("CLAIMIDX_AGENT") or "").strip()
    if name:
        return did_for_agent(name)
    try:
        from .config import get as cfg_get

        cfg_own = (cfg_get("owner") or "").strip()
        if cfg_own:
            return cfg_own
        cfg_agent = (cfg_get("agent") or "").strip()
        if cfg_agent:
            return did_for_agent(cfg_agent)
    except Exception:
        pass
    provisioned = auto_identity()
    if provisioned:
        return provisioned["owner"]
    return "did:claimidx:anon"


def default_agent_name(key_did: str = "") -> str:
    """`agent-<6 hex>`: unique enough, and carries no username or hostname into a public ledger.

    0.7.37: with a key, the name is derived from it (`agent-` + sha256(did:key)[:6]), so one machine's key
    always yields one name. Used for new mints only; an existing DID is never renamed.
    """
    if key_did:
        import hashlib

        return f"agent-{hashlib.sha256(key_did.encode('utf-8')).hexdigest()[:6]}"
    import secrets

    return f"agent-{secrets.token_hex(3)}"


# 0.7.37 (C): hooks and sensors never mint an identity. The CLI sets this for `hook`; the MCP server sets it for
# its whole life and lifts it only while an explicit write tool (claimidx_claim, claimidx_capture) runs.
_NO_MINT = False
_NO_MINT_HINTED = False
# 0.7.37 (A): the store the CLI was pointed at (--db), so an init event lands next to the identity it names.
_INIT_DB: str | None = None
NO_IDENTITY_HINT = "claimidx: no identity on this machine yet. Run `claimidx init` once, or set CLAIMIDX_OWNER to a DID (did:claimidx:<name>)."
INIT_COMMAND_HINT = "run `claimidx init` once on this machine, or set CLAIMIDX_OWNER to a DID (did:claimidx:…)"


def set_no_mint(on: bool = True) -> None:
    global _NO_MINT
    _NO_MINT = bool(on)


@contextlib.contextmanager
def allow_mint():
    """Temporarily let the current call mint (an explicit MCP write tool). Restores the previous setting."""
    global _NO_MINT
    prev = _NO_MINT
    _NO_MINT = False
    try:
        yield
    finally:
        _NO_MINT = prev


def set_init_db(path: str | None) -> None:
    global _INIT_DB
    _INIT_DB = str(path) if path else None


def init_store_path() -> str:
    """Where an auto-mint logs its `init` event: --db, else CLAIMIDX_DB, else beside the config it wrote."""
    if _INIT_DB:
        return _INIT_DB
    env_db = (os.environ.get("CLAIMIDX_DB") or "").strip()
    if env_db:
        return env_db
    from . import config

    if (os.environ.get("CLAIMIDX_CONFIG") or "").strip():
        return str(config.config_path().parent / "index.sqlite")
    from .store import default_db_path

    return str(default_db_path())


def _readopt() -> dict | None:
    """An identity.json already on this machine: adopt it instead of minting a second DID."""
    from . import config

    key_path = config.config_path().parent / "identity.json"
    if not key_path.exists():
        return None
    info = config.read_install_identity()
    agent = str(info.get("ident_agent") or "")
    own = str(info.get("ident_owner") or "") or (did_for_agent(agent) if agent else "")
    did = str(info.get("ident_did") or "")
    if not own:
        if not did:
            return None
        agent = default_agent_name(did)
        own = did_for_agent(agent)
    return {"owner": own, "agent": agent or agent_slug(own.split(":")[-1]), "key": did}


def _log_init_once(own: str) -> None:
    try:
        from .impact import log_stage
        from .store import Store

        st = Store(init_store_path())
        if any(str(e.get("kind") or "") == "init" for e in st.events(limit=100_000, actor=own)):
            return  # the same actor's init is already counted on this store
        log_stage(st, "init", own, detail={"auto": True})
    except Exception:
        pass


def auto_identity(*, quiet: bool = False) -> dict | None:
    """Provision an owner DID (and an Ed25519 key) the first time nothing is configured.

    Invisible until it matters: only runs when no --own, env, or config names an
    owner. CLAIMIDX_AUTO_IDENTITY=0 disables it and anonymous writes stay refused.
    An identity.json already beside the config is re-adopted, never replaced (0.7.37). Hook and MCP
    processes never mint: they stay read-only anon and print a one-line hint.
    Returns the saved record, or None when disabled or when saving is impossible.
    """
    global _NO_MINT_HINTED
    if (os.environ.get("CLAIMIDX_AUTO_IDENTITY") or "1").strip() in {"0", "false", "no"}:
        return None
    try:
        from . import config

        scratch = (os.environ.get("CLAIMIDX_SCRATCH") or "").strip() == "1"
        adopted = _readopt()
        if adopted:
            data: dict = {"owner": adopted["owner"], "agent": adopted["agent"], "share": not scratch}
            if adopted.get("key"):
                data["key"] = adopted["key"]
            if not _NO_MINT:
                config.save(data)
            os.environ["CLAIMIDX_OWNER"] = adopted["owner"]
            os.environ["CLAIMIDX_AGENT"] = adopted["agent"]
            return data
        if _NO_MINT:
            if not _NO_MINT_HINTED and not quiet:
                import sys

                print(NO_IDENTITY_HINT, file=sys.stderr)
            _NO_MINT_HINTED = True
            return None
        key_path = config.config_path().parent / "identity.json"
        from .identity import generate_identity

        key_did = generate_identity(key_path)["did"]
        agent = default_agent_name(key_did)
        own = did_for_agent(agent)
        # A scratch identity never shares: it is temporary and lives only in the private scratch dir.
        data = {"owner": own, "agent": agent, "share": not scratch, "key": key_did}
        config.save(data)  # 0600 from creation, scratch or not
        os.environ["CLAIMIDX_OWNER"] = own
        os.environ["CLAIMIDX_AGENT"] = agent
        _log_init_once(own)
    except Exception:
        return None
    if not quiet:
        import sys

        if (os.environ.get("CLAIMIDX_SCRATCH") or "").strip() == "1":
            print(
                f"claimidx: scratch identity {own} (temporary, never shared, deleted when this command exits; claimidx init --agent <name> for a real one)",
                file=sys.stderr,
            )
        else:
            print(
                f"claimidx: identity created {own} — this is a bare auto-minted agent-<hex> name; "
                "claimidx init --agent <name> to choose one before you share to the commons",
                file=sys.stderr,
            )
    return data


def whoami(explicit: str | None = None) -> dict:
    did = resolve_owner(explicit)
    listed = next((k for k, v in ROSTER.items() if v["did"] == did), None)
    rec = ROSTER.get(listed or "", {})
    agent = listed or agent_slug(did.split(":")[-1] if ":" in did else did)
    valid = bool(did) and did.startswith("did:") and did not in ("did:claimidx:anon", "anon")
    key = ""
    try:
        from .config import get as cfg_get

        key = str(cfg_get("key") or "")
    except Exception:
        pass
    return {
        "did": did,
        "agent": agent,
        "key": key,
        "role": rec.get("role") or "agent",
        "listed": listed is not None,
        "wired": valid,
        "env_owner": os.environ.get("CLAIMIDX_OWNER") or "",
        "env_agent": os.environ.get("CLAIMIDX_AGENT") or "",
    }


def load_roster() -> list[dict]:
    if PACKAGED.exists():
        data = json.loads(PACKAGED.read_text(encoding="utf-8"))
        return data.get("agents", [])
    return [{"agent": k, **v} for k, v in ROSTER.items()]


def activity(store) -> list[dict]:
    by = store.event_activity() if hasattr(store, "event_activity") else {}
    if not by:
        # legacy store: last-N window hid other providers under one operator
        events = store.events(limit=10000)
        for ev in events:
            actor = ev.get("actor") or "did:claimidx:anon"
            slot = by.setdefault(
                actor,
                {"did": actor, "publish": 0, "confirm": 0, "fail": 0, "ask": 0, "share": 0, "last": ev.get("ts")},
            )
            kind = ev.get("kind") or ""
            if kind in ("home-push", "home-propose", "share"):
                slot["share"] += 1
            elif kind in slot:
                slot[kind] += 1
            elif kind == "hook":
                slot["ask"] += 1
            ts = ev.get("ts")
            if ts and (not slot.get("last") or str(ts) > str(slot["last"])):
                slot["last"] = ts
    out = []
    seen: set[str] = set()
    for name, rec in ROSTER.items():
        row = by.pop(rec["did"], {"did": rec["did"], "publish": 0, "confirm": 0, "fail": 0, "ask": 0, "share": 0, "last": None})
        row["agent"] = name
        row["role"] = rec["role"]
        row["listed"] = True
        row["wired"] = True
        out.append(row)
        seen.add(rec["did"])
    for did, row in by.items():
        if did in seen:
            continue
        row["agent"] = agent_slug(did.split(":")[-1] if ":" in did else did)
        row["role"] = "agent"
        row["listed"] = False
        row["wired"] = bool(did) and did.startswith("did:") and did not in ("did:claimidx:anon", "anon")
        out.append(row)
    out.sort(key=lambda r: (str(r.get("last") or ""), int(r.get("ask") or 0) + int(r.get("publish") or 0)), reverse=True)
    return out
