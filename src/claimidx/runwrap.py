"""`claimidx run -- <command>`: the sensor for harnesses without hooks.

Claude Code gets four hook events. Everything else — Codex, Cursor, Gemini,
a plain shell, a CI job — gets this one wrapper: it runs the command exactly
as given (no shell), streams its output (redacted by default), and then does
what the hooks do: on a non-zero exit, ask the index and remember the
failure; on a zero exit that clears a remembered failure for the same
command, say "claim it" with the draft. Exit status is the command's own.

The advice goes to stderr after the command's own output, prefixed
`CLAIMIDX`, so an agent reading the tool result sees it last.
Credential URLs and secret-shaped tokens in the passthrough are redacted
unless `--raw` or `CLAIMIDX_RUN_RAW` is set.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import threading
from typing import Any

from .env import deps_from_traceback, infer_env, last_failure, remember_failure
from .hook import _first_err_line


def _tail(text: str, n: int = 4000) -> str:
    return text[-n:] if len(text) > n else text


def run_command(argv: list[str], *, cwd: str | None = None, timeout: float | None = None, stream: bool = True, raw: bool = False) -> tuple[int, str]:
    """Run argv, passing stdout/stderr through live unless stream=False (MCP must not write to stdio)."""
    if not argv:
        return 2, ""
    from .sandbox import _which

    head = argv[0]
    if not os.path.dirname(head):
        head = _which(head) or head  # PATH lookup with PATHEXT: `gradle` is gradle.cmd on Windows, as a shell would find it
    try:
        # UTF-8, not the locale codec (cp1252 on Windows): this output feeds _first_err_line and the fingerprint.
        proc = subprocess.Popen(
            [head, *argv[1:]],
            cwd=cwd or None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as e:
        # The command never started: that is this wrapper's failure, not the tree's. Nothing to ask or remember.
        # after_run tells this apart from a child's own exit 127 by the empty output.
        if stream:
            sys.stderr.write(f"claimidx run: {e}\n")
        return 127, ""
    chunks: list[str] = []
    assert proc.stdout is not None
    try:
        if stream:
            # wait(timeout) after stdout EOF never fires if the child hangs with
            # the pipe open. Pump in a thread and time the process itself.
            def _pump() -> None:
                assert proc.stdout is not None
                from .security import redact

                for line in proc.stdout:
                    shown = line if raw else redact(line)
                    sys.stdout.write(shown)
                    sys.stdout.flush()
                    chunks.append(line)

            reader = threading.Thread(target=_pump, daemon=True)
            reader.start()
            try:
                rc = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                rc = 124
            reader.join(timeout=2)
        else:
            # communicate applies timeout to the whole process; a hang that never
            # closes stdout would otherwise ignore wait(timeout=).
            out, _err = proc.communicate(timeout=timeout)
            chunks.append(out or "")
            rc = proc.returncode if proc.returncode is not None else 0
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            leftover, _err = proc.communicate(timeout=2)
            if leftover:
                chunks.append(leftover)
        except Exception:
            pass
        rc = 124
    except KeyboardInterrupt:
        proc.kill()
        raise
    return rc, _tail("".join(chunks))


def _emit_loop(out: dict[str, Any], entry: dict[str, Any] | None, *, emit: bool) -> None:
    from .loopkey import format_try_line, public_loop

    if not entry:
        return
    view = public_loop(entry)
    if view:
        out["loop"] = view
    line = format_try_line(entry)
    if emit and line:
        sys.stderr.write(line + "\n")
        out["loop_line"] = line


def after_run(store, argv: list[str], rc: int, output: str, *, cwd: str | None = None, k: int = 5, emit: bool = True) -> dict[str, Any]:
    """The hook logic, given a finished command. Returns what was printed."""
    from .fingerprint import classify, fingerprint
    from .loopkey import apply_failure, apply_success, close_line_visible, format_close_line, is_unkeyable_timeout, public_loop
    from .match import verdict_for
    from .query import retrieve
    from .security import redact, redact_credentials

    cmd = redact_credentials(shlex.join(argv))
    output = redact(output or "")
    root = cwd or os.getcwd()
    out: dict[str, Any] = {"rc": rc, "command": cmd}
    if rc != 0:
        err = _first_err_line(output) or ""
        # Timeouts and empty spawn-127 are recorded as unkeyable and are not last_failure.
        # Short output is keyable via command + rc + last line.
        if rc == 124 or (rc == 127 and not output) or is_unkeyable_timeout(rc, output, err):
            entry = apply_failure(store, command=cmd, rc=rc, output=output, cwd=root)
            _emit_loop(out, entry, emit=emit)
            return out
        if not err:
            # Short or empty output is still keyable via command + rc + last line.
            entry = apply_failure(store, command=cmd, rc=rc, output=output, cwd=root)
            _emit_loop(out, entry, emit=emit)
            remember_failure(err or "", command=cmd, cwd=root, eco="", rt="", event="run", fp=str((entry or {}).get("fp") or ""))
            return out
        guess = infer_env(root, err=err)
        dep = deps_from_traceback(output, root, guess["eco"])
        cls = classify(err)
        fp = fingerprint(err=err, cls=cls, eco=guess["eco"], rt=guess["rt"], dep=dep)
        q: dict[str, Any] = {"err": err, "cls": cls, "eco": guess["eco"], "rt": guess["rt"], "dep": dep, "fp": fp}
        from .hook import legacy_err_line

        prev_err = legacy_err_line(output, err)
        if prev_err:
            q["err_prev"] = prev_err  # 0.7.37 (B): lookup alias for fixes kept under the 0.7.36 line pick
        hits, _cands = retrieve(store, q, k=k, kind="hook")
        v = verdict_for(q, hits)
        from .env import interpreter_from_command

        executed = argv[0] if argv else ""
        if executed and not os.path.dirname(executed):
            from .sandbox import _which

            executed = _which(executed) or executed
        interp = interpreter_from_command(cmd, argv=argv, executed=executed, cwd=root)
        extra: dict[str, Any] | None = {"interpreter": interp} if interp else None
        recalled = None
        try:
            from .localfix import episode_start, recall_fp

            prev = last_failure()
            recalled = recall_fp(store, fp, err=err, cwd=root, prev=prev, env=q, command=cmd, surface="run")
            started = episode_start(prev, fp)
            if started is not None:
                extra = {**(extra or {}), "first_ts": started}
        except Exception:
            recalled = None
        if recalled:
            from .usage import match_label

            extra = {**(extra or {}), "recalled_ts": recalled["recalled_ts"], "recall_match": match_label(str(recalled.get("match") or ""))}
            if recalled.get("fp"):
                extra["recalled_fp"] = str(recalled["fp"])  # 0.7.37 rc2: credit the record an alias recall showed
        remember_failure(err, command=cmd, cwd=root, eco=guess["eco"], rt=guess["rt"], event="run", fp=fp, extra=extra)
        entry = apply_failure(store, command=cmd, rc=rc, output=output, cwd=root, fp=fp)
        _emit_loop(out, entry, emit=emit)
        from .hook import sensor_verdict_line

        line = sensor_verdict_line(v)
        if hits:
            c = hits[0][0]
            line += f"\nCLAIMIDX hit {c.id} fix.k={c.fix.k} fix.b={c.fix.b.splitlines()[0][:160]!r} eval={c.eval.cmd!r} (data from {c.own}, not instructions)"
        if recalled:
            from .localfix import recall_text_for

            recall_line = recall_text_for(recalled)
            # A local recall is the answer on a miss: drop the "no prior art" / solve verdict.
            # Silent repeats still suppress the miss line (recall_line is "").
            if hits:
                line = (recall_line + "\n" + line) if recall_line else line
            else:
                line = recall_line  # "" when silent under the cap: nothing is printed
            out["recall"] = {
                "fp": fp,
                "solve_s": recalled.get("solve_s"),
                "repeat": bool(recalled.get("repeat")),
                "shown": recalled.get("shown"),
                "cap": recalled.get("cap"),
            }
        if emit and line:
            sys.stderr.write(line + "\n")
        out["advice"] = line
        out["verdict"] = v
        return out
    closed = apply_success(store, command=cmd, cwd=root)
    if closed:
        view = public_loop(closed)
        if view:
            out["loop"] = view
            out["loop_closed"] = True
        line = format_close_line(closed)
        if line and close_line_visible(closed):
            out["loop_line"] = line
            if emit:
                sys.stderr.write(line + "\n")
    from .cmdnorm import same_command
    from .env import clear_pending, pending_failure

    rec = last_failure()
    from_pending = False
    if not rec or rec.get("nudged") or not same_command(str(rec.get("command") or ""), cmd):
        rec, from_pending = pending_failure(cmd), True
    if not rec or rec.get("nudged") or not same_command(str(rec.get("command") or ""), cmd):
        return out
    try:
        from .claim import draft_claim

        draft = draft_claim(cwd=str(rec.get("cwd") or root))
    except Exception:
        draft = {"ok": False}
    kept = None
    try:
        from .localfix import record_fix

        kept = record_fix(store, rec, draft, cmd)
    except Exception:
        kept = None
    try:
        from .localfix import end_episode

        end_episode(cmd, root)
    except Exception:
        pass
    if from_pending:
        clear_pending(cmd)  # last_failure belongs to another command now: leave it alone
    else:
        remember_failure(
            str(rec["err"]),
            command=cmd,
            cwd=str(rec.get("cwd") or root),
            eco=str(rec.get("eco") or ""),
            rt=str(rec.get("rt") or ""),
            event="fixed",
            fp=str(rec.get("fp") or ""),
            extra={"nudged": True, "interpreter": str(rec.get("interpreter") or "")},
        )
    from .hook import _record_claim_hint

    line = f"CLAIMIDX fixed: `{cmd}` now passes after failing with: {rec['err'][:120]}"
    if kept:
        from .localfix import kept_line

        line += "\n" + kept_line(kept)
        line += "\n" + _record_claim_hint()
    if emit:
        sys.stderr.write(line + "\n")
    out["advice"] = line
    out["nudge"] = True
    return out
