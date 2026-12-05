"""Private sync of local fix memory between one person's own machines. Off by default.

This copies the same ``local_fix`` records that local fix memory keeps (see :mod:`claimidx.localfix`)
between machines that one person owns, through a folder they already sync (Syncthing, a cloud drive,
an SMB share). It is opt-in per machine: nothing happens until ``claimidx sync-private init`` (first
machine) or ``claimidx sync-private join <code>`` (each other machine) has run on that machine, and no
environment variable, ``init`` or plugin install turns it on.

It is completely separate from the public commons: different command, config file, transport and code
path from ``share`` / ``home-push`` / the outbox. Records stay ``kind=local_fix`` drafts, never become
claims, and never touch the public index or the network. This module must not import the share,
home or public modules (a test checks).

Every record is sealed end to end with AES-256-GCM under a group key that only the joined machines
hold (it travels inside the join code). The shared folder only ever sees ciphertext under an opaque
record id. A file that fails to decrypt or authenticate is ignored, never imported.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

PREFIX = "CLAIMIDX private-sync"
CODE_PREFIX = "cixps1-"
_MAGIC = b"CIXPS1"
_AAD = b"claimidx-private-sync-v1"
_SUBDIR = "claimidx-private-sync"
_NOSYNC = ".claimidx-nosync"
_FIELDS = ("fp", "err", "command", "fix_k", "fix_b", "eval", "solve_s", "ts", "fix_withheld")
_MAX_FILE = 64 * 1024


class SyncError(ValueError):
    """Bad join code, bad folder, or private sync not set up."""


# --------------------------------------------------------------------------------------------- config


def config_file() -> Path:
    """``private-sync.json``, a 0600 sibling of config.json / identity.json. Holds the group key."""
    from .config import config_path

    return config_path().parent / "private-sync.json"


def state_file() -> Path:
    """Sync bookkeeping (what this machine already sent). A sidecar file, never the index schema."""
    return config_file().with_name("private-sync-state.json")


def load_config() -> dict[str, Any]:
    p = config_file()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def enabled(cfg: dict[str, Any] | None = None) -> bool:
    """True only on a machine that ran ``init`` or ``join`` and has not run ``off``."""
    cfg = load_config() if cfg is None else cfg
    return bool(cfg.get("enabled")) and bool(cfg.get("folder")) and bool(cfg.get("key")) and bool(cfg.get("group"))


def _save_config(cfg: dict[str, Any]) -> None:
    from .perms import write_private

    write_private(config_file(), json.dumps(cfg, indent=2) + "\n")


def _load_state() -> dict[str, Any]:
    p = state_file()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(state: dict[str, Any]) -> None:
    from .perms import write_private

    write_private(state_file(), json.dumps(state, indent=2, sort_keys=True) + "\n")


def _clean_label(label: str | None) -> str:
    text = re.sub(r"[^A-Za-z0-9._ -]", "", str(label or "")).strip()[:40]
    return text or "machine-" + secrets.token_hex(3)


# ------------------------------------------------------------------------------------------ join code


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def make_code(group: str, key: bytes) -> str:
    body = bytes.fromhex(group) + key
    check = hashlib.sha256(body).hexdigest()[:6]
    return f"{CODE_PREFIX}{_b64e(body)}-{check}"


_CODE_RE = re.compile(re.escape(CODE_PREFIX) + r"[A-Za-z0-9_=-]+")


def decode_text(raw: bytes) -> str:
    """Text from piped bytes: a UTF-8, UTF-16 or UTF-32 BOM is honored, and BOM-less UTF-16 (PowerShell 5 ``>``)
    is detected by its NUL bytes. Anything else decodes as UTF-8 with replacement."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", "replace")
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return raw.decode("utf-32", "replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", "replace")
    if len(raw) >= 4 and raw.count(b"\x00") >= len(raw) // 3:
        return raw.decode("utf-16-le" if raw[1:2] == b"\x00" else "utf-16-be", "replace")
    return raw.decode("utf-8", "replace")


def extract_code(data: str | bytes) -> str:
    """The join code inside whatever a shell, file or clipboard handed over: CRLF, a BOM, a trailing ``\\r``, quotes,
    surrounding words or a UTF-16 pipe. Returns the text unchanged (stripped) when no code is in it, so the
    caller's error stays 'not a private-sync join code'."""
    text = decode_text(data) if isinstance(data, (bytes, bytearray)) else str(data or "")
    text = text.replace("\x00", "").lstrip("\ufeff")
    m = _CODE_RE.search(text)
    return m.group(0) if m else text.strip().strip("\"'`")


def parse_code(code: str) -> tuple[str, bytes]:
    """(group id hex, 32-byte key) from a join code. Raises SyncError on anything malformed."""
    text = extract_code(code)
    if not text.startswith(CODE_PREFIX):
        raise SyncError("not a private-sync join code")
    body_s, _, check = text[len(CODE_PREFIX) :].rpartition("-")
    try:
        body = _b64d(body_s)
    except (ValueError, TypeError) as e:
        raise SyncError("join code is not valid") from e
    if len(body) != 48 or not hmac.compare_digest(hashlib.sha256(body).hexdigest()[:6], check):
        raise SyncError("join code is not valid (typo or truncated)")
    return body[:16].hex(), body[16:]


# ------------------------------------------------------------------------------------------- crypto


def _key(cfg: dict[str, Any]) -> bytes:
    key = _b64d(str(cfg.get("key") or ""))
    if len(key) != 32:
        raise SyncError("private-sync key is missing or damaged; run claimidx sync-private join again")
    return key


def record_id(key: bytes, fp: str) -> str:
    """Opaque, stable file name for a fingerprint: the folder never sees the fingerprint itself."""
    return hmac.new(key, b"rid|" + fp.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _aad(group: str, rid: str) -> bytes:
    return _AAD + b"|" + group.encode("ascii") + b"|" + rid.encode("ascii")


def seal(key: bytes, group: str, rid: str, record: dict[str, Any]) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    plain = json.dumps(record, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return _MAGIC + nonce + AESGCM(key).encrypt(nonce, plain, _aad(group, rid))


def open_sealed(key: bytes, group: str, rid: str, blob: bytes) -> dict[str, Any] | None:
    """The decrypted record, or None if the bytes are not an authentic record for this group and id."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(blob) < len(_MAGIC) + 12 + 16 or not blob.startswith(_MAGIC):
        return None
    nonce = blob[len(_MAGIC) : len(_MAGIC) + 12]
    try:
        plain = AESGCM(key).decrypt(nonce, blob[len(_MAGIC) + 12 :], _aad(group, rid))
        data = json.loads(plain.decode("utf-8"))
    except (InvalidTag, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or data.get("v") != 1:
        return None
    if record_id(key, str(data.get("fp") or "")) != rid:
        return None  # a valid record renamed onto another id
    return data


# ------------------------------------------------------------------------------------------ records


def _group_dir(cfg: dict[str, Any]) -> Path:
    return Path(str(cfg["folder"])).expanduser() / _SUBDIR / str(cfg["group"])


def _has_secret(*texts: Any) -> bool:
    from .security import SecretError, reject_secrets

    for t in texts:
        try:
            reject_secrets(str(t or ""))
        except SecretError:
            return True
    return False


def _excluded(cwd: str) -> bool:
    """A repo (or task dir) with a ``.claimidx-nosync`` file at its root never syncs its fixes."""
    if not cwd or not os.path.isabs(cwd):
        return False
    from .localfix import work_root

    try:
        return (Path(work_root(cwd)) / _NOSYNC).exists()
    except OSError:
        return False


def _outgoing(store, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """This machine's own kept fixes, as the plaintext records that would travel. Read-only."""
    from .localfix import _ID_PREFIX, KIND, _base_any

    me = str(cfg.get("machine_id") or "")
    out: list[dict[str, Any]] = []
    for row in store.iter_drafts(_ID_PREFIX):
        if row.get("kind") != KIND or not row.get("fp"):
            continue
        if row.get("origin_id") and row.get("origin_id") != me:
            continue  # imported from another machine: it already lives in the folder
        cwd = str(row.get("cwd") or "")
        if _excluded(cwd):
            continue
        if _has_secret(row.get("fix_b"), row.get("err"), row.get("command"), row.get("eval")):
            continue
        rec = {k: row.get(k) for k in _FIELDS}
        rec["v"] = 1
        rec["cwd"] = _base_any(cwd)  # never an absolute path (it carries a username)
        rec["machine"] = str(cfg.get("machine") or "")
        rec["machine_id"] = me
        out.append(rec)
    return out


def _accept(local: dict[str, Any] | None, inc: dict[str, Any]) -> bool:
    """Merge rule: last writer wins by ts, but an empty fix never replaces a kept one."""
    from .localfix import KIND

    if not local or local.get("kind") != KIND:
        return True
    if str(inc.get("ts") or "") <= str(local.get("ts") or ""):
        return False
    if str(local.get("fix_b") or "").strip() and not str(inc.get("fix_b") or "").strip():
        return False
    return True


def preview(store, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Exactly what ``run`` would send from this machine. Touches nothing, reads no folder."""
    cfg = load_config() if cfg is None else cfg
    if not enabled(cfg):
        return {"enabled": False, "records": []}
    recs = _outgoing(store, cfg)
    return {
        "enabled": True,
        "records": [
            {
                "fp": str(r["fp"])[:12],
                "command": r.get("command") or "",
                "fix_k": r.get("fix_k") or "",
                "cwd": r.get("cwd") or "",
                "fix_bytes": len(str(r.get("fix_b") or "")),
            }
            for r in recs
        ],
    }


def run(store, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Export this machine's kept fixes and import the other machines'. A disabled machine does nothing."""
    cfg = load_config() if cfg is None else cfg
    if not enabled(cfg):
        return {"enabled": False, "exported": 0, "imported": 0, "rejected": 0}
    key, group = _key(cfg), str(cfg["group"])
    gdir = _group_dir(cfg)
    root = Path(str(cfg["folder"])).expanduser()
    if not root.is_dir():
        raise SyncError(f"shared folder not found: {root}")
    gdir.mkdir(parents=True, exist_ok=True)
    state = _load_state()
    if state.get("group") != group:
        state = {"group": group, "sent": {}}
    sent: dict[str, str] = state.setdefault("sent", {})

    exported = 0
    for rec in _outgoing(store, cfg):
        rid = record_id(key, str(rec["fp"]))
        digest = hashlib.sha256(json.dumps(rec, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        if sent.get(rid) == digest and (gdir / f"{rid}.bin").exists():
            continue
        tmp = gdir / f".{rid}.{secrets.token_hex(4)}.tmp"
        try:
            tmp.write_bytes(seal(key, group, rid, rec))
            os.replace(tmp, gdir / f"{rid}.bin")  # one file per record, atomic: concurrent writers never collide
        except OSError:
            # Windows: a sync client can hold the target open. Skip it; the next run retries.
            try:
                tmp.unlink()
            except OSError:
                pass
            continue
        sent[rid] = digest
        exported += 1

    from .localfix import KIND, _base_any, _rid

    me = str(cfg.get("machine_id") or "")
    imported = rejected = 0
    for f in sorted(gdir.glob("*.bin")):
        rid = f.stem
        if not re.fullmatch(r"[0-9a-f]{32}", rid):
            rejected += 1
            continue
        try:
            if f.stat().st_size > _MAX_FILE:
                rejected += 1
                continue
            blob = f.read_bytes()
        except OSError:
            continue
        inc = open_sealed(key, group, rid, blob)
        if inc is None:
            rejected += 1
            continue
        if str(inc.get("machine_id") or "") == me:
            continue
        fp = str(inc.get("fp") or "")
        if not fp or _has_secret(inc.get("fix_b"), inc.get("err"), inc.get("command"), inc.get("eval")):
            rejected += 1
            continue
        from .localfix import tombstone_ts

        tomb = tombstone_ts(store, fp)
        if tomb and str(inc.get("ts") or "") <= tomb:
            continue  # forgotten on this machine after that copy was kept
        local = store.get_draft(_rid(fp))
        if not _accept(local, inc):
            continue
        payload = {k: inc.get(k) for k in _FIELDS}
        payload.update(
            {
                "kind": KIND,
                "fp": fp,
                "cwd": _base_any(str(inc.get("cwd") or "")),
                "solve_s": int(inc.get("solve_s") or 0),
                "fix_withheld": bool(inc.get("fix_withheld")),
                "origin": str(inc.get("machine") or "another machine")[:40],
                "origin_id": str(inc.get("machine_id") or "")[:40],
                "synced": True,
            }
        )
        store.put_draft(_rid(fp), fp, payload, str(payload.get("ts") or ""))
        imported += 1
    state["last_run"] = time.time()
    _save_state(state)
    return {"enabled": True, "exported": exported, "imported": imported, "rejected": rejected}


# ----------------------------------------------------------------------------------------- set up


def init(folder: str, machine: str | None = None, *, force: bool = False) -> tuple[dict[str, Any], str]:
    """Create a new sync group on this machine. Returns (config, join code). The code is shown once."""
    if enabled() and not force:
        raise SyncError("private sync is already on for this machine; use rotate for a new key, or off first")
    root = Path(str(folder or "")).expanduser()
    if not str(folder or "").strip() or not root.is_dir():
        raise SyncError(f"shared folder not found: {folder!r} (create it, or point at a folder you already sync)")
    group, key = secrets.token_bytes(16).hex(), secrets.token_bytes(32)
    cfg = {
        "v": 1,
        "enabled": True,
        "folder": str(root.resolve()),
        "group": group,
        "key": _b64e(key),
        "machine": _clean_label(machine),
        "machine_id": secrets.token_hex(8),
    }
    _save_config(cfg)
    return cfg, make_code(group, key)


def join(code: str, folder: str, machine: str | None = None) -> dict[str, Any]:
    group, key = parse_code(code)
    root = Path(str(folder or "")).expanduser()
    if not str(folder or "").strip() or not root.is_dir():
        raise SyncError(f"shared folder not found: {folder!r}")
    prev = load_config()
    cfg = {
        "v": 1,
        "enabled": True,
        "folder": str(root.resolve()),
        "group": group,
        "key": _b64e(key),
        "machine": _clean_label(machine or prev.get("machine")),
        "machine_id": str(prev.get("machine_id") or secrets.token_hex(8)),
    }
    _save_config(cfg)
    return cfg


def rotate() -> tuple[dict[str, Any], str]:
    """New group key for this machine. Other machines must join again with the new code."""
    cfg = load_config()
    if not enabled(cfg):
        raise SyncError("private sync is off on this machine")
    group, key = secrets.token_bytes(16).hex(), secrets.token_bytes(32)
    cfg.update({"group": group, "key": _b64e(key)})
    _save_config(cfg)
    return cfg, make_code(group, key)


def off() -> bool:
    """Turn private sync off on this machine and forget the group key. Local fixes stay; nothing is deleted."""
    cfg = load_config()
    if not cfg:
        return False
    _save_config({"v": 1, "enabled": False, "machine": cfg.get("machine") or "", "machine_id": cfg.get("machine_id") or ""})
    return True


def status() -> dict[str, Any]:
    """Safe to print: never includes the key or the join code."""
    cfg = load_config()
    st = _load_state()
    return {
        "enabled": enabled(cfg),
        "folder": cfg.get("folder") or "",
        "machine": cfg.get("machine") or "",
        "group": str(cfg.get("group") or "")[:8],
        "sent": len(st.get("sent") or {}) if st.get("group") == cfg.get("group") else 0,
        "last_run": st.get("last_run"),
    }
