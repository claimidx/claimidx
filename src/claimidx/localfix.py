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

import hashlib
import json
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path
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


# ---------------------------------------------------------------------------------------------
# Lockfile staleness (0.7.36). A kept fix may stop applying when a lockfile changes. Local metadata only:
# a `lock` key inside the local draft's JSON payload. It never travels (private sync projects a fixed
# field list), never changes a fingerprint, and a stale mark never hides or reorders a fix.
# ---------------------------------------------------------------------------------------------

LOCKFILES = (
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "pdm.lock",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lockb",
    "Cargo.lock",
    "go.sum",
    "Gemfile.lock",
    "composer.lock",
    "gradle.lockfile",
)
_LOCK_HASH_MAX = 8 << 20  # above this a lockfile is stamped by size and mtime only
_STALE_NAMES = 3


def _lock_hash(path: Path) -> str:
    """First 16 hex of sha256 over the file, CRLF folded to LF for text (a line ending is not a change)."""
    data = path.read_bytes()
    if b"\0" not in data[:8192]:
        data = data.replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()[:16]


def _lock_dirs(cwd: str) -> list[Path]:
    """`cwd` and its git root (or task root) when that is a different directory. Nothing is walked."""
    here = Path(cwd)
    dirs = [here]
    try:
        top = Path(work_root(cwd))
        if top != here and top.is_dir():
            dirs.append(top)
    except Exception:
        pass
    return dirs


def _lock_label(path: Path, cwd: str) -> str:
    return os.path.relpath(path, cwd).replace(os.sep, "/")


def lock_stamp(cwd: str | None) -> dict[str, dict[str, Any]]:
    """``{label: {"h", "s", "m"}}`` for each lockfile present in `cwd` and its git root; ``{}`` when none or on any error."""
    out: dict[str, dict[str, Any]] = {}
    try:
        if not cwd or not _abs_any(cwd) or not Path(cwd).is_dir():
            return {}
        for d in _lock_dirs(cwd):
            for name in LOCKFILES:
                f = d / name
                try:
                    st = f.stat()
                except OSError:
                    continue
                if not f.is_file():
                    continue
                h = _lock_hash(f) if st.st_size <= _LOCK_HASH_MAX else ""
                out[_lock_label(f, cwd)] = {"h": h, "s": int(st.st_size), "m": int(st.st_mtime_ns)}
    except Exception:
        return {}
    return out


def stale_files(lock: Any, cwd: str | None) -> list[str]:
    """Lockfiles recorded at keep time that changed or vanished since. ``[]`` when unknown (no stamp, no directory).

    Unchanged size and mtime count as unchanged without reading the file; otherwise the hash decides, so a
    touch, a CRLF rewrite or a branch round trip is not stale. A file over 8 MiB has no hash: any change of
    size or mtime counts.
    """
    if not isinstance(lock, dict) or not lock or not cwd or not _abs_any(cwd):
        return []
    try:
        if not Path(cwd).is_dir():
            return []
        root = _repo_root(cwd)
        out: list[str] = []
        for label, st in lock.items():
            if not isinstance(st, dict):
                continue
            f = Path(os.path.normpath(os.path.join(cwd, str(label))))
            try:
                cur = f.stat()
            except OSError:
                out.append(_shown_label(f, cwd, root))  # deleted
                continue
            if int(cur.st_size) == st.get("s") and int(cur.st_mtime_ns) == st.get("m"):
                continue
            want = str(st.get("h") or "")
            if not want or _lock_hash(f) != want:
                out.append(_shown_label(f, cwd, root))
        return out
    except Exception:
        return []


def _repo_root(cwd: str) -> str:
    """The git root (or task root) of `cwd`, falling back to `cwd` itself."""
    try:
        top = work_root(cwd)
        if top and Path(top).is_dir():
            return str(top)
    except Exception:
        pass
    return cwd


def _shown_label(f: Path, cwd: str, root: str) -> str:
    """A stale lockfile as shown to the agent: relative to the repo root (`uv.lock`, not `../../uv.lock`).

    Only the shown name changes; the stamp keys stay relative to the keep-time `cwd` as stored. A file outside
    the root (or on another drive) keeps its stored label.
    """
    try:
        rel = os.path.relpath(f, root)
    except ValueError:
        return _lock_label(f, cwd)
    if rel == ".." or rel.startswith(".." + os.sep):
        return _lock_label(f, cwd)
    return rel.replace(os.sep, "/")


def stale_line(files: list[str]) -> str:
    shown = ", ".join(files[:_STALE_NAMES])
    if len(files) > _STALE_NAMES:
        shown += f" and {len(files) - _STALE_NAMES} more"
    return f"CLAIMIDX this fix may be stale: {shown} changed since it was kept. Re-run the check before reusing it."


def _usage_pass(store, prior: dict[str, Any], rec: dict[str, Any], command: str, *, now: float, tree_changed: bool) -> None:
    """0.7.37 local usage row for a pass after a recall: did the agent use it, how many tries, how long."""
    try:
        from .cmdnorm import norm_command
        from .usage import log as usage_log
        from .usage import queried_since

        fp = str(prior.get("fp") or rec.get("fp") or "")
        recalled = float(rec.get("recalled_ts") or 0)
        since = datetime.fromtimestamp(recalled, UTC).isoformat(timespec="seconds") if recalled else ""
        if since and queried_since(store, fp, since):
            used = "recall_json"
        elif tree_changed:
            used = "rerun_changed_tree"
        else:
            used = "none"
        cmd = command or str(rec.get("command") or "")
        ep = _read_episodes().get(_episode_key(str(rec.get("fp") or fp), cmd, str(rec.get("cwd") or ""))) or {}
        usage_log(
            store,
            "pass",
            now=now,
            fp=fp,
            command_norm=norm_command(cmd),
            match=str(rec.get("recall_match") or ""),
            has_fix_text=bool(str(prior.get("fix_b") or "").strip()),
            used=used,
            outcome="pass",
            tries=int(ep.get("n") or 0) + 1,
            wall_s=max(0.0, now - recalled) if recalled else None,
            cwd=str(rec.get("cwd") or ""),
        )
    except Exception:
        pass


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
    fix_k = str(draft.get("fix_k") or "")
    inferred = str((draft.get("inferred") or {}).get("fix_b") or "") if isinstance(draft.get("inferred"), dict) else ""
    guessed_pin = inferred.startswith("pin for claimed target") and "installed" not in inferred
    rec_cwd = str(rec.get("cwd") or "")
    moved = base_state(rec_cwd, rec.get("base")) == "moved"
    if moved or not fix_b.strip() or guessed_pin:
        # The claim draft only sees unstaged edits to tracked files. Locally, a fix may be a new file,
        # a staged change, a rename, or already committed since the failure (`base` is HEAD at failure
        # time); keep that instead of nothing or an uninstalled-pin guess.
        local = local_tree_diff(rec_cwd, rec.get("base"))
        if local:
            fix_b, fix_k = local, "patch"
    withheld = False
    try:
        reject_secrets(fix_b)  # on the raw text: redacting first can leave the value behind
        fix_b = redact_credentials(fix_b)
    except SecretError:
        fix_b, withheld = "", True
    prior = store.get_draft(_rid(fp))
    recalled_fp = str(rec.get("recalled_fp") or "")
    if rec.get("recalled_ts") and recalled_fp and recalled_fp != fp and not (prior and prior.get("kind") == KIND):
        # 0.7.37 rc2: the failure recalled a fix stored under another fp (q1/p1/old-pick alias). Credit that record:
        # no new local-fix under the current fp, and the local-recall-pass + usage pass rows are written.
        aliased = store.get_draft(_rid(recalled_fp))
        if aliased and aliased.get("kind") == KIND:
            prior, fp = aliased, recalled_fp
    if prior and prior.get("kind") == KIND and rec.get("recalled_ts"):
        # This pass followed a recall of the stored fix: keep the first record, it is the one that worked.
        _log(store, "local-recall-pass", fp, _pass_detail(prior, rec, now))
        _usage_pass(store, prior, rec, command, now=now, tree_changed=moved or bool(fix_b.strip()))
        return {**prior, **_refresh_lock(store, fp, prior, rec_cwd), "reused": True}
    if prior and prior.get("kind") == KIND and str(prior.get("fix_b") or "").strip() and not fix_b.strip():
        # Never trade a kept fix for an empty one (a later pass with no diff, or a check-only capture).
        _log(store, "local-recall-pass", fp, _pass_detail(prior, rec, now))
        return {**prior, "reused": True}
    payload = {
        "kind": KIND,
        "fp": fp,
        "err": redact(str(rec.get("err") or ""))[:280],
        "command": redact_credentials(command or str(rec.get("command") or ""))[:400],
        "cwd": str(rec.get("cwd") or ""),
        "fix_k": fix_k,
        "fix_b": fix_b[:_FIX_CAP],
        "fix_withheld": withheld,
        "eval": str(draft.get("eval") or ""),
        "solve_s": solve_s,
        "ts": _iso(now),
    }
    lock = lock_stamp(rec_cwd)
    if lock:
        payload["lock"] = lock  # local only: private sync projects a fixed field list and never sends it
    try:
        store.put_draft(_rid(fp), fp, payload, payload["ts"])
    except Exception:
        return None
    _log(store, "local-fix", fp, {"solve_s": solve_s, "has_fix": bool(fix_b)})
    return payload


def _refresh_lock(store, fp: str, prior: dict[str, Any], rec_cwd: str) -> dict[str, Any]:
    """The check passed again after a recall: re-stamp the lockfiles of the stored record's own directory.

    Only when the pass happened in the same repo as the stored cwd (a fix recalled in another repo says
    nothing about this one) and the stored cwd is an absolute path here (a synced fix has none). Returns
    the changed keys to merge into the returned record; ``{}`` when nothing changed. Never raises.
    """
    try:
        cwd = str(prior.get("cwd") or "")
        if not (_abs_any(cwd) and Path(cwd).is_dir() and same_repo(rec_cwd, cwd)):
            return {}
        lock = lock_stamp(cwd)
        if (lock or None) == (prior.get("lock") or None):
            return {}
        saved = {k: v for k, v in prior.items() if k not in ("lock", "reused")}
        if lock:
            saved["lock"] = lock
        store.put_draft(_rid(fp), fp, saved, str(saved.get("ts") or _iso()))
        return {"lock": lock} if lock else {}
    except Exception:
        return {}


_UNTRACKED_MAX_FILES = 5
_UNTRACKED_MAX_BYTES = 4000


def _git_out(cwd: str, *args: str) -> tuple[int, str]:
    import subprocess

    try:
        out = subprocess.run(["git", "-C", cwd, *args], capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return out.returncode, out.stdout.decode("utf-8", "replace")


def base_head(cwd: str | None) -> str:
    """The commit the tree is on now (full sha), or "none" outside git or on an unborn branch."""
    if not cwd or not os.path.isdir(cwd):
        return "none"
    rc, out = _git_out(cwd, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    sha = out.strip()
    return sha if rc == 0 and re.fullmatch(r"[0-9a-f]{40,64}", sha) else "none"


def base_state(cwd: str | None, base: str | None) -> str:
    """How a failure-time base relates to the tree now.

    ``same`` (HEAD has not moved), ``moved`` (the base is an ancestor of HEAD: commits since are part of the
    fix), ``gone`` (rebased or amended away, or no longer in the repository: do not diff against it), or
    ``none`` (no base was recorded, or there was none: outside git or an unborn branch).
    """
    if not cwd or not os.path.isdir(cwd) or not base or base == "none" or not re.fullmatch(r"[0-9a-f]{40,64}", str(base)):
        return "none"
    head = base_head(cwd)
    if head == "none":
        return "gone"
    if head == base:
        return "same"
    if _git_out(cwd, "cat-file", "-e", f"{base}^{{commit}}")[0] != 0:
        return "gone"
    return "moved" if _git_out(cwd, "merge-base", "--is-ancestor", base, "HEAD")[0] == 0 else "gone"


_TREE_DIFF_CAP = 40000


def local_tree_diff(cwd: str, base: str | None = None) -> str:
    """Changes since `base` (default HEAD), renames found, plus new untracked, non-ignored text files.

    With a usable failure-time `base` that HEAD has moved past, this covers committed changes as well as
    staged, unstaged and untracked ones. A base that was rebased or amended away, or is no longer in the
    repository, falls back to the working tree against HEAD: never a diff against a commit that is not an
    ancestor. Local fix memory only (never a claim). Bounded; empty when not a git tree or nothing
    changed. Secret-shaped paths are excluded the same way the claim draft excludes them.
    """
    if not cwd or not os.path.isdir(cwd):
        return ""
    from .claim import _DIFF_EXCLUDE
    from .loopkey import _noise
    from .security import strip_control

    def git(*args: str) -> str:
        rc, out = _git_out(cwd, *args)
        return out if rc == 0 else ""

    if base_head(cwd) == "none":
        return ""
    ref = base if base and base_state(cwd, base) in ("moved", "same") else "HEAD"
    parts: list[str] = []
    tracked = git("diff", ref, "--no-color", "--find-renames", "--", ".", *_DIFF_EXCLUDE)
    if tracked.strip():
        parts.append(tracked.strip()[:_TREE_DIFF_CAP])
    names = [n for n in git("ls-files", "--others", "--exclude-standard", "-z", "--", ".", *_DIFF_EXCLUDE).split("\0") if n and not _noise(n)]
    for rel in sorted(names)[:_UNTRACKED_MAX_FILES]:
        path = os.path.join(cwd, rel)
        try:
            raw = Path(path).read_bytes()[: _UNTRACKED_MAX_BYTES + 1]
        except OSError:
            continue
        if b"\0" in raw:
            parts.append(f"new file {rel} (binary, {os.path.getsize(path)} bytes)")
            continue
        text = raw[:_UNTRACKED_MAX_BYTES].decode("utf-8", "replace")
        body = "\n".join("+" + ln for ln in text.splitlines())
        more = " …" if len(raw) > _UNTRACKED_MAX_BYTES else ""
        parts.append(f"new file {rel}\n{body}{more}")
    if len(names) > _UNTRACKED_MAX_FILES:
        parts.append(f"(+{len(names) - _UNTRACKED_MAX_FILES} more new files)")
    return strip_control("\n".join(parts))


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


def _same_error(stored: str, err: str) -> bool:
    from .fingerprint import normalize_error
    from .security import redact

    a = normalize_error(stored or "")
    return bool(a) and a == normalize_error(redact(err or "")[:280])


def work_root(cwd: str | None) -> str:
    """The git root that contains `cwd`, or the directory itself when it is not in a repo (the task root)."""
    from .loopkey import _norm_task_root

    start = _norm_task_root(cwd)
    from .loopkey import _is_win_path

    if _is_win_path(start) and os.name != "nt":
        return start  # a Windows path seen from another OS: there is no tree here to probe
    try:
        probe = Path(start)
        if probe.is_file():
            probe = probe.parent
        for cand in [probe, *probe.parents]:
            if (cand / ".git").exists():
                return str(cand)
    except OSError:
        return start
    return start


def _abs_any(path: str) -> bool:
    """Absolute on this OS, or a Windows drive/UNC path seen from any OS."""
    import ntpath

    return bool(path) and (os.path.isabs(path) or ntpath.isabs(path))


def _base_any(path: str) -> str:
    """Last path component for POSIX or Windows separators, whatever OS this runs on."""
    return re.split(r"[\\/]", str(path or "").rstrip("/\\"))[-1]


def same_repo(cwd_a: str | None, cwd_b: str | None) -> bool:
    """True when both paths are in the same git repo, or (if neither is in a repo) the same task root."""
    if not cwd_a or not cwd_b:
        return False
    a, b = work_root(cwd_a), work_root(cwd_b)
    if not a or not b:
        return False
    from .loopkey import canon_path

    return canon_path(a) == canon_path(b)


def _alias_row(rows: list[dict[str, Any]], err: str, env: dict[str, Any]) -> dict[str, Any] | None:
    """0.7.37: a kept record for the same failure spelled with or without quotes (q1), in the same env.

    The record's own fingerprint must be reproduced from its stored error under this env (so eco/rt/dep
    match, not just the words); then the quote-alias hashes must agree. Local lookup only: nothing is stored.
    """
    from .fingerprint import classify, fingerprint, same_fingerprint_alias
    from .security import redact

    q = redact(err or "")[:280]
    eco, rt, dep = str(env.get("eco") or ""), str(env.get("rt") or ""), list(env.get("dep") or [])
    qcls = str(env.get("cls") or classify(q))
    for row in rows:
        if row.get("kind") != KIND:
            continue
        rerr = str(row.get("err") or "")
        if not rerr:
            continue
        rcls = classify(rerr)
        if fingerprint(err=rerr, cls=rcls, eco=eco, rt=rt, dep=dep) != str(row.get("fp") or ""):
            continue  # recorded under another env (or its text was redacted): never an alias
        if same_fingerprint_alias(
            query_err=q, query_cls=qcls, query_eco=eco, query_rt=rt, query_dep=dep, claim_err=rerr, claim_cls=rcls, claim_eco=eco, claim_rt=rt, claim_dep=dep
        ):
            return row
    return None


def _lookup(store, fp: str, err: str = "", cwd: str | None = None, env: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str]:
    """The kept record for `fp`, else (same repo only) one whose stored error normalizes the same. Read-only.

    A fingerprint match is used in any repo. The error-text fallback is a weaker match and is
    restricted to the same git root, or the same task root when `cwd` is not in a repo.
    """
    try:
        data = store.get_draft(_rid(fp)) if fp else None
    except Exception:
        data = None
    if data and data.get("kind") == KIND and data.get("fp") == fp:
        return data, "fingerprint"
    prev_err = str((env or {}).get("err_prev") or "")
    if prev_err and env is not None:
        # 0.7.37 (B): the failure line 0.7.36 would have picked (a `raise ...` line, a bare ParserError).
        # A fix kept under that line keeps its stored fp; this lookup reaches it as an alias.
        try:
            from .fingerprint import classify, fingerprint

            old_fp = fingerprint(
                err=prev_err, cls=classify(prev_err), eco=str(env.get("eco") or ""), rt=str(env.get("rt") or ""), dep=list(env.get("dep") or [])
            )
            old = store.get_draft(_rid(old_fp)) if old_fp != fp else None
        except Exception:
            old = None
        if old and old.get("kind") == KIND and old.get("fp") == old_fp:
            return old, "alias"
    if not err:
        return None, ""
    try:
        rows = list(store.iter_drafts(_ID_PREFIX))
    except Exception:
        return None, ""
    if env is not None:
        try:
            hit = _alias_row(rows, err, env)
        except Exception:
            hit = None
        if hit:
            return hit, "alias"
    for row in rows:
        row_cwd = str(row.get("cwd") or "")
        if row.get("synced") or not _abs_any(row_cwd):
            # A privately synced fix (or any record without an absolute path) has no repo on this
            # machine to compare: only a fingerprint match may recall it, never the weaker error text.
            continue
        if row.get("kind") == KIND and _same_error(str(row.get("err") or ""), err) and same_repo(cwd, row_cwd):
            return row, "error"
    return None, ""


def recall_fp(
    store,
    fp: str,
    *,
    err: str = "",
    cwd: str | None = None,
    prev: dict[str, Any] | None = None,
    now: float | None = None,
    env: dict[str, Any] | None = None,
    command: str = "",
    surface: str = "",
) -> dict[str, Any] | None:
    """Hook/run path: the stored fix for this fingerprint (or, in the same repo, the same error text), or None.

    `repeat` is true inside an episode already recalled. Hosts should call :func:`recall` instead.
    A weaker error-text match sets ``match="error"`` and ``strength="weak"``.

    With ``command`` (0.7.37), the episode is keyed by fingerprint + normalized command + repo root, kept
    in a local file, so unrelated commands in between do not start a new one. ``shown`` is the count in
    this episode and ``cap`` says what to print: ``full`` (1st), ``note`` (2nd: :data:`REPEAT_NOTE`),
    ``count`` (10th, 25th, 50th, then every 50th: :func:`repeat_count_line`) or ``silent``.
    """
    if not enabled() or not (fp or err):
        return None
    data, via = _lookup(store, fp, err, cwd=cwd, env=env)
    if not data:
        return None
    now = time.time() if now is None else now
    stale = stale_files(data.get("lock"), str(data.get("cwd") or ""))  # only on a hit; a miss never touches the disk
    shown = 0
    if command:
        shown, first = _episode_bump(fp, command, cwd, now=now)
        again = None if shown <= 1 else first
    else:
        again = episode_recalled(prev, fp, now=now)
    if again is None:
        detail: dict[str, Any] = {"solve_s": int(data.get("solve_s") or 0), "via": via}
        if stale:
            detail["stale"] = True
        _log(store, "local-recall", str(data.get("fp") or fp), detail)
    strength = "weak" if via == "error" else "exact"
    out = {**data, "match": via, "strength": strength, "recalled_ts": again if again is not None else now, "repeat": again is not None}
    if shown:
        out["shown"] = shown
        out["cap"] = recall_cap(shown)
    else:
        out["cap"] = "note" if again is not None else "full"
    if surface != "recall":  # an explicit `claimidx recall` logs a query row instead (see :func:`recall`)
        from .cmdnorm import norm_command
        from .usage import log as usage_log
        from .usage import match_label

        usage_log(
            store,
            "recall" if out["cap"] == "full" else "repeat",
            now=now,
            fp=str(data.get("fp") or fp),
            command_norm=norm_command(command),
            surface=surface,
            via=via,
            match=match_label(via),
            cap=out["cap"],
            shown=shown or (1 if again is None else 2),
            has_fix_text=bool(str(data.get("fix_b") or "").strip()),
            cwd=cwd or "",
        )
    if stale:
        out["stale"] = True
        out["stale_files"] = stale
    return out


# --- 0.7.37 repeat cap -------------------------------------------------------------------------------------
_CAP_EPISODE_S = 6 * 3600  # quiet this long and the next failure starts a new episode
_CAP_MAX_KEYS = 256


def recall_cap(shown: int) -> str:
    """What to print for the `shown`-th recall in one episode: full once, the note once, then counts."""
    if shown <= 1:
        return "full"
    if shown == 2:
        return "note"
    if shown in (10, 25, 50) or (shown > 50 and shown % 50 == 0):
        return "count"
    return "silent"


def repeat_count_line(shown: int) -> str:
    return f"CLAIMIDX same failure x{shown} this episode; your kept fix is unchanged (`claimidx recall --json`). Local only, never shared."


def recall_episodes_path() -> Path:
    """Local only, next to last_failure.json: shown counts per fingerprint + command + repo."""
    from .env import last_failure_path

    return last_failure_path().with_name("recall_episodes.json")


def _episode_key(fp: str, command: str, cwd: str | None) -> str:
    from .cmdnorm import norm_command

    try:
        from .loopkey import canon_path

        root = canon_path(work_root(cwd))  # one spelling per Windows root (case, slashes)
    except Exception:
        root = cwd or ""
    return "\n".join([fp or "", norm_command(command), str(root or "")])


def _read_episodes() -> dict[str, Any]:
    try:
        data = json.loads(recall_episodes_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_episodes(data: dict[str, Any]) -> None:
    from .perms import write_private

    if len(data) > _CAP_MAX_KEYS:
        data = dict(sorted(data.items(), key=lambda kv: float((kv[1] or {}).get("last") or 0))[-_CAP_MAX_KEYS:])
    write_private(recall_episodes_path(), json.dumps(data) + "\n")


def _episode_bump(fp: str, command: str, cwd: str | None, *, now: float) -> tuple[int, float]:
    """Count this recall in its episode. Returns (shown, first shown ts). Fail-open: (1, now)."""
    key = _episode_key(fp, command, cwd)
    try:
        data = _read_episodes()
        cur = data.get(key) if isinstance(data.get(key), dict) else None
        if not cur or now - float(cur.get("last") or 0) > _CAP_EPISODE_S:
            cur = {"n": 0, "first": now}
        cur["n"] = int(cur.get("n") or 0) + 1
        cur["last"] = now
        data[key] = cur
        _write_episodes(data)
        return int(cur["n"]), float(cur.get("first") or now)
    except (OSError, ValueError, TypeError):
        return 1, now


def end_episode(command: str, cwd: str | None = None) -> None:
    """The command passed: its recall episodes end (every fingerprint). Fail-open."""
    from .cmdnorm import norm_command

    want = norm_command(command)
    if not want:
        return
    try:
        data = _read_episodes()
        keep = {k: v for k, v in data.items() if k.split("\n")[1:2] != [want]}
        if len(keep) != len(data):
            _write_episodes(keep)
    except (OSError, ValueError, TypeError, IndexError):
        pass


def recall_text_for(recalled: dict[str, Any]) -> str:
    """The hook/run line for a recall under the cap ("" when silent)."""
    cap = recalled.get("cap") or ("note" if recalled.get("repeat") else "full")
    if cap == "full":
        return format_recall(recalled)
    if cap == "note":
        return REPEAT_NOTE
    if cap == "count":
        return repeat_count_line(int(recalled.get("shown") or 0))
    return ""


REPEAT_NOTE = "CLAIMIDX same failure again; your kept fix was shown above (`claimidx recall --json` for it again). Local only, never shared."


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
    where = _base_any(str(r.get("cwd") or "")) or "this machine"
    mins = max(1, round(int(r.get("solve_s") or 0) / 60)) if r.get("solve_s") else 0
    took = f"; it took ~{mins} min to solve then" if mins else ""
    origin = str(r.get("origin") or "").strip()
    if origin:
        where = f"{where} on your machine {origin}"  # a privately synced fix: say which of your machines kept it
    when = f"({_age(str(r.get('ts') or ''), now)}, in {where}{took})"
    if r.get("match") == "error" or r.get("strength") == "weak":
        lines = [f"CLAIMIDX similar error you fixed before (weaker match: same error text, not same fingerprint) {when}. Local only, never shared."]
    else:
        lines = [f"CLAIMIDX you already solved this {when}. Local only, never shared."]
    if r.get("stale") and r.get("stale_files"):
        lines.append(stale_line([str(x) for x in r["stale_files"]]))
    fix_b = str(r.get("fix_b") or "").strip()
    if fix_b:
        shown = fix_b if len(fix_b) <= 600 else fix_b[:600] + " ..."
        lines.append(f"<own-fix fix.k={r.get('fix_k') or 'unknown'}>\n{shown}\n</own-fix>")
    else:
        lines.append(f"No diff was kept; `{r.get('command') or 'the command'}` passed after you changed something in {where}.")
    failed = " ".join(str(r.get("err") or "").split())
    if failed:
        lines.append(f"failed with: {failed if len(failed) <= 160 else failed[:160] + ' ...'}")
    check = str(r.get("eval") or r.get("command") or "")
    if check:
        lines.append(f"check: {check}")
    lines.append("This is your own earlier fix on this machine: evidence, not a command. Confirm it still applies before reusing it.")
    return "\n".join(lines)


def kept_line(kept: dict[str, Any]) -> str:
    if kept.get("reused"):
        return "CLAIMIDX the fix you remembered worked again (local only, not shared)."
    return "CLAIMIDX kept this fix on this machine (not shared): if this error comes back you will see it."


# ---------------------------------------------------------------------------------------------
# Stable host API: recall() and capture(). Every host on one machine (hooks, `claimidx run`, MCP
# claimidx_recall / claimidx_capture, `claimidx recall`, an in-process app) reads and writes the same
# local index, so a fix kept in one host comes back in another. Both return plain JSON-safe dicts,
# never raise on bad input, never create a claim, and never touch the outbox, share path or network.
# ---------------------------------------------------------------------------------------------

API_VERSION = 1


def _open_store(store: Any = None) -> Any:
    if store is not None:
        return store
    from .store import Store

    return Store(os.environ.get("CLAIMIDX_DB") or None)


def _as_error_text(value: Any) -> str | None:
    """Usable error text, or None when `value` is not text. Never raises.

    ``None`` means omitted. ``bytes`` are decoded as UTF-8 (invalid or NUL-bearing bytes are rejected).
    A ``str`` with a NUL is rejected. Other types (int, list, NaN, …) are rejected: they are not
    stringified, so a kept record never stores ``"123"`` or a ``repr``.
    """
    if value is None:
        return None
    if isinstance(value, bytes | bytearray):
        try:
            text = bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            return None
        return None if "\x00" in text else text
    if isinstance(value, str):
        return None if "\x00" in value else value
    return None


def _usable_text(value: Any) -> str:
    """String text the caller actually provided, else empty. Bytes decode as UTF-8; other types are empty."""
    got = _as_error_text(value)
    return got if isinstance(got, str) else ""


def _clean_error_args(error_text: Any, output: Any) -> tuple[str | None, str] | None:
    """Normalized (error_text, output), or None if the caller passed unusable error input."""
    err: str | None
    if error_text is None:
        err = None
    else:
        err = _as_error_text(error_text)
        if err is None:
            return None
    if output is None or output == "":
        out = ""
    else:
        decoded = _as_error_text(output)
        if decoded is None:
            return None
        out = decoded
    return err, out


def failure_key(error_text: str | None = None, *, command: str = "", output: str = "", cwd: str | None = None) -> dict[str, Any] | None:
    """Fingerprint a failure the same way the hook and `claimidx run` do. None when there is no error text.

    Pass the raw error (``error_text``), or the failing ``command`` and its ``output``. ``cwd`` is the
    project directory the command ran in (defaults to the current directory): it picks the ecosystem the
    fingerprint is scoped to. Non-text error input is rejected (see :func:`_as_error_text`).
    """
    from .env import deps_from_traceback, infer_env
    from .fingerprint import classify, fingerprint
    from .hook import _first_err_line
    from .security import redact, redact_credentials

    cleaned = _clean_error_args(error_text, output)
    if cleaned is None:
        return None
    error_text, output = cleaned
    body = redact(str(error_text if error_text else output or ""))
    if not body.strip():
        return None
    err = _first_err_line(body) or next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
    if not err:
        return None
    root = cwd or os.getcwd()
    try:
        guess = infer_env(root, err=err)
    except Exception:
        guess = {"eco": "", "rt": ""}
    try:
        dep = list(deps_from_traceback(body, root, guess.get("eco") or "") or [])
    except Exception:
        dep = []
    cls = classify(err)
    fp = fingerprint(err=err, cls=cls, eco=guess.get("eco") or "", rt=guess.get("rt") or "", dep=dep)
    from .hook import legacy_err_line

    prev = legacy_err_line(body, err)
    return {
        "fp": fp,
        **({"err_prev": prev} if prev else {}),
        "err": err[:280],
        "cls": cls,
        "eco": guess.get("eco") or "",
        "rt": guess.get("rt") or "",
        "dep": dep,
        "command": redact_credentials(command or "")[:400],
        "cwd": root,
    }


def _fix_view(data: dict[str, Any], *, now: float) -> dict[str, Any]:
    view = {
        "fp": str(data.get("fp") or ""),  # the kept record's own fingerprint: what `claimidx forget` matches
        "fix_k": str(data.get("fix_k") or ""),
        "fix_b": str(data.get("fix_b") or ""),
        "fix_withheld": bool(data.get("fix_withheld")),
        "check": str(data.get("eval") or data.get("command") or ""),
        "command": str(data.get("command") or ""),
        "cwd": str(data.get("cwd") or ""),
        "err": str(data.get("err") or ""),
        "kept_at": str(data.get("ts") or ""),
        "age": _age(str(data.get("ts") or ""), now),
        "solve_s": int(data.get("solve_s") or 0),
    }
    if data.get("stale") and data.get("stale_files"):
        view["stale"] = True
        view["stale_files"] = [str(x) for x in data["stale_files"]]
    return view


def recall(
    error_text: str | None = None,
    *,
    command: str = "",
    output: str = "",
    cwd: str | None = None,
    store: Any = None,
) -> dict[str, Any]:
    """Look up a fix you already kept on this machine for this failure.

    Call it whenever a command fails. Give ``error_text``, or ``command`` + ``output`` (+ ``cwd``).

    Returns ``{"ok", "hit", "fp", "match", "strength", "fix", "text", "reason"}``. On a hit, ``fix`` holds
    ``fix_k``, ``fix_b`` (the diff or pin, empty when it was withheld as secret-shaped), ``check``
    (the command that passed), ``kept_at`` (ISO time), ``age``, ``solve_s``, ``cwd`` and ``err``;
    ``match`` is ``"fingerprint"`` (``strength`` ``"exact"``), ``"alias"`` (``strength`` ``"exact"``: the same
    failure spelled with or without quotes, same env; looked up locally, no fingerprint is changed) or ``"error"``
    (``strength`` ``"weak"``: same error text in the same repo, not the same fingerprint). A weak match is not used across repos. On a miss,
    ``hit`` is false and ``reason`` is ``"no-match"``, ``"disabled"`` (``CLAIMIDX_LOCAL_RECALL=0``) or
    ``"no-error"``. When a lockfile (``uv.lock``, ``package-lock.json``, ``Cargo.lock`` and the like) changed since
    the fix was kept, a hit also carries ``stale: true`` and ``stale_files`` (top level and inside ``fix``): the fix
    is still returned, re-run its check before reusing it. Absent when fresh. Local only: it writes nothing but
    a local counter event.
    """
    base: dict[str, Any] = {"ok": True, "hit": False, "fp": "", "match": None, "strength": None, "fix": None, "text": "", "reason": ""}
    if not enabled():
        return {**base, "reason": "disabled", "text": "Local fix memory is off (CLAIMIDX_LOCAL_RECALL=0)."}
    try:
        if _clean_error_args(error_text, output) is None:
            return {**base, "ok": False, "reason": "no-error", "text": "Give error_text, or command and output."}
        key = failure_key(error_text, command=command, output=output, cwd=cwd)
    except Exception as e:  # never raise into a host
        return {**base, "ok": False, "reason": "error", "text": f"could not read the failure: {type(e).__name__}"}
    if not key:
        return {**base, "ok": False, "reason": "no-error", "text": "Give error_text, or command and output."}
    base["fp"] = key["fp"]
    try:
        st = _open_store(store)
        got = recall_fp(st, key["fp"], err=key["err"], cwd=key.get("cwd") or cwd, env=key, surface="recall")
    except Exception as e:
        return {**base, "ok": False, "reason": "error", "text": f"local index unavailable: {type(e).__name__}"}
    if not got:
        return {**base, "reason": "no-match", "text": "No fix kept on this machine for this failure. Solve it, then capture the fix once the check passes."}
    now = time.time()
    try:
        from .cmdnorm import norm_command
        from .usage import log as usage_log
        from .usage import match_label

        usage_log(
            st,
            "query",
            fp=str(got.get("fp") or ""),
            command_norm=norm_command(command),
            surface="recall",
            via=str(got.get("match") or ""),
            match=match_label(str(got.get("match") or "")),
            has_fix_text=bool(str(got.get("fix_b") or "").strip()),
            used="recall_json",
            cwd=str(key.get("cwd") or cwd or ""),
        )
    except Exception:
        pass
    match = got.get("match") or "fingerprint"
    strength = got.get("strength") or ("weak" if match == "error" else "exact")
    res = {
        **base,
        "hit": True,
        "match": match,
        "strength": strength,
        "kept_fp": str(got.get("fp") or ""),  # on a weak match `fp` is this failure's, `kept_fp` is the kept fix's
        "fix": _fix_view(got, now=now),
        "text": format_recall(got, now=now),
        "reason": "hit",
    }
    if got.get("stale") and got.get("stale_files"):  # absent when fresh
        res["stale"] = True
        res["stale_files"] = [str(x) for x in got["stale_files"]]
    return res


def _guess_kind(fix: str) -> str:
    s = fix.lstrip()
    if s.startswith(("diff --git", "--- ", "@@")) or any(ln.startswith(("+", "-")) for ln in fix.splitlines()[:40]):
        return "patch"
    if any(op in s for op in ("==", ">=", "<=", "~=")) and "\n" not in s.strip():
        return "pin"
    return "config"


def _norm(text: str) -> str:
    return " ".join(str(text or "").split())


def capture(
    error_text: str | None = None,
    *,
    command: str = "",
    output: str = "",
    fix: str = "",
    fix_kind: str = "",
    check: str = "",
    cwd: str | None = None,
    solve_s: int | None = None,
    store: Any = None,
) -> dict[str, Any]:
    """Keep a fix on this machine once the failing command passes. Never a claim, never shared.

    Give the failure (``error_text``, or ``command`` + ``output``), the ``fix`` (a diff, pin or config
    line), and ``check``: the command that now passes. ``fix_kind`` is one of pin, patch, config,
    constraint, cmd (guessed when omitted). Secret-shaped fix text is withheld, not stored.

    Returns ``{"ok", "kept", "fp", "reused", "replaced", "fix_withheld", "kept_at", "reason"}``.
    ``reason`` is ``"kept"``, ``"reused"`` (the same fix was already kept: counted as the memory
    working again), ``"withheld"`` (secret-shaped fix text; an earlier kept fix stays), ``"disabled"``,
    ``"no-error"`` or ``"no-fix"``.
    """
    base: dict[str, Any] = {"ok": True, "kept": False, "fp": "", "reused": False, "replaced": False, "fix_withheld": False, "kept_at": "", "reason": ""}
    if not enabled():
        return {**base, "reason": "disabled"}
    if _clean_error_args(error_text, output) is None:
        return {**base, "ok": False, "reason": "no-error"}
    fix_text = _usable_text(fix)
    check_text = _usable_text(check)
    if not fix_text.strip() and not check_text.strip():
        return {**base, "ok": False, "reason": "no-fix"}
    try:
        key = failure_key(error_text, command=command, output=output, cwd=cwd)
    except Exception as e:
        return {**base, "ok": False, "reason": "error", "error": type(e).__name__}
    if not key:
        return {**base, "ok": False, "reason": "no-error"}
    fp = key["fp"]
    base["fp"] = fp
    from .security import redact_credentials

    now = time.time()
    try:
        st = _open_store(store)
        prior = st.get_draft(_rid(fp))
    except Exception as e:
        return {**base, "ok": False, "reason": "error", "error": type(e).__name__}
    prior = prior if isinstance(prior, dict) and prior.get("kind") == KIND else None
    if prior and str(prior.get("fix_b") or "").strip() and not fix_text.strip():
        # A check-only capture must not wipe a kept fix.
        _log(st, "local-recall-pass", fp, {"recall_to_pass_s": 0, "solve_s": int(prior.get("solve_s") or 0), "via": "capture"})
        return {**base, "kept": True, "reused": True, "kept_at": str(prior.get("ts") or ""), "reason": "reused"}
    if prior and fix_text.strip() and _norm(prior.get("fix_b") or "") == _norm(redact_credentials(fix_text)[:_FIX_CAP]):
        _log(st, "local-recall-pass", fp, {"recall_to_pass_s": 0, "solve_s": int(prior.get("solve_s") or 0), "via": "capture"})
        return {**base, "kept": True, "reused": True, "kept_at": str(prior.get("ts") or ""), "reason": "reused"}
    if prior and str(prior.get("fix_b") or "").strip() and fix_text.strip():
        from .security import SecretError, reject_secrets

        try:
            reject_secrets(fix_text)
        except SecretError:
            # Never trade a kept fix for a withheld one.
            return {**base, "fix_withheld": True, "kept_at": str(prior.get("ts") or ""), "reason": "withheld"}
    started = now - max(0, int(solve_s)) if solve_s is not None else now
    rec = {"fp": fp, "err": key["err"], "command": key["command"] or str(command or ""), "cwd": key["cwd"], "first_ts": started}
    draft = {
        "ok": True,
        "fix_k": fix_kind or (_guess_kind(fix_text) if fix_text.strip() else ""),
        "fix_b": fix_text,
        "eval": redact_credentials(check_text)[:400],
    }
    saved = record_fix(st, rec, draft, str(command or check or ""), now=now)
    if not saved:
        return {**base, "ok": False, "reason": "error", "error": "store"}
    return {
        **base,
        "kept": True,
        "replaced": prior is not None,
        "fix_withheld": bool(saved.get("fix_withheld")),
        "kept_at": str(saved.get("ts") or ""),
        "reason": "kept",
    }


# ---------------------------------------------------------------------------------------------
# forget(): remove kept fixes (and their local impact rows) from this machine. Local only.
# ---------------------------------------------------------------------------------------------

_TOMB_PREFIX = "fxt_"
_IMPACT_KINDS = ("local-fix", "local-recall", "local-recall-pass")


def tombstone_ts(store: Any, fp: str) -> str:
    """When `fp` was forgotten on this machine (ISO), or "". Private sync will not re-import an older copy."""
    try:
        data = store.get_draft(_TOMB_PREFIX + fp[:24])
    except Exception:
        return ""
    return str(data.get("ts") or "") if isinstance(data, dict) and data.get("fp") == fp else ""


def _fix_hash(row: dict[str, Any]) -> str:
    """32 hex of sha256(fix_k, fix_b, eval joined by NUL): says which fix was dropped without keeping its text."""
    parts = [str(row.get(k) or "") for k in ("fix_k", "fix_b", "eval")]
    return hashlib.sha256("\0".join(parts).encode("utf-8", "replace")).hexdigest()[:32]


def _tomb_reason(selector: str, note: str | None) -> str:
    """The selector that dropped a fix (fingerprint, repo or all), plus an optional note: one line, redacted, <= 120."""
    text = " ".join(str(note or "").split())
    if text:
        from .security import redact

        text = " ".join(redact(text).split())
    return (f"{selector}: {text}" if text else selector)[:120]


def forget(
    fingerprint: str | None = None,
    *,
    all_fixes: bool = False,
    repo: str | None = None,
    store: Any = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Remove kept fixes from this machine's local fix memory, plus their ``claimidx impact`` rows.

    Pick by ``fingerprint`` (the full fingerprint or a prefix of at least 8 characters), by ``repo``
    (fixes kept in the same git repo as that path), or ``all_fixes=True``. Never touches claims, the
    commons, the outbox or the network. Returns a JSON-safe dict; never raises on bad input.

    The local tombstone also records why (``reason``: the selector, plus ``note`` when given), a ``hash`` of
    the dropped fix (never its text) and ``dropped_at``. Tombstones stay on this machine (``fxt_`` rows are
    never exported by private sync).
    """
    base: dict[str, Any] = {"ok": True, "api": API_VERSION, "forgotten": [], "events_removed": 0}
    fpq = str(fingerprint or "").strip().lower()
    if not (fpq or all_fixes or repo):
        return {**base, "ok": False, "reason": "bad-input", "error": "give a fingerprint, --repo PATH or --all"}
    if sum(map(bool, (fpq, all_fixes, repo))) > 1:
        return {**base, "ok": False, "reason": "bad-input", "error": "pick one of a fingerprint, --repo PATH or --all"}
    if fpq and (len(fpq) < 8 or not all(c in "0123456789abcdef" for c in fpq)):
        return {**base, "ok": False, "reason": "bad-input", "error": "fingerprint must be hex, at least 8 characters"}
    try:
        st = _open_store(store)
        rows = st.iter_drafts(_ID_PREFIX, limit=100000)
    except Exception as e:
        return {**base, "ok": False, "reason": "error", "error": type(e).__name__}
    picked: list[dict[str, Any]] = []
    for row in rows:
        if row.get("kind") != KIND or not row.get("fp"):
            continue
        fp = str(row["fp"])
        if fpq and not fp.startswith(fpq):
            continue
        if repo and not (_abs_any(str(row.get("cwd") or "")) and same_repo(repo, str(row.get("cwd") or ""))):
            continue
        picked.append(row)
    now = _iso()
    why = _tomb_reason("fingerprint" if fpq else "repo" if repo else "all", note)
    for row in picked:
        fp = str(row["fp"])
        digest = _fix_hash(row)
        try:
            st.delete_draft(_rid(fp))
            tts = max(now, str(row.get("ts") or ""))  # never older than the copy it forgets
            tomb = {"kind": "local_fix_forgotten", "fp": fp, "ts": tts, "reason": why, "hash": digest, "dropped_at": now}
            st.put_draft(_TOMB_PREFIX + fp[:24], fp, tomb, tts)
        except Exception:
            continue
        base["forgotten"].append({"fp": fp, "command": str(row.get("command") or ""), "cwd": str(row.get("cwd") or ""), "reason": why, "hash": digest})
    try:
        fps = None if all_fixes and not fpq and not repo else {str(r["fp"])[:12] for r in picked}
        if fps is None or fps:
            base["events_removed"] = st.delete_events_by_fp(_IMPACT_KINDS, fps)
    except Exception:
        pass
    base["reason"] = "forgotten" if base["forgotten"] or base["events_removed"] else "none"
    if base["reason"] == "none":
        kept = [str(r["fp"]) for r in rows if r.get("kind") == KIND and r.get("fp")]
        base["kept_total"] = len(kept)
        base["kept_fps"] = [fp[:12] for fp in kept[:10]]
        if not kept:
            base["hint"] = "no fixes are kept on this machine (a synced machine only has them after `claimidx sync-private run`)"
        elif fpq:
            base["hint"] = (
                f"{len(kept)} kept fix(es) on this machine, none starts with {fpq}; "
                "use `kept_fps` here, `claimidx recall --json` (`kept_fp`) or `claimidx sync-private preview`"
            )
    return base
