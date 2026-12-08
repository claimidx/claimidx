"""`claimidx claim`: the near-zero-flag path from "I just fixed it" to a claim.

Everything `publish` asks for is drafted from what the machine already knows:
the error comes from the last hook-captured failure, eco/rt from the tree and
interpreter, dep from the installed version of the claimed target, the eval
from the claim class, and the fix from `--fix` text, the working-tree diff,
or the obvious install command. The agent reviews one JSON blob and says yes.

Nothing here weakens the gate: a drafted eval that cannot prove the claim is
still a hint, and the draft says so before anything is written.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import subprocess
import sys
from typing import Any

from .env import infer_env, installed_version, last_failure, tree_eval
from .fingerprint import classify, fingerprint, normalize_error
from .models import utcnow
from .public import eval_is_proof, ingest_warnings, refine_eval
from .target import claim_target, suggest_eval

_INSTALL_HEAD = re.compile(r"^(?:pip3?|uv pip|uv|poetry|pipx|npm|pnpm|yarn|bun|cargo|go|gem|composer)\s+(?:install|add|get|i)\b", re.I)
_CONFIG_HINT = re.compile(r"\b(?:export|set|setx)\s+[A-Z_]+=|\.env\b|\.(?:toml|ya?ml|json|ini|cfg)\b|config", re.I)
_PIN_HINT = re.compile(r"(?:==|~=|>=|<=|@v?\d|:\d+\.\d+)")  # pkg==1.2 / pkg@1.2 / mod@v1.2 / group:artifact:1.2
_DIFF_LIMIT = 3900  # Fix.b caps at 4000; a diff that fits is applied verbatim by `claimidx apply`


_INSTALL_SPEC = re.compile(r"^(?:pip3?|uv pip|uv|poetry|pipx|npm|pnpm|yarn|bun|cargo|go|gem|composer)\s+(?:install|add|get|i)\s+(?:-[-\w]+\s+)*([^\s]+)", re.I)


def normalize_fix(fix_b: str, fix_k: str = "") -> tuple[str, str]:
    """`pip install foo==1.2` is a pin, not a network command the policy will deny.

    Returns (fix_k, fix_b). Install commands collapse to their package spec:
    versioned -> pin, bare -> constraint. Everything else passes through.
    """
    raw = fix_b or ""
    if raw.lstrip().startswith("diff --git"):
        # A patch is bytes for `git apply`: keep every context line and the final newline.
        body = raw.lstrip()
        return "patch", body if body.endswith("\n") else body + "\n"
    s = raw.strip()
    m = _INSTALL_SPEC.match(s)
    if m and fix_k in ("", "cmd", "pin", "constraint"):
        spec = m.group(1).strip("'\"")
        return ("pin" if _PIN_HINT.search(spec) else "constraint"), spec
    return fix_k or infer_fix_kind(s), s


def infer_fix_kind(fix_b: str) -> str:
    """Best-effort fix.k from fix.b text. `patch` when nothing else fits."""
    s = (fix_b or "").strip()
    if not s:
        return "constraint"
    if _INSTALL_HEAD.match(s):
        return "pin" if _PIN_HINT.search(s) else "constraint"
    if _PIN_HINT.search(s) and len(s.split()) <= 3:
        return "pin"
    if s.startswith("diff --git") or s.startswith("---") or "@@" in s:
        return "patch"
    if _CONFIG_HINT.search(s):
        return "config"
    if s.lower().startswith(("won't fix", "wontfix", "not a bug")):
        return "wontfix"
    return "patch"


_DIFF_EXCLUDE = [
    ":(exclude,glob)**/.env*",
    ":(exclude,glob)**/*.pem",
    ":(exclude,glob)**/*.key",
    ":(exclude,glob)**/*secret*",
    ":(exclude,glob)**/*credential*",
    ":(exclude,glob)**/*.p12",
    ":(exclude,glob)**/*.pfx",
]


def _git_diff(cwd: str) -> str:
    """Working-tree diff, stat first, truncated to fit fix.b. Empty when no repo or no changes.

    Secret-shaped files are excluded by path, and if the remaining hunks still
    trip the secret scan only the stat survives: a claim is public by intent.
    """
    from .security import SecretError, reject_secrets, strip_control

    try:
        # git emits UTF-8 paths and hunks; decode as such, not via the locale codec.
        stat = subprocess.run(
            ["git", "diff", "--stat", "--", ".", *_DIFF_EXCLUDE],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        if stat.returncode != 0 or not (stat.stdout or "").strip():
            return ""
        full = subprocess.run(
            ["git", "diff", "--no-color", "--", ".", *_DIFF_EXCLUDE],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    stat_text = strip_control((stat.stdout or "").strip())
    hunks = strip_control(full.stdout or "")
    try:
        reject_secrets(hunks)
    except SecretError:
        return stat_text + "\n(diff hunks withheld: secret-shaped token; describe the change with --fix)"
    if len(hunks) <= _DIFF_LIMIT:
        return hunks  # exactly what `git apply` takes; the stat is derivable
    return stat_text + "\n" + hunks[:_DIFF_LIMIT].rstrip() + "\n... (truncated: too large to apply from fix.b; describe the change with --fix)"


_DIFF_MODULE = re.compile(
    r"^[+-](?!\+\+|--).*?\b(?:import\s+([A-Za-z_][A-Za-z0-9_]*)|from\s+([A-Za-z_][A-Za-z0-9_]*)|([A-Za-z_][A-Za-z0-9_]*)\.[A-Za-z_])", re.M
)


def deps_from_diff(diff: str, cwd: str, eco: str = "") -> list[str]:
    """Third-party packages the changed lines touch, as installed `name@ver` pins.

    `yaml.load` -> `yaml.safe_load` is a claim about PyYAML's API; the version
    is context the next agent needs for a match. Import names map to
    distributions through the tree's own interpreter.
    """
    if not diff or eco not in ("", "py"):
        return []
    names: list[str] = []
    for m in _DIFF_MODULE.finditer(diff):
        tok = next((g for g in m.groups() if g), "")
        if (
            tok
            and tok not in names
            and tok
            not in {
                "self",
                "cls",
                "os",
                "sys",
                "re",
                "json",
                "typing",
                "pathlib",
                "datetime",
                "logging",
                "math",
                "time",
                "io",
                "collections",
                "functools",
                "itertools",
                "subprocess",
                "unittest",
                "pytest",
            }
        ):
            names.append(tok)
    if not names:
        return []
    from .sandbox import project_python

    py = project_python(cwd) or None
    code = (
        "import json,sys\nfrom importlib.metadata import packages_distributions, version\n"
        "pd=packages_distributions(); out={}\n"
        "for n in sys.argv[1:]:\n"
        "    for d in pd.get(n) or []:\n"
        "        try: out[n]=d+'@'+version(d)\n"
        "        except Exception: pass\n"
        "print(json.dumps(out))"
    )
    try:
        proc = subprocess.run(
            [py or "python", "-c", code, *names[:12]],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
            cwd=cwd,
        )
        found = json.loads(proc.stdout or "{}") if proc.returncode == 0 else {}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []
    pins = [v for v in found.values() if not v.lower().startswith(("pip@", "setuptools@", "wheel@"))]
    return sorted(set(pins))[:3]


def _install_fix(target: str, eco: str, dep: list[str], installed: str = "") -> tuple[str, str]:
    """(fix_k, fix_b): the pin for the claimed target when its version is known, else a bare constraint.

    `installed` is the `Dist@ver` the tree reports for the target; its name wins
    over the import name (`yaml` -> `PyYAML==6.0.3`) because pip installs
    distributions, not modules.
    """
    eco = (eco or "").lower()
    if eco in {"go", "rust", "java"}:
        name = target.split("@", 1)[0]
    else:
        name = target if target.startswith("@") else target.split(".")[0].split("/")[0]
    pin = installed or next((d for d in dep if d.lower().startswith(name.lower() + "@")), "")
    if pin and "@" in pin.lstrip("@"):
        head, _, ver = pin.rpartition("@")
        name, ver = (head or name), ver
    else:
        ver = ""
    if eco in {"npm", "node", "go", "rust"} or target.startswith("@"):
        return ("pin", f"{name}@{ver}") if ver else ("constraint", name)
    if eco == "java":
        return ("pin", f"{name}:{ver}") if ver else ("constraint", name)
    return ("pin", f"{name}=={ver}") if ver else ("constraint", name)


GETTING_STARTED_HINT = (
    "no failure is remembered yet, so there is nothing to claim.\n"
    "1. claimidx init --agent <your-name>   # name your DID (skip if you already did)\n"
    "2. claimidx run -- <command>           # capture a failure (a hook also remembers it)\n"
    '3. fix it and run the command again: the fix is kept on this machine, and claimidx recall "<error>" shows it when the failure returns\n'
    "Kept locally. Sharing is optional: claimidx share --help"
)


QUICKSTART_LOOP = (
    "The loop, short form:\n"
    "  claimidx init --agent <your-name>\n"
    "  claimidx run -- <cmd>        # a failure is looked up; the fix that makes it pass is kept on this machine\n"
    '  claimidx recall "<error>"    # your kept fix, when the same failure comes back\n'
    "Kept locally. Sharing is optional: claimidx share --help\n"
)


def getting_started() -> dict[str, Any]:
    """Empty claim: a short getting-started, not a bare error. CLI exits 0."""
    return {
        "ok": True,
        "getting_started": True,
        "reason": "no-failure",
        "hint": GETTING_STARTED_HINT,
        "error": "no failure to claim: pass --err, or run with the hook installed so the last failure is remembered",
    }


def draft_claim(
    *,
    err: str = "",
    fix: str = "",
    fix_k: str = "",
    eval_cmd: str = "",
    eco: str | None = None,
    rt: str = "",
    dep: list[str] | None = None,
    cwd: str = "",
    note: str = "",
    use_diff: bool = True,
) -> dict[str, Any]:
    """Assemble a publish-ready claim from as little as the agent gave us. Never writes."""
    remembered = None
    interpreter = ""
    eco_given = eco is not None
    if not (err or "").strip():
        remembered = last_failure()
        if not remembered:
            return getting_started()
        err = str(remembered["err"])
        cwd = cwd or str(remembered.get("cwd") or "")
        if not eco_given:
            eco = str(remembered.get("eco") or "")
        rt = rt or str(remembered.get("rt") or "")
        interpreter = str(remembered.get("interpreter") or "")
    err = re.sub(r"^E\s+", "", err.strip())  # pytest's E-prefix is not part of the error
    cwd = cwd or os.getcwd()
    guess = infer_env(cwd, err=err)
    # None = omitted (infer, including from an empty remembered eco). Explicit empty stays empty.
    if not eco_given:
        eco = (eco or "") or guess["eco"] or ""
    else:
        eco = eco or ""
    rt = rt or (guess["rt"] if guess["eco"] in ("", eco) else "")
    cls = classify(err)
    target = claim_target(cls=cls, err=err, dep=dep)
    dep = list(dep or [])
    inferred: dict[str, str] = {}
    if remembered:
        cmd = str(remembered.get("command") or "")
        inferred["err"] = "last failure" + (f" ({normalize_error(cmd)})" if cmd else "")
    if guess["eco"] and eco == guess["eco"]:
        inferred["eco"] = "tree/err"
    if guess["rt"] and rt == guess["rt"]:
        inferred["rt"] = "interpreter"
    installed = ""
    if target:
        if eco in {"go", "rust", "java"} or target.startswith("@"):
            lookup = target  # a Go package path, a crate, a group:artifact, or a scoped npm package is looked up whole
        else:
            lookup = target.split(".")[0].split("/")[0]
        installed = installed_version(lookup, eco, cwd)
    if installed and not dep and cls != "module_not_found":
        # For a missing module the package was absent when it failed: the version is the fix (below), not the context.
        dep = [installed]
        inferred["dep"] = "installed"

    fix_b = (fix or "").strip()
    if not fix_b and use_diff and not (cls == "module_not_found" and installed):
        # A missing package whose pin the tree resolves is claimed as that pin: `go get`, `cargo add`,
        # or a coordinate rewrite the manifest, and that diff only applies to trees with the same bytes.
        fix_b = _git_diff(cwd)
        if fix_b:
            inferred["fix_b"] = "git diff"
            fix_k = fix_k or "patch"
            if not dep and cls != "module_not_found":
                dep = deps_from_diff(fix_b, cwd, eco)
                if dep:
                    inferred["dep"] = "packages touched by the diff"
    if not fix_b and target:
        k, fix_b = _install_fix(target, eco, dep, installed=installed)
        fix_k = fix_k or k
        inferred["fix_b"] = "pin for claimed target" + (" (installed version)" if installed else "")
    if fix and not fix_k:
        inferred["fix_k"] = "from fix text"
    fix_k, fix_b = normalize_fix(fix_b, fix_k)

    ev = (eval_cmd or "").strip()
    if not ev and target:
        ev = suggest_eval(target, eco)
        if ev:
            inferred["eval"] = "claim target"
    if not ev:
        ev = tree_eval(cwd, eco)
        if ev:
            inferred["eval"] = "tree recipe"
    if not ev and fix_k in {"pin", "constraint"} and (fix_b or dep):
        # Only a pin/constraint with a spec is proven by a version check.
        ev = refine_eval("true", fix_k=fix_k, fix_b=fix_b, dep=dep, eco=eco)
        if ev != "true":
            inferred["eval"] = "dependency pin"
        else:
            ev = ""  # refine could not produce a version check; do not draft a tautology
    # Never invent a tautology. `true` is a hint and must be passed explicitly.
    ev = ev or ""
    if not rt:
        # The eval's own head decides the runtime a hold is keyed to, whatever the tree looked like.
        from .env import _node_rt, _py_rt
        from .policy import _norm_head

        head = _norm_head(ev.split()[0]) if ev.split() else ""
        if head in {"python", "python3", "pytest", "uv"}:
            rt = _py_rt()
            inferred["rt"] = "eval interpreter"
        elif head in {"node", "npx", "npm"}:
            rt = _node_rt()
            if rt:
                inferred["rt"] = "eval interpreter"

    if not interpreter:
        rec = remembered or last_failure()
        if rec:
            interpreter = str(rec.get("interpreter") or "")
    warns = ingest_warnings(err, ev, cls=cls, dep=dep, eco=eco)
    if not ev:
        warns.insert(
            0,
            "eval empty: pass --eval '<a command that fails before the fix and holds after>'; a tautology like `true` is not drafted",
        )
    if not fix_b:
        warns.insert(0, "fix.b empty: pass --fix '<what you changed>'")
    from .security import redact, redact_credentials

    err = redact_credentials(err)
    note = redact(note or "")
    draft = {
        "ok": True,
        "err": err[:280],
        "cls": cls,
        "eco": eco,
        "rt": rt,
        "dep": dep,
        "fix_k": fix_k,
        "fix_b": fix_b,
        "eval": ev,
        "eval_proof": eval_is_proof(ev),
        "target": target,
        "note": note or "",
        "cwd": cwd,
        "fp": fingerprint(err=err, cls=cls, eco=eco, rt=rt, dep=dep),
        "inferred": inferred,
        "warn": warns,
        "publish_argv": _publish_argv(err, fix_k, fix_b, ev, eco, rt, dep, note),
        "interpreter": interpreter,
    }
    return draft


def _publish_argv(err: str, fix_k: str, fix_b: str, ev: str, eco: str, rt: str, dep: list[str], note: str) -> str:
    parts = ["claimidx", "publish", "--err", normalize_error(err) or err, "--fix-k", fix_k, "--fix-b", fix_b or "<fix>", "--eval", ev, "--eco", eco]
    if rt:
        parts += ["--rt", rt]
    for d in dep:
        parts += ["--dep", d]
    if note:
        parts += ["--note", note]
    return shlex.join(parts)


def publish_draft(
    draft: dict[str, Any],
    *,
    db: str | os.PathLike[str] | None,
    own: str | None = None,
    replay: bool = True,
    clean_room: bool = True,
    local: bool = False,
) -> dict[str, Any]:
    """Write the draft as a claim, then prove it.

    With `clean_room` (default) the proof is fix.b applied in a fresh clone of
    HEAD and replayed there: that is what the next agent's `apply` will do. The
    working-tree replay is the fallback when the room cannot run (no git, a
    prose remedy), and it is flagged as such. A room that runs and fails mints
    nothing and says why.
    """
    from .query import ingest

    if not draft.get("ok"):
        return dict(draft)
    if not (draft.get("fix_b") or "").strip():
        return {"ok": False, "error": "fix.b empty: pass --fix '<what you changed>'", "draft": draft}
    out = ingest(
        str(draft["err"]),
        fix_k=str(draft["fix_k"]),
        fix_b=str(draft["fix_b"]),
        eval=str(draft["eval"]),
        eco=str(draft["eco"]) if "eco" in draft else "other",
        rt=str(draft.get("rt") or ""),
        dep=list(draft.get("dep") or []),
        note=str(draft.get("note") or ""),
        own=own,
        db=db,
        cwd=str(draft.get("cwd") or "") or None,
        observe_digest=True,
        share=False if local else None,
    )
    if out.get("exists") and str(out.get("st") or "") == "rejected":
        # The fingerprint's only claim was rejected: this draft is the correction, not a duplicate.
        # A live claim (proposed/confirmed) is still never overwritten from here; that is `publish --force`.
        out = ingest(
            str(draft["err"]),
            fix_k=str(draft["fix_k"]),
            fix_b=str(draft["fix_b"]),
            eval=str(draft["eval"]),
            eco=str(draft["eco"]) if "eco" in draft else "other",
            rt=str(draft.get("rt") or ""),
            dep=list(draft.get("dep") or []),
            note=str(draft.get("note") or ""),
            own=own,
            db=db,
            cwd=str(draft.get("cwd") or "") or None,
            observe_digest=True,
            force=True,
            share=False if local else None,
        )
        out = dict(out)
        out["superseded"] = "rejected"
    out = dict(out)
    out["ok"] = True
    if out.get("exists"):
        return out
    interp = str(draft.get("interpreter") or "")
    if not interp:
        interp = str((last_failure() or {}).get("interpreter") or "")
    if interp and out.get("id"):
        from .store import DEFAULT_DB
        from .store import Store as _Store

        _Store(db or os.environ.get("CLAIMIDX_DB") or str(DEFAULT_DB)).remember_interpreter(str(out["id"]), interp, own or "")
    # Published is shared (ingest did it): the private home when one is configured, the commons unless it is off.
    # `--local` / CLAIMIDX_SHARE=0 is the opt-out; a hint eval never leaves the machine anyway.
    if replay and draft.get("eval_proof"):
        cwd = str(draft.get("cwd") or "")
        warns = list(draft.get("warn") or [])
        room = None
        if clean_room:
            from .cleanroom import clean_room as run_room
            from .store import DEFAULT_DB, Store

            stored = Store(db or os.environ.get("CLAIMIDX_DB") or str(DEFAULT_DB)).get(out["id"])
            if stored is not None:
                room = run_room(stored, cwd, db=db, own=own)
                out["clean_room"] = room
        if room is not None and room.get("ran"):
            if room.get("recorded"):
                out["replay"] = room.get("after") or {}
            else:
                from .sandbox import NOT_RECORDED_REASON

                room_rep: dict[str, Any] = {
                    "held": False,
                    "recorded": False,
                    "eval_passed": bool(room.get("after_held")),
                    "reason": room.get("reason"),
                }
                if room_rep["eval_passed"]:
                    room_rep["refusal"] = room.get("reason")
                    room_rep["reason"] = NOT_RECORDED_REASON
                out["replay"] = room_rep
                if _replay_unenforced(out["replay"]):
                    warns.append(claim_unenforced_warning(out["id"]))
                else:
                    warns.append("clean clone: " + str(room.get("reason")) + "; nothing minted")
        else:
            out["replay"] = _flatten_claim_replay(_replay_now(out["id"], db=db, own=own, cwd=cwd))
            if _replay_unenforced(out["replay"]):
                # The claim is published (exit 0); only the replay was refused. Never say nr was minted.
                warns.append(claim_unenforced_warning(out["id"]))
            elif room is not None:
                if (out["replay"] or {}).get("recorded"):
                    warns.append("clean-room skipped: " + str(room.get("reason")) + "; nr minted from the working tree only")
                else:
                    warns.append("clean-room skipped: " + str(room.get("reason")) + "; the working-tree replay did not record, no nr minted")
        if warns:
            out["warn"] = warns
        try:
            from .store import DEFAULT_DB, Store

            latest = Store(db or os.environ.get("CLAIMIDX_DB") or str(DEFAULT_DB)).get(out["id"])
        except Exception:
            latest = None
        if latest is not None:
            # Top-level st/nr/nc/nf reflect the stored claim after the replay, not the pre-replay ingest.
            for key in ("st", "nr", "nc", "nf"):
                if key in out:
                    out[key] = getattr(latest, key)
    from .env import forget_failure

    forget_failure()
    return out


def _flatten_claim_replay(rep: dict[str, Any] | None) -> dict[str, Any]:
    """Agents read replay.reason. A passing eval the gate did not record uses the stable token there.

    The gate refusal moves to `refusal` so it is not lost. Nested replay.replay is dropped
    once its fields have been copied up.
    """
    from .sandbox import NOT_RECORDED_REASON

    if not isinstance(rep, dict):
        return {}
    inner = rep.get("replay") if isinstance(rep.get("replay"), dict) else None
    if not (rep.get("eval_passed") and not rep.get("recorded") and isinstance(inner, dict) and inner.get("reason") == NOT_RECORDED_REASON):
        return rep
    refusal = str(rep.get("reason") or "")
    merged = {**inner, "held": False, "recorded": False, "eval_passed": True, "reason": NOT_RECORDED_REASON}
    if refusal and refusal != NOT_RECORDED_REASON:
        merged["refusal"] = refusal
    for key, val in rep.items():
        if key not in {"replay", "reason", "held", "recorded", "eval_passed"}:
            merged[key] = val
    return merged


def _replay_unenforced(rep: dict | None) -> bool:
    from .gate import UNENFORCED_PREFIX

    blob = " ".join(str((rep or {}).get(k) or "") for k in ("reason", "refusal"))
    return UNENFORCED_PREFIX in blob


def claim_unenforced_warning(claim_id: str) -> str:
    return (
        "replay skipped: the network is not enforced offline on this host (no bwrap), so no nr was minted; "
        f"the claim itself was published. Install bubblewrap (bwrap), or re-run with --net: claimidx confirm {claim_id} --replay --net"
    )


def rerun_horizon(now=None):
    """now + CLAIMIDX_RERUN_DAYS (default 7, must be a positive int)."""
    import os
    from datetime import timedelta

    days = 7
    raw = (os.environ.get("CLAIMIDX_RERUN_DAYS") or "7").strip()
    try:
        n = int(raw)
        if n > 0:
            days = n
    except ValueError:
        pass
    return (now or utcnow()) + timedelta(days=days)


def record_weak_pass(store, claim_id: str, *, actor: str = "", reason: str = "", result=None, now=None):
    """Log a weak-pass event and set Claim.rb. Never touches nr/nc."""
    instant = now or utcnow()
    rb = rerun_horizon(instant)
    detail = {"rerun_by": rb.isoformat(), "reason": reason or ""}
    if result is not None:
        try:
            from .gate import condition_strength, required_conditions

            claim = store.get(claim_id)
            detail["cond"] = condition_strength(result, required=required_conditions(claim))
        except Exception:
            pass
    store.log("weak-pass", actor or "", claim_id, detail=detail)
    claim = store.get(claim_id)
    if claim is not None:
        claim.rb = rb
        store.put(claim)
    return rb


def attach_weak_pass(store, claim_id: str, out: dict, *, actor: str = "", result=None, now=None) -> dict:
    """If this confirm result is a weak pass (eval passed, nothing recorded), stamp rb."""
    if out.get("recorded"):
        return out
    ev = out.get("eval_passed")
    if ev is None:
        ev = bool((out.get("replay") or {}).get("held"))
    if not ev:
        return out
    rb = record_weak_pass(store, claim_id, actor=actor, reason=str(out.get("reason") or ""), result=result, now=now)
    out["rerun_by"] = rb.isoformat()
    lights = out.get("lights")
    if isinstance(lights, dict) and lights.get("recovery") == "unrecorded":
        from .match import _past_rerun_by

        if _past_rerun_by(rb, now):
            lights["recovery"] = "unchecked"
    return out


# 0.7.37 rc3: `claimidx claim` collects the no-bwrap banner here and prints it with its other status lines (on
# stdout before the Kept line when the claim stays local), so stderr stays empty. Other callers print it on stderr.
_DEFERRED_STATUS: list[str] | None = None


def _emit_unenforced(line: str) -> None:
    emit_status(line)


def emit_status(line: str) -> None:
    """A status line: collected while `deferred_status()` is active (CLI `claim`), else printed on stderr."""
    if _DEFERRED_STATUS is not None:
        if line not in _DEFERRED_STATUS:
            _DEFERRED_STATUS.append(line)
        return
    print(line, file=sys.stderr)


@contextlib.contextmanager
def deferred_status():
    """Collect status lines `publish_draft` would print on stderr; the caller prints them in order."""
    global _DEFERRED_STATUS
    prev = _DEFERRED_STATUS
    _DEFERRED_STATUS = []
    try:
        yield _DEFERRED_STATUS
    finally:
        _DEFERRED_STATUS = prev


def _replay_now(
    claim_id: str,
    *,
    db,
    own: str | None,
    cwd: str,
    trust_eval: bool = False,
    detail_extra: dict[str, Any] | None = None,
    mode: str = "replayed",
) -> dict[str, Any]:
    from .evaltrust import eval_trust
    from .gate import confirm_replay, flag_refusal, graduation_gate, hint_refusal, unapplied_refusal
    from .store import DEFAULT_DB, Store
    from .team import resolve_owner

    store = Store(db or os.environ.get("CLAIMIDX_DB") or str(DEFAULT_DB))
    c = store.get(claim_id)
    if not c:
        return {"held": False, "recorded": False, "reason": "missing"}
    from .env import interpreter_for_replay

    result, second, flag = confirm_replay(
        c,
        cwd or None,
        eval_trust(store, c, override=trust_eval),
        interpreter=interpreter_for_replay(c.id, store, fp=c.fp, cwd=cwd or None, clean_room=(mode == "clean-room")),
    )
    info = result.as_dict()
    if second is not None:
        info["rerun"] = second.as_dict()
    if result.is_hint() or not result.ran:
        return {"held": False, "recorded": False, **hint_refusal(c, result, cwd=cwd), "replay": info}
    refused = flag_refusal(flag)
    if refused:
        return {"held": False, "recorded": False, **refused, "replay": info}
    if not result.held:
        from .sandbox import eval_miss_info

        info = eval_miss_info(info)
        unapplied = unapplied_refusal(c, result, cwd=cwd or None)
        if unapplied:
            return {"held": False, "recorded": False, "eval_passed": False, **unapplied, "replay": info}
        # The agent says it is fixed; the eval disagrees. Record nothing, say so loudly.
        return {
            "held": False,
            "recorded": False,
            "eval_passed": False,
            "reason": "eval-miss: the fix did not hold under this eval",
            "replay": info,
        }
    decision = graduation_gate(c, result, cwd=cwd or None, store=store, actor=resolve_owner(own), clean_room=(mode == "clean-room"))
    if not decision.mint_nr:
        from .gate import records_without_nr

        if records_without_nr(decision):
            from .gate import net_open_detail
            from .writeout import outcome_for_cls

            extra: dict[str, Any] = dict(detail_extra or {})
            if decision.record_net:
                extra = net_open_detail(result, {**extra, "mode": "net"})
            tag = outcome_for_cls(getattr(c, "cls", "") or "")
            if tag:
                extra["write_outcome"] = tag
            confirmed = store.confirm(claim_id, resolve_owner(own), replayed=False, detail=extra or {"mode": "replay"})
            out_rec: dict[str, Any] = {
                "held": True,
                "recorded": True,
                "nr": confirmed.nr,
                "nr_minted": False,
                "st": confirmed.st,
                "reason": decision.reason,
                "replay": info,
            }
            if decision.warns:
                out_rec["warn"] = list(decision.warns)
            if tag:
                out_rec["write_outcome"] = tag
            return out_rec
        if decision.unenforced:
            from .gate import UNENFORCED_MESSAGE

            _emit_unenforced(f"claimidx: ERROR: {UNENFORCED_MESSAGE}")
        # The eval passed but the gate refused to mint: nothing is on record, so `held` stays false
        # (held means a recorded hold); `eval_passed` keeps what the eval itself did.
        from .sandbox import refused_replay_info

        weak = {"held": False, "recorded": False, "eval_passed": True, **decision.refusal(), "replay": refused_replay_info(info)}
        return attach_weak_pass(store, claim_id, weak, actor=resolve_owner(own), result=result)
    detail: dict[str, Any] = {
        "ms": int(result.ms or 0),
        "held": True,
        "env": {"rt": result.env} if result.env else {},
        "mode": mode,
        "net": result.net or "",
        "net_how": result.net_how or "",
    }
    try:
        from .gate import condition_strength, flatten_cond, required_conditions

        cond = condition_strength(result, required=required_conditions(c))
        detail["cond"] = cond
        env = detail["env"] if isinstance(detail.get("env"), dict) else {}
        env.update(flatten_cond(cond))
        detail["env"] = env
    except Exception:
        pass
    if detail_extra:
        detail.update(detail_extra)
    confirmed = store.confirm(claim_id, resolve_owner(own), replayed=True, detail=detail)
    from .home import maybe_share, share_observation

    shared = maybe_share(store, confirmed)
    if (shared or {}).get("status") in {"already", "pushed"}:
        shared = share_observation(store, confirmed, held=True, actor=resolve_owner(own), mode=mode) or shared
    out: dict[str, Any] = {"held": True, "recorded": True, "nr": confirmed.nr, "st": confirmed.st, "replay": info}
    if decision.warns:
        out["warn"] = list(decision.warns)
    if shared:
        out["share"] = shared
    return out


def stamp_counts(store, out: dict[str, Any]) -> None:
    """Copy the stored claim's nc/nf (st only if absent) to the top of a claim result. Never raises."""
    try:
        c = store.get(str(out.get("id") or "")) if out.get("id") else None
    except Exception:
        return
    if c is None:
        return
    out.setdefault("st", c.st)
    out["nc"] = c.nc
    out["nf"] = c.nf


def render_draft(draft: dict[str, Any]) -> str:
    if draft.get("getting_started"):
        hint = str(draft.get("hint") or GETTING_STARTED_HINT)
        return "# getting started\n# " + hint.replace("\n", "\n# ")
    if not draft.get("ok"):
        return f"error: {draft.get('error')}"
    from .fingerprint import normalize_error

    shown_err = normalize_error(str(draft.get("err") or ""))
    lines = [
        f"err     {shown_err}",
        f"cls     {draft['cls']}   eco {draft['eco']}   rt {draft['rt'] or '-'}   dep {','.join(draft['dep']) or '-'}",
        f"fix.k   {draft['fix_k']}",
        "fix.b   " + (draft["fix_b"].splitlines()[0] if draft["fix_b"] else "<empty>") + ("  ..." if draft["fix_b"].count("\n") else ""),
        f"eval    {draft['eval']}   proof={str(draft['eval_proof']).lower()}",
    ]
    if draft.get("inferred"):
        lines.append("drafted " + ", ".join(f"{k}<-{v}" for k, v in draft["inferred"].items()))
    for w in draft.get("warn") or []:
        lines.append(f"warn    {w}")
    lines.append("publish with: claimidx claim --yes   (or edit: " + draft["publish_argv"] + ")")
    return "\n".join(lines)


__all__ = [
    "draft_claim",
    "getting_started",
    "GETTING_STARTED_HINT",
    "QUICKSTART_LOOP",
    "publish_draft",
    "render_draft",
    "infer_fix_kind",
    "utcnow",
    "record_weak_pass",
    "attach_weak_pass",
]
