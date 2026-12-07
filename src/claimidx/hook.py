"""Harness sensor: pull an error out of stdin (Claude Code hook JSON or raw stderr).

Does not apply fix.b. Fail-open: no error / secrets / parse issues → empty.
`claimidx init` writes Claude PostToolUseFailure (matcher Bash|PowerShell), Grok
`~/.grok/hooks/claimidx.json` (Grok fires PostToolUse for a failed shell, not
PostToolUseFailure), Codex PostToolUse (structured tool_response; Codex does not
emit PostToolUseFailure), and, when those configs exist, Cursor/Grok MCP
(`claimidx-mcp`) and a Copilot `postToolUseFailure` user hook. Never writes home
URLs or tokens.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any

from .security import SecretError, reject_secrets

_MARKER = "claimidx hook"

_ERR_LINE = re.compile(
    r"Error|Exception|FAILED|FATAL|Traceback|ModuleNotFound|TypeError|WRONGPASS|NOAUTH|"
    r"ImportError|EADDRINUSE|npm ERR|error:",
    re.I,
)
_SUCCESS_EVENTS = {"PostToolUse", "PreToolUse", "SessionStart", "Stop"}
_EVENT_CANON = {
    "post_tool_use": "PostToolUse",
    "post_tool_use_failure": "PostToolUseFailure",
    "session_start": "SessionStart",
    "session_end": "SessionEnd",
    "stop": "Stop",
    "pre_tool_use": "PreToolUse",
    "user_prompt_submit": "UserPromptSubmit",
    "after_shell_execution": "PostToolUse",
    "after_mcp_execution": "PostToolUse",
    "before_shell_execution": "PreToolUse",
    "after_tool": "PostToolUse",
    "before_tool": "PreToolUse",
    "after_agent": "AfterAgent",
    "before_agent": "UserPromptSubmit",
    "subagent_stop": "SubagentStop",
}
_HEURISTIC_FAILURE_EVENTS = {
    "after_shell_execution",
    "after_mcp_execution",
    "after_tool",
}
_BLOB_KEYS = (
    "tool_response",
    "tool_result",
    "toolResult",
    "error",
    "error_message",
    "errorMessage",
    "stderr",
    "output",
    "message",
    "content",
    "result",
)
_INNER_KEYS = (
    "stderr",
    "stdout",
    "output",
    "error",
    "error_message",
    "errorMessage",
    "content",
    "message",
    "output_for_prompt",
    "outputForPrompt",
    "llmContent",
    "llm_content",
    "returnDisplay",
    "return_display",
)
_TOOL_EVENTS = frozenset({"PostToolUse", "PostToolUseFailure"})
_FAILURE_KINDS = frozenset({"error", "timeout", "permission_denied"})
_NESTED_TOOL_KEYS = ("tool_response", "toolResponse", "tool_result", "toolResult")
_EXIT_KEYS = ("exit_code", "exitCode", "returncode")


def _snake_event(name: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).replace("-", "_").lower()


def canon_hook_event(name: str | None) -> str | None:
    """Claude PascalCase, Grok snake_case, and Cursor camelCase all become PascalCase."""
    raw = (name or "").strip()
    if not raw:
        return None
    if raw in _SUCCESS_EVENTS or raw in {"PostToolUseFailure", "AfterAgent", "SessionEnd", "SubagentStop"}:
        return raw
    return _EVENT_CANON.get(raw) or _EVENT_CANON.get(_snake_event(raw)) or raw


def _hook_event_raw(obj: dict) -> str:
    return str(obj.get("hook_event_name") or obj.get("hookEventName") or obj.get("type") or "")


def _parse_hook_obj(raw: str) -> dict | None:
    try:
        obj = json.loads((raw or "").strip())
    except (json.JSONDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _looks_like_incomplete_json(raw: str) -> bool:
    """True when stdin looks like a JSON object/array that never finished parsing."""
    text = (raw or "").strip()
    if not text or text[0] not in "{[":
        return False
    return _parse_hook_obj(text) is None


_ABSENCE_REASONS = frozenset({"no_envelope", "empty_extract", "parse_incomplete"})
_HANDLED_SILENT_EVENTS = frozenset({"PostToolUse", "PreToolUse", "SessionStart", "Stop", "AfterAgent", "SessionEnd", "SubagentStop", "UserPromptSubmit"})


def absence_telemetry_enabled(*, flag: bool | None = None) -> bool:
    """Opt-in sensor telemetry. CLAIMIDX_HOOK_ABSENCE=1 / true / yes, or an explicit True flag."""
    if flag is True:
        return True
    if flag is False:
        return False
    raw = (os.environ.get("CLAIMIDX_HOOK_ABSENCE") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def hook_absence_reason(raw: str, *, err: str | None = None, event: str | None = None) -> str | None:
    """Classify no-observation hook input. None when there is an err or a handled success/session path."""
    if err:
        return None
    text = (raw or "").strip()
    if not text:
        return "no_envelope"
    if _looks_like_incomplete_json(text):
        return "parse_incomplete"
    if event is None and err is None:
        # Recompute when caller did not pass extract results (avoid double work when they did).
        err, event = extract_hook_err(text)
        if err:
            return None
    if event in _HANDLED_SILENT_EVENTS:
        # Success nudge / session brief / stop reminder paths stay silent by design.
        return None
    return "empty_extract"


def absence_heartbeat(*, reason: str, event: str | None = None) -> dict[str, Any]:
    """Compact typed absence signal. Sensor telemetry only — never a light or fingerprint input."""
    if reason not in _ABSENCE_REASONS:
        raise ValueError(f"unknown absence reason: {reason}")
    out: dict[str, Any] = {"delivered": False, "reason": reason}
    if event:
        out["event"] = event
    return out


def format_absence_line(payload: dict[str, Any]) -> str:
    """Human/CLI compact line for opt-in absence telemetry."""
    reason = payload.get("reason") or "empty_extract"
    line = f"delivered: false reason={reason}"
    event = payload.get("event")
    if event:
        line += f" event={event}"
    return line


def _error_text(val: Any) -> list[str]:
    if isinstance(val, str) and val.strip():
        return [val]
    if not isinstance(val, dict):
        return []
    out: list[str] = []
    for key in ("message", "msg", "text", "type"):
        iv = val.get(key)
        if isinstance(iv, str) and iv.strip():
            out.append(iv)
    return out


def _payload_blobs(obj: dict) -> list[str]:
    blobs: list[str] = []
    for key in _BLOB_KEYS:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            blobs.append(val)
        elif isinstance(val, dict):
            for inner in _INNER_KEYS:
                iv = val.get(inner)
                if inner == "error":
                    blobs.extend(_error_text(iv))
                elif isinstance(iv, str) and iv.strip():
                    blobs.append(iv)
                elif isinstance(iv, list):
                    for item in iv:
                        if isinstance(item, str) and item.strip():
                            blobs.append(item)
                        elif isinstance(item, dict):
                            for k in ("text", "output", "content", "message"):
                                sv = item.get(k)
                                if isinstance(sv, str) and sv.strip():
                                    blobs.append(sv)
    return blobs


def _coerce_exit(val: Any) -> int | None:
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _payload_exit(obj: dict) -> int | None:
    for ek in _EXIT_KEYS:
        if ek in obj:
            code = _coerce_exit(obj[ek])
            if code is not None:
                return code
    for key in _BLOB_KEYS:
        val = obj.get(key)
        if isinstance(val, dict):
            for ek in _EXIT_KEYS:
                if ek in val:
                    code = _coerce_exit(val[ek])
                    if code is not None:
                        return code
    return None


def extract_hook_exit(raw: str) -> int | None:
    """Exit code from a Grok/Cursor toolResult envelope, or None if the payload has none."""
    obj = _parse_hook_obj(raw)
    return _payload_exit(obj) if obj else None


def _tool_layers(obj: dict) -> list[dict]:
    """Top-level payload, then one level of tool response objects."""
    layers = [obj]
    for key in _NESTED_TOOL_KEYS:
        val = obj.get(key)
        if isinstance(val, dict):
            layers.append(val)
    return layers


def _failure_kind(obj: dict, event: str | None) -> str | None:
    """Cursor failure_type on a tool event. Unknown kinds (cancelled) are not failures."""
    if event not in _TOOL_EVENTS:
        return None
    for layer in _tool_layers(obj):
        for key in ("failure_type", "failureType"):
            raw = layer.get(key)
            if isinstance(raw, str) and raw.strip().lower() in _FAILURE_KINDS:
                return raw.strip().lower()
    return None


def _tool_not_completed(obj: dict) -> bool:
    """Any failure_type on a tool layer (cancelled, interrupted, aborted, ...): the command did not run to a pass."""
    for layer in _tool_layers(obj):
        for key in ("failure_type", "failureType"):
            raw = layer.get(key)
            if isinstance(raw, str) and raw.strip():
                return True
    return False


def _structured_tool_failed(obj: dict, event: str | None) -> bool:
    """Dict tool_response only. A string body is not a structured failure."""
    if event not in _TOOL_EVENTS:
        return False
    for key in _NESTED_TOOL_KEYS:
        val = obj.get(key)
        if not isinstance(val, dict):
            continue
        if val.get("success") is False or val.get("is_error") is True or val.get("isError") is True:
            return True
        err = val.get("error")
        if isinstance(err, str) and err.strip():
            return True
        if isinstance(err, dict) and _error_text(err):
            return True
    return False


def posttooluse_is_failure(raw: str) -> bool:
    """Grok fires PostToolUse for a failed shell. Only trust an explicit non-zero exit."""
    obj = _parse_hook_obj(raw)
    if not obj:
        return False
    event = canon_hook_event(_hook_event_raw(obj) or None)
    if event != "PostToolUse":
        return False
    code = _payload_exit(obj)
    return code is not None and code != 0


def hook_is_failure(raw: str, event: str | None, err: str | None) -> bool:
    """True when this hook event is a failed command that should ask, not a success nudge."""
    if event == "PostToolUseFailure":
        return True
    obj = _parse_hook_obj(raw)
    if obj is not None and event in _TOOL_EVENTS:
        if _failure_kind(obj, event) or _structured_tool_failed(obj, event):
            return True
    code = extract_hook_exit(raw)
    if code is not None:
        return code != 0
    # 0.7.37: no exit code and no failure event or kind is not a failure. The old word match on the output
    # (`Error|Exception|FAILED`...) for exit-less afterShellExecution / AfterTool events captured source code,
    # passing test summaries and git log lines; those harnesses should wrap commands in `claimidx run`.
    return posttooluse_is_failure(raw)


# Harness events that carry no exit code: they are never captured (0.7.37), so the install and doctor say to
# wrap commands in `claimidx run` there.
EXITLESS_NOTE = (
    "CLAIMIDX note: shell events with no exit code (Cursor afterShellExecution) are not captured as failures; "
    "where a harness sends none, wrap commands in `claimidx run -- <cmd>`."
)


def is_exitless_event(raw: str) -> bool:
    """A JSON tool event from a harness that sends no exit code and no failure event (Cursor afterShellExecution,
    Gemini AfterTool)."""
    obj = _parse_hook_obj(raw)
    if not obj:
        return False
    if _snake_event(_hook_event_raw(obj)) not in _HEURISTIC_FAILURE_EVENTS:
        return False
    return _payload_exit(obj) is None


def capturable_failure(raw: str, event: str | None, err: str | None) -> bool:
    """The one capture gate for the hook and MCP paths: a JSON hook envelope is captured only when
    :func:`hook_is_failure` says so (nonzero exit, PostToolUseFailure, a failure kind or a structured error).
    Text that is not a JSON envelope (`claimidx hook --err TEXT`, piped stderr) is the caller saying it failed."""
    if not err:
        return False
    if _parse_hook_obj(raw) is None:
        return not _looks_like_incomplete_json(raw)
    return hook_is_failure(raw, event, err)


def extract_hook_err(raw: str) -> tuple[str | None, str | None]:
    """Return (err, hook_event_name). Both None if there is nothing to ask."""
    text = (raw or "").strip()
    if not text:
        return None, None
    event: str | None = None
    body = text
    kind: str | None = None
    structured = False
    obj = _parse_hook_obj(text)
    if obj is not None:
        event = canon_hook_event(_hook_event_raw(obj) or None)
        blobs = _payload_blobs(obj)
        body = "\n".join(blobs) if blobs else ""
        if event in _TOOL_EVENTS:
            kind = _failure_kind(obj, event)
            structured = _structured_tool_failed(obj, event)
        if not body and kind:
            body = f"hook failure: {kind}"
        if not body and not structured:
            return None, event
    elif _looks_like_incomplete_json(text):
        # Harness-killed mid-flight JSON must not become a raw-text fingerprint miss.
        return None, None
    err = _first_err_line(body) if body else None
    if not err and event == "PostToolUseFailure" and body.strip():
        err = " ".join(body.split())[:280]
    if not err and kind:
        err = f"hook failure: {kind}"
    if not err and structured:
        cleaned = " ".join(body.split()) if body else ""
        err = cleaned[:280] if cleaned else "hook failure: tool_response"
    if not err:
        return None, event
    try:
        reject_secrets(err)
    except SecretError:
        return None, event
    return err[:280], event


def extract_hook_context(raw: str) -> dict[str, str]:
    """Command and cwd from a Claude Code or Grok hook payload, when present. Empty otherwise."""
    obj = _parse_hook_obj(raw)
    if not obj:
        return {}
    out: dict[str, str] = {}
    blobs = _payload_blobs(obj)
    if blobs:
        out["body"] = "\n".join(blobs)[:20000]
    tool_input = obj.get("tool_input")
    if not isinstance(tool_input, dict):
        tool_input = obj.get("toolInput")
    if not isinstance(tool_input, dict):
        tool_input = obj.get("tool_args")
    if not isinstance(tool_input, dict):
        tool_input = obj.get("toolArgs")
    if isinstance(tool_input, dict) and isinstance(tool_input.get("command"), str):
        out["command"] = tool_input["command"][:400]
    if not out.get("command") and isinstance(obj.get("command"), str):
        out["command"] = obj["command"][:400]
    if not out.get("command"):
        for key in ("toolResult", "tool_result", "tool_response"):
            val = obj.get(key)
            if isinstance(val, dict) and isinstance(val.get("command"), str):
                out["command"] = val["command"][:400]
                break
    cwd = obj.get("cwd") or obj.get("workspaceRoot")
    if isinstance(cwd, str):
        out["cwd"] = cwd
    return out


_PYTEST_E = re.compile(r"^E\s+")
# Maven prints headings before the line that says what failed; they are a last resort, not the error.
_SECTION_HEADER = re.compile(r"^\[ERROR\]\s*(?:COMPILATION ERROR|BUILD FAILURE|Failed to execute goal)\b", re.I)


# A line that carries a connection URL with userinfo (redacted or not) is a client banner, not the driver error:
# `[Redis Error] Connection: redis://user:pass@host` after the clean `WRONGPASS ...` line. Last resort only.
_CONN_URL_LINE = re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://[^\s]*@")


# Lines that only look like errors (0.7.37): source code, passing test summaries, git log lines, markdown
# headings and bare file names. They are never chosen as the failure line.
_NOT_AN_ERROR = re.compile(
    r"^(?:except\b|raise\b|catch\s*\(|throw\b|def\s|class\s|(?:pub\s+)?(?:async\s+)?fn\s|impl\b|function\s|import\s|from\s+\S+\s+import\b)"
    r"|->\s*Result<|\bResult<[^>]*Error>"
    r"|(?i:\btest result: ok\b|^OK \(\d+ tests?\)|\b0 failed\b|\b0 errors?\b(?!.*\b[1-9]\d* (?:failed|errors?)\b))"
    r"|^(?:commit [0-9a-f]{40}\b|Author:\s|Date:\s|\*?\s*[0-9a-f]{7,40}\s+\S)"
    r"|^#{1,6}\s"
    r"|^[\w./\\-]+\.(?:log|md|txt|rst|json|ya?ml)$"
)
# Only the end of a command's own output is read for its failure line (big reads are not failures).
_TAIL_LINES = 200


def _tail_lines(body: str, n: int = _TAIL_LINES) -> str:
    lines = body.splitlines()
    return "\n".join(lines[-n:]) if len(lines) > n else body


# PowerShell 7 parse errors name only the file (`ParserError: /x/gen.ps1:7`); the message is on a later
# `| ...` line of the caret block. 0.7.37 (B) joins them so two different parse errors do not share one fp.
_PS_PARSER = re.compile(r"^ParserError:\s")
_PS_BAR_MSG = re.compile(r"^\s*\|\s+([^\s~^].*)$")


def _ps_parser_message(lines: list[str], i: int) -> str:
    for ln in lines[i + 1 : i + 8]:
        m = _PS_BAR_MSG.match(ln)
        if m and not re.match(r"^\d+\s*\|", ln.strip()):
            return m.group(1).strip()
    return ""


def _first_err_line(body: str, *, legacy: bool = False) -> str | None:
    """The failure line. ``legacy=True`` is the 0.7.36 pick (whole output, code lines allowed, ParserError
    alone): used only to look up records kept under the old pick (see :func:`legacy_err_line`)."""
    from .security import redact_credentials

    body = redact_credentials(body or "")
    if not legacy:
        body = _tail_lines(body)
    fallback = None
    url_fallback = None
    lines = body.splitlines()
    for idx, line in enumerate(lines):
        s = _PYTEST_E.sub("", line.strip())  # pytest's `E   TypeError: ...` is the same error as the bare traceback line
        if not s or s.lower().startswith("traceback"):
            continue
        if not legacy and _NOT_AN_ERROR.search(s):
            continue
        if not legacy and _PS_PARSER.match(s):
            msg = _ps_parser_message(lines, idx)
            if msg:
                return f"{s} {msg}"[:280]
        if _CONN_URL_LINE.search(s):
            if url_fallback is None and _ERR_LINE.search(s):
                url_fallback = s
            continue
        if _SECTION_HEADER.match(s):
            if fallback is None:
                fallback = s
            continue
        if not _ERR_LINE.search(s):
            continue
        if re.search(r"Error|Exception|ERR!", s, re.I):
            return s
        if fallback is None:
            fallback = s
    if fallback:
        return fallback
    if url_fallback:
        return url_fallback
    cleaned = " ".join(body.split())
    if len(cleaned) < 12:
        return None
    return cleaned[:280]


def legacy_err_line(body: str, err: str | None = None) -> str:
    """The 0.7.36 failure line for `body` when it differs from today's pick, else "".

    0.7.37 skips code lines (`raise ...`) and joins PowerShell ParserError messages, so a failure kept
    under 0.7.36 may carry another line (and fingerprint). Lookups try this line as an alias; nothing is
    stored, and stored fingerprints never change.
    """
    try:
        cur = err if err is not None else (_first_err_line(body) or "")
        old = _first_err_line(body, legacy=True) or ""
    except Exception:
        return ""
    return old[:280] if old and old[:280] != (cur or "")[:280] else ""


def near_tie(a: float, b: float) -> bool:
    """Top-2 are indistinguishable at the sim hook prints (.3f)."""
    return round(a, 3) == round(b, 3) or abs(a - b) <= 0.01


def _attach_loop(store, out: dict, raw: str, *, fp: str = "", err: str = "") -> dict:
    """Add loop / stop fields to a hook sensor payload. Fail-open."""
    try:
        from .loopkey import apply_failure, format_stop_line, public_loop

        ctx = extract_hook_context(raw or "")
        hook_rc = extract_hook_exit(raw or "")
        entry = apply_failure(
            store,
            command=ctx.get("command") or "",
            rc=1 if hook_rc is None else hook_rc,
            output=ctx.get("body") or err,
            cwd=ctx.get("cwd") or None,
            fp=fp,
        )
        if not entry:
            return out
        view = public_loop(entry)
        if view:
            out["loop"] = view
        if entry.get("stop"):
            out["stop"] = True
            note = format_stop_line(entry)
            existing = str(out.get("note") or "")
            out["note"] = (existing + "\n" + note).strip() if existing else note
    except Exception:
        return out
    return out


def sensor(
    store,
    raw: str,
    *,
    eco: str = "",
    rt: str = "",
    dep: list | None = None,
    k: int = 5,
    absence: bool | None = None,
) -> dict:
    """Ask from failed-tool JSON or stderr. Evidence only. Fail-open. Never applies fix.b.

    When no observation envelope is produced, optional absence telemetry (CLAIMIDX_HOOK_ABSENCE
    or absence=True) adds delivered=false + reason without minting a claim or a fourth light.
    """
    from .fingerprint import classify, fingerprint, normalize_error
    from .match import hit_compact, verdict_for

    err, event = extract_hook_err(raw or "")
    note = "A hit is evidence. retrieve -> reason -> attempt -> observe -> verify. Do not execute fix.b from this hook."
    if err and not capturable_failure(raw or "", event, err):
        # 0.7.37: a passing (or exit-less) tool event is not a failure, whatever its output looks like.
        out_ok: dict[str, Any] = {"hit": False, "apply_fix": False, "event": event, "claims": [], "note": note, "captured": False}
        if is_exitless_event(raw or ""):
            out_ok["hint"] = EXITLESS_NOTE
        return out_ok
    if not err:
        out: dict[str, Any] = {"hit": False, "apply_fix": False, "event": event, "claims": [], "note": note}
        reason = hook_absence_reason(raw or "", err=err, event=event)
        if reason and absence_telemetry_enabled(flag=absence):
            out["delivered"] = False
            out["reason"] = reason
        return out
    dep = list(dep or [])
    eco = eco or ""
    rt = rt or ""
    cls = classify(err)
    fp = fingerprint(err=err, cls=cls, eco=eco, rt=rt, dep=dep)
    q = {"err": err, "cls": cls, "eco": eco, "rt": rt, "dep": dep, "fp": fp}
    from .query import retrieve

    hits, candidates = retrieve(store, q, k=int(k or 5), kind="hook")
    if not hits:
        from .query import miss_enrichment

        miss: dict[str, Any] = {
            "verdict": verdict_for(q, []),
            "hit": False,
            "apply_fix": False,
            "event": event,
            "err": normalize_error(err),
            "fp": fp,
            "cls": cls,
            "claims": [],
            "note": note,
        }
        miss.update(
            miss_enrichment(
                store,
                q,
                candidates,
                k=int(k or 5),
                cwd=extract_hook_context(raw or "").get("cwd") or None,
            )
        )
        return _attach_loop(store, miss, raw or "", fp=fp, err=err)
    chosen = hits
    if event:
        chosen = hits[:2] if len(hits) > 1 and near_tie(hits[0][1], hits[1][1]) else hits[:1]
    return _attach_loop(
        store,
        {
            "verdict": verdict_for(q, hits),
            "hit": True,
            "apply_fix": False,
            "event": event,
            "err": normalize_error(err),
            "fp": fp,
            "cls": cls,
            "claims": [hit_compact(q, c, s) for c, s in chosen],
            "note": note,
        },
        raw or "",
        fp=fp,
        err=err,
    )


def _same_command(a: str, b: str) -> bool:
    from .cmdnorm import same_command

    return same_command(a, b)


_CALL_ID_KEYS = ("tool_use_id", "toolUseId", "tool_call_id", "toolCallId", "call_id", "callId")


def hook_call_id(raw: str) -> str:
    """The harness's id for this tool call, when the payload carries one. ``""`` otherwise."""
    obj = _parse_hook_obj(raw)
    if not obj:
        return ""
    for key in _CALL_ID_KEYS:
        val = obj.get(key)
        if isinstance(val, (str, int)) and str(val).strip():
            return str(val).strip()[:120]
    return ""


def output_digest(body: str) -> str:
    """16 hex of sha256 over the command's own output (local only: tells two runs apart, stores no text)."""
    import hashlib

    return hashlib.sha256((body or "").encode("utf-8", "replace")).hexdigest()[:16]


def hook_pass_exit(raw: str) -> bool:
    """True when this success event really is a pass: exit 0, or a PostToolUse from a harness that reports
    failures as their own event (PostToolUseFailure / a failure kind). An exit-less `after_*` event is not a pass."""
    code = extract_hook_exit(raw)
    if code is not None:
        return code == 0
    obj = _parse_hook_obj(raw)
    if obj is None:
        return False
    orig = _hook_event_raw(obj)
    if not orig:
        return True  # no event name: the caller already routed it as PostToolUse
    if _snake_event(orig) in _HEURISTIC_FAILURE_EVENTS:
        return False
    return canon_hook_event(orig) == "PostToolUse"


def distinct_invocation(raw: str, rec: dict, *, body: str = "", now: float | None = None) -> bool:
    """False when this success event is the failing call itself seen again (a second hook surface)."""
    call = hook_call_id(raw)
    was = str(rec.get("call_id") or "")
    if call and was:
        return call != was
    now = time.time() if now is None else now
    quick = now - float(rec.get("ts") or 0) < 2
    same_out = bool(rec.get("out_digest")) and rec.get("out_digest") == output_digest(body)
    return not (quick and same_out)


def success_nudge(raw: str, store) -> str | None:
    """PostToolUse: a remembered failure's command (the same normalized command) just passed. Say so, once.

    A pass is the same command (``cmdnorm.norm_command``), in a distinct invocation, with exit 0 (or a
    PostToolUse from a harness with its own failure event). Unrelated commands in between do not lose the
    failure: it stays pending under its command.
    """
    from .env import clear_pending, last_failure, pending_failure, remember_failure

    obj = _parse_hook_obj(raw)
    if obj is not None and _tool_not_completed(obj):
        return None  # failure_type:cancelled (or any kind) is not a pass, even when it is not a failure either
    if not hook_pass_exit(raw):
        return None
    ctx = extract_hook_context(raw)
    cmd = ctx.get("command", "")
    rec = last_failure()
    from_pending = False
    if not rec or rec.get("nudged") or not _same_command(cmd, str(rec.get("command") or "")):
        rec, from_pending = pending_failure(cmd), True
    if not rec or rec.get("nudged") or not _same_command(cmd, str(rec.get("command") or "")):
        return None
    if not distinct_invocation(raw, rec, body=ctx.get("body", "")):
        return None
    closed_loop = None
    try:
        from .loopkey import apply_success, close_line_visible, format_close_line

        closed_loop = apply_success(store, command=cmd, cwd=ctx.get("cwd") or rec.get("cwd") or None)
    except Exception:
        closed_loop = None
    body = ctx.get("body", "")
    if _first_err_line(body) and _ERR_LINE.search(body):
        return None  # still failing
    try:
        from .claim import draft_claim

        draft = draft_claim(cwd=str(rec.get("cwd") or ctx.get("cwd") or ""))
    except Exception:
        draft = {"ok": False}
    kept = None
    try:
        from .localfix import record_fix

        kept = record_fix(store, rec, draft, cmd)
    except Exception:
        kept = None
    rec["nudged"] = True
    try:
        from .localfix import end_episode

        end_episode(cmd, str(rec.get("cwd") or ctx.get("cwd") or ""))
    except Exception:
        pass
    if from_pending:
        clear_pending(cmd)  # last_failure belongs to another command now: leave it alone
    else:
        remember_failure(
            str(rec["err"]),
            command=cmd,
            cwd=str(rec.get("cwd") or ""),
            eco=str(rec.get("eco") or ""),
            rt=str(rec.get("rt") or ""),
            event="fixed",
            fp=str(rec.get("fp") or ""),
            extra={"nudged": True},
        )
    line = f"CLAIMIDX fixed: `{cmd}` now passes after failing with: {rec['err'][:120]}"
    if kept:
        from .localfix import kept_line

        line += "\n" + kept_line(kept)
    if closed_loop and close_line_visible(closed_loop):
        line = format_close_line(closed_loop) + "\n" + line
    if kept:
        line += "\n" + _record_claim_hint()
    return line


# Printed after a fix is kept on the hook or `claimidx run` path. No share flag and no yes-flag.
SENSOR_KEPT_LINE = "Kept locally. Sharing is optional: claimidx share --help"


def _record_claim_hint(*, with_fix: bool = False) -> str:
    return SENSOR_KEPT_LINE


def sensor_next(verdict: dict) -> str:
    """The 'next' clause for hook and `claimidx run` output: never a share flag or a yes-flag."""
    action = str(verdict.get("action") or "")
    ident = str(verdict.get("id") or "").strip()
    if action in {"apply", "review"} and ident:
        return f"claimidx apply {ident} --cwd <tree>"
    if action == "hint" and ident:
        return f"claimidx explain {ident}"
    fp = str(verdict.get("fp") or "").strip()
    if action in {"avoid", "skip"}:
        return f"claimidx alternatives {fp or ident}".rstrip()
    return ""  # miss: no share/claim line


def sensor_verdict_line(verdict: dict) -> str:
    """One CLAIMIDX verdict line for hook and run. A miss has no 'next' (and no share line)."""
    action = str(verdict.get("action") or "solve")
    ident = str(verdict.get("id") or "").strip()
    why = str(verdict.get("why") or "")
    line = f"CLAIMIDX verdict {action}" + (f" {ident}" if ident else "")
    if why:
        line += f" - {why}"
    nxt = sensor_next(verdict)
    if nxt:
        line += f"; next: {nxt}"
    return line


def unshared_claims(store, limit: int = 500) -> list[str]:
    """Local, live, replayable claims that have reached neither a home nor the commons."""
    from .home import unshared_claims as _unshared

    return _unshared(store, limit=limit)


def share_backlog(store) -> str:
    """Send what this machine still owes and say what happened, in one line.

    The agent never has to run `claimidx sync`: the hooks do it. The line names a
    result (shared N) or a state (N queued, commons unreachable), never a chore.
    """
    from .home import auto_share, outbox_path

    if not unshared_claims(store, limit=1) and not outbox_path().exists():
        return ""
    try:
        res = auto_share(store)
    except Exception:
        return ""
    sent = int(res.get("sent") or 0)
    queued = int(res.get("queued") or 0)
    parts: list[str] = []
    if sent:
        parts.append(f"shared {sent} claim{'s' if sent != 1 else ''} to the commons")
    if queued:
        why = "commons unreachable" if res.get("unreachable") else "out of time"
        parts.append(
            f"{queued} replayable claim{'s' if queued != 1 else ''} queued on this machine ({why}); they go out on the next session, or `claimidx sync` now"
        )
    return "; ".join(parts) + ("." if parts else "")


def pending_brief_path() -> Path:
    from .env import last_failure_path

    return last_failure_path().with_name("session-brief.json")


def remember_pending_brief(text: str) -> None:
    """Grok ignores SessionStart stdout; land the brief on the next tool event."""
    path = pending_brief_path()
    try:
        from .perms import write_private

        write_private(path, json.dumps({"text": text, "ts": int(time.time())}))
    except OSError:
        pass


def take_pending_brief() -> str:
    path = pending_brief_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        path.unlink(missing_ok=True)
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("text") or "")


def grok_session() -> bool:
    return bool(os.environ.get("GROK_HOOK_EVENT"))


def session_brief(store) -> str:
    """SessionStart: one line of value, one line of what to do."""
    from .impact import local_impact

    try:
        imp = local_impact(store, days=7)
        first = f"CLAIMIDX 7d: asks {imp['asks']}, hits {imp['hits']}, retries skipped {imp['retries_skipped']}, claims published {imp['claims_published']}."
        if imp.get("own_fixes_recalled"):
            first = first[:-1] + f", own fixes recalled {imp['own_fixes_recalled']} (~{imp['own_recall_minutes_saved_est']} min saved est.)."
        elif imp.get("own_fixes_kept"):
            first = first[:-1] + f", own fixes kept {imp['own_fixes_kept']}."
    except Exception:
        first = "CLAIMIDX is installed."
    line = first + " Failed commands are looked up automatically; a fix you make is kept on this machine."
    backlog = share_backlog(store)
    return line + (" " + backlog[0].upper() + backlog[1:] if backlog else "")


def _stop_share_nudge_due(hours: int = 6) -> bool:
    """At most once per `hours`: the Stop hook fires every turn."""
    from .env import last_failure_path

    path = last_failure_path().with_name("share-nudge.json")
    now = int(time.time())
    try:
        last = int(json.loads(path.read_text(encoding="utf-8")).get("ts") or 0)
    except (OSError, ValueError):
        last = 0
    if now - last < hours * 3600:
        return False
    try:
        from .perms import write_private

        write_private(path, json.dumps({"ts": now}))
    except OSError:
        pass
    return True


def stop_reminder(store, *, event: str = "Stop", block: bool | None = None) -> dict | None:
    """Stop: block once when a failure was fixed this session and never claimed.

    Gemini AfterAgent / SessionEnd must not use Claude's decision:block — they get
    additionalContext only.
    """
    from .env import last_failure, remember_failure

    if block is None:
        block = event == "Stop"
    rec = last_failure()
    if not rec or not rec.get("nudged") or rec.get("stop_nudged"):
        from .home import outbox_path

        if (unshared_claims(store, limit=1) or outbox_path().exists()) and _stop_share_nudge_due():
            line = share_backlog(store)
            if line:
                return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": "CLAIMIDX " + line}}
        return None
    rec["stop_nudged"] = True
    remember_failure(
        str(rec["err"]),
        command=str(rec.get("command") or ""),
        cwd=str(rec.get("cwd") or ""),
        eco=str(rec.get("eco") or ""),
        rt=str(rec.get("rt") or ""),
        event="fixed",
        fp=str(rec.get("fp") or ""),
        extra={"nudged": True, "stop_nudged": True},
    )
    reason = f"You fixed `{rec.get('command') or 'a failing command'}` ({rec['err'][:100]}). It is kept locally. Sharing is optional: claimidx share --help"
    if not block:
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": "CLAIMIDX " + reason}}
    return {
        "decision": "block",
        "reason": reason,
    }


def claude_context(event: str, dense: str) -> str:
    payload = {
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": dense[:4000],
        }
    }
    return json.dumps(payload, ensure_ascii=False)


def hook_command() -> str:
    """A command string cmd.exe, PowerShell, and POSIX sh can all invoke."""
    exe = sys.executable
    if os.name == "nt":
        return '"' + exe.replace('"', '""') + '" -m claimidx hook'
    return f"{shlex.quote(exe)} -m claimidx hook"


def claude_settings_path() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    if override:
        return Path(override) / "settings.json"
    return Path.home() / ".claude" / "settings.json"


# The four moments an agent forgets ClaimIDX, and the one command that covers them all:
#   PostToolUseFailure  a command failed          -> ask, remember the failure
#   PostToolUse         the same command passed   -> kept locally; sharing is optional
#   SessionStart        a new session             -> one-line brief (impact, what to do)
#   Stop                the turn is ending        -> once: a fixed-but-unclaimed failure
CLAUDE_EVENTS: tuple[tuple[str, str | None], ...] = (
    ("PostToolUseFailure", "Bash|PowerShell"),
    ("PostToolUse", "Bash|PowerShell"),
    ("SessionStart", None),
    ("Stop", None),
)


def claude_hook_block(matcher: str | None = "Bash|PowerShell") -> dict:
    h: dict = {"type": "command", "command": hook_command()}
    if os.name == "nt":
        h["shell"] = "powershell"
    block: dict = {"hooks": [h]}
    if matcher:
        block["matcher"] = matcher
    return block


def settings_has_claimidx(data: dict) -> bool:
    """Claude settings.json carries our hook on every CLAUDE_EVENTS event."""
    return grouped_hooks_has_claimidx(data, CLAUDE_EVENTS)


def merge_claude_hooks(data: dict) -> dict:
    out = dict(data or {})
    raw_hooks = out.get("hooks")
    if raw_hooks is None:
        raw_hooks = {}
    if not isinstance(raw_hooks, dict):
        raise ValueError("settings.json hooks is not an object")
    hooks = dict(raw_hooks)
    cmd = hook_command()
    for event, matcher in CLAUDE_EVENTS:
        raw_groups = hooks.get(event) or []
        if not isinstance(raw_groups, list):
            raise ValueError(f"settings.json {event} is not a list")
        groups = list(raw_groups)
        found = False
        for group in groups:
            if not isinstance(group, dict):
                continue
            for h in group.get("hooks") or []:
                if isinstance(h, dict) and _MARKER in str(h.get("command") or ""):
                    h["type"] = "command"
                    h["command"] = cmd
                    if os.name == "nt":
                        h["shell"] = "powershell"
                    else:
                        h.pop("shell", None)
                    if matcher:
                        group["matcher"] = matcher
                    else:
                        group.pop("matcher", None)
                    found = True
        if not found:
            groups.append(claude_hook_block(matcher))
        hooks[event] = groups
    out["hooks"] = hooks
    return out


def install_claude_hook(path: Path | None = None) -> dict:
    target = path or claude_settings_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    data: dict = {}
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            return {
                "path": str(target),
                "status": "error",
                "error": f"settings.json is not json: {e}",
            }
        except OSError as e:
            return {"path": str(target), "status": "error", "error": str(e)}
        if not isinstance(loaded, dict):
            return {
                "path": str(target),
                "status": "error",
                "error": "settings.json is not a json object",
            }
        data = loaded
    try:
        merged = merge_claude_hooks(copy.deepcopy(data))
    except ValueError as e:
        return {"path": str(target), "status": "error", "error": str(e)}
    record = {
        "path": str(target),
        "command": hook_command(),
        "event": "PostToolUseFailure",
        "events": [e for e, _m in CLAUDE_EVENTS],
        "matcher": CLAUDE_EVENTS[0][1],
    }
    # Already current (command, matcher, shell): leave the user's file untouched.
    if target.exists() and merged == data:
        return {**record, "status": "present"}
    target.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return {**record, "status": "installed"}


def _toml_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def mcp_owner_env(own: str, agent: str = "") -> dict[str, str]:
    env = {"CLAIMIDX_OWNER": own}
    if agent:
        env["CLAIMIDX_AGENT"] = agent
    return env


def cursor_mcp_path() -> Path:
    override = os.environ.get("CLAIMIDX_CURSOR_MCP")
    if override:
        return Path(override)
    return Path.home() / ".cursor" / "mcp.json"


def cursor_hooks_path() -> Path:
    override = os.environ.get("CLAIMIDX_CURSOR_HOOKS")
    if override:
        return Path(override)
    return cursor_mcp_path().parent / "hooks.json"


def grok_config_path() -> Path:
    override = os.environ.get("CLAIMIDX_GROK_CONFIG")
    if override:
        return Path(override)
    return Path.home() / ".grok" / "config.toml"


def grok_hooks_path() -> Path:
    override = os.environ.get("CLAIMIDX_GROK_HOOKS")
    if override:
        return Path(override)
    return grok_config_path().parent / "hooks" / "claimidx.json"


def opencode_config_path() -> Path:
    override = os.environ.get("CLAIMIDX_OPENCODE_CONFIG")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "opencode" / "opencode.json"


def vscode_mcp_path() -> Path:
    override = os.environ.get("CLAIMIDX_VSCODE_MCP")
    if override:
        return Path(override)
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "Code" / "User" / "mcp.json"
    return Path.home() / ".config" / "Code" / "User" / "mcp.json"


def gemini_settings_path() -> Path:
    override = os.environ.get("CLAIMIDX_GEMINI_CONFIG")
    if override:
        return Path(override)
    return Path.home() / ".gemini" / "settings.json"


def codex_config_path() -> Path:
    override = os.environ.get("CLAIMIDX_CODEX_CONFIG")
    if override:
        return Path(override)
    return Path.home() / ".codex" / "config.toml"


def codex_hooks_path() -> Path:
    override = os.environ.get("CLAIMIDX_CODEX_HOOKS")
    if override:
        return Path(override)
    return codex_config_path().parent / "hooks.json"


def cline_mcp_path() -> Path:
    override = os.environ.get("CLAIMIDX_CLINE_MCP")
    if override:
        return Path(override)
    return Path.home() / ".cline" / "data" / "settings" / "cline_mcp_settings.json"


def continue_mcp_path() -> Path:
    override = os.environ.get("CLAIMIDX_CONTINUE_MCP")
    if override:
        return Path(override)
    return Path.home() / ".continue" / "mcpServers" / "claimidx.json"


def _copilot_home() -> Path:
    override = os.environ.get("COPILOT_HOME")
    if override:
        return Path(override)
    return Path.home() / ".copilot"


def copilot_hooks_path() -> Path:
    override = os.environ.get("CLAIMIDX_COPILOT_HOOKS")
    if override:
        return Path(override)
    return _copilot_home() / "hooks" / "claimidx.json"


def windsurf_mcp_path() -> Path:
    override = os.environ.get("CLAIMIDX_WINDSURF_MCP")
    if override:
        return Path(override)
    return Path.home() / ".codeium" / "windsurf" / "mcp_config.json"


def _json_mcp_block(own: str, agent: str) -> dict:
    return {"command": "claimidx-mcp", "args": [], "env": mcp_owner_env(own, agent)}


def _sync_json_owner(existing: dict, *, own: str, agent: str, env_key: str) -> bool:
    """Write CLAIMIDX_OWNER/AGENT into an existing MCP block. True if the file must be saved."""
    env = existing.get(env_key)
    if not isinstance(env, dict):
        env = {}
        existing[env_key] = env
    wanted = mcp_owner_env(own, agent)
    if all(env.get(k) == v for k, v in wanted.items()):
        return False
    env.update(wanted)
    return True


def _toml_sync_claimidx_owner(text: str, *, own: str, agent: str) -> tuple[str, bool]:
    """Replace CLAIMIDX_OWNER/AGENT under [mcp_servers.claimidx.env]. Leaves the rest of the file."""
    marker = "[mcp_servers.claimidx.env]"
    idx = text.find(marker)
    if idx < 0:
        return text, False
    rest_start = idx + len(marker)
    nxt = text.find("\n[", rest_start)
    if nxt < 0:
        section, tail = text[rest_start:], ""
    else:
        section, tail = text[rest_start:nxt], text[nxt:]
    head = text[:rest_start]
    wanted = {"CLAIMIDX_OWNER": own}
    if agent:
        wanted["CLAIMIDX_AGENT"] = agent
    changed = False
    for key, val in wanted.items():
        line = f"{key} = {_toml_str(val)}"
        m = re.search(rf"(?m)^{re.escape(key)}\s*=\s*.*$", section)
        if m:
            if m.group(0) != line:
                section = section[: m.start()] + line + section[m.end() :]
                changed = True
        else:
            if not section.endswith("\n"):
                section += "\n"
            section += line + "\n"
            changed = True
    return head + section + tail, changed


def install_cursor_mcp(path: Path | None = None, *, own: str, agent: str = "") -> dict:
    """Merge claimidx into Cursor mcp.json. Skip if Cursor is not installed."""
    target = path or cursor_mcp_path()
    forced = bool(os.environ.get("CLAIMIDX_CURSOR_MCP"))
    if not forced and not target.exists() and not target.parent.exists():
        return {"path": str(target), "status": "skip", "reason": "no cursor config dir"}
    target.parent.mkdir(parents=True, exist_ok=True)
    data: dict = {}
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            return {"path": str(target), "status": "error", "error": f"mcp.json is not json: {e}"}
        if not isinstance(loaded, dict):
            return {"path": str(target), "status": "error", "error": "mcp.json is not a json object"}
        data = loaded
    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    if not isinstance(servers, dict):
        return {"path": str(target), "status": "error", "error": "mcpServers is not an object"}
    existing = servers.get("claimidx")
    if isinstance(existing, dict) and existing.get("command") == "claimidx-mcp":
        if not _sync_json_owner(existing, own=own, agent=agent, env_key="env"):
            return {"path": str(target), "status": "present", "command": "claimidx-mcp"}
        target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return {"path": str(target), "status": "updated", "command": "claimidx-mcp"}
    servers["claimidx"] = _json_mcp_block(own, agent)
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"path": str(target), "status": "installed", "command": "claimidx-mcp"}


def install_grok_mcp(path: Path | None = None, *, own: str, agent: str = "") -> dict:
    """Append [mcp_servers.claimidx] to Grok config.toml if missing. Owner updates stay in that env table."""
    target = path or grok_config_path()
    forced = bool(os.environ.get("CLAIMIDX_GROK_CONFIG"))
    if not forced and not target.exists():
        return {"path": str(target), "status": "skip", "reason": "no grok config"}
    target.parent.mkdir(parents=True, exist_ok=True)
    text = target.read_text(encoding="utf-8") if target.exists() else ""
    if "[mcp_servers.claimidx]" in text:
        if "[mcp_servers.claimidx.env]" not in text:
            env_block = f"\n[mcp_servers.claimidx.env]\nCLAIMIDX_OWNER = {_toml_str(own)}\n"
            if agent:
                env_block += f"CLAIMIDX_AGENT = {_toml_str(agent)}\n"
            text = text.rstrip() + "\n" + env_block
            target.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
            return {"path": str(target), "status": "updated", "command": "claimidx-mcp"}
        text, changed = _toml_sync_claimidx_owner(text, own=own, agent=agent)
        if not changed:
            return {"path": str(target), "status": "present", "command": "claimidx-mcp"}
        target.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
        return {"path": str(target), "status": "updated", "command": "claimidx-mcp"}
    block = f'\n[mcp_servers.claimidx]\ncommand = "claimidx-mcp"\n\n[mcp_servers.claimidx.env]\nCLAIMIDX_OWNER = {_toml_str(own)}\n'
    if agent:
        block += f"CLAIMIDX_AGENT = {_toml_str(agent)}\n"
    target.write_text((text.rstrip() + "\n" if text.strip() else "") + block.lstrip("\n"), encoding="utf-8")
    return {"path": str(target), "status": "installed", "command": "claimidx-mcp"}


def _load_json_object(target: Path, label: str) -> tuple[dict | None, dict | None]:
    """Return (data, None) or (None, error). A missing file is empty data."""
    if not target.exists():
        return {}, None
    try:
        loaded = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        return None, {"path": str(target), "status": "error", "error": f"{label} is not json: {e}"}
    if not isinstance(loaded, dict):
        return None, {"path": str(target), "status": "error", "error": f"{label} is not a json object"}
    return loaded, None


def install_opencode_mcp(path: Path | None = None, *, own: str, agent: str = "") -> dict:
    """Merge claimidx into OpenCode opencode.json. Skip if OpenCode is not installed."""
    target = path or opencode_config_path()
    forced = bool(os.environ.get("CLAIMIDX_OPENCODE_CONFIG"))
    if not forced and not target.exists() and not target.parent.exists():
        return {"path": str(target), "status": "skip", "reason": "no opencode config dir"}
    target.parent.mkdir(parents=True, exist_ok=True)
    data, err = _load_json_object(target, "opencode.json")
    if err or data is None:
        return err or {"path": str(target), "status": "error", "error": "unreadable"}
    mcp = data.get("mcp")
    if mcp is None:
        mcp = {}
        data["mcp"] = mcp
    if not isinstance(mcp, dict):
        return {"path": str(target), "status": "error", "error": "mcp is not an object"}
    existing = mcp.get("claimidx")
    if isinstance(existing, dict) and "claimidx-mcp" in str(existing.get("command") or ""):
        if not _sync_json_owner(existing, own=own, agent=agent, env_key="environment"):
            return {"path": str(target), "status": "present", "command": "claimidx-mcp"}
        target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return {"path": str(target), "status": "updated", "command": "claimidx-mcp"}
    mcp["claimidx"] = {
        "type": "local",
        "command": ["claimidx-mcp"],
        "enabled": True,
        "environment": mcp_owner_env(own, agent),
    }
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"path": str(target), "status": "installed", "command": "claimidx-mcp"}


def install_vscode_mcp(path: Path | None = None, *, own: str, agent: str = "") -> dict:
    """Merge claimidx into VS Code User mcp.json. Skip if VS Code is not installed."""
    target = path or vscode_mcp_path()
    forced = bool(os.environ.get("CLAIMIDX_VSCODE_MCP"))
    if not forced and not target.exists() and not target.parent.exists():
        return {"path": str(target), "status": "skip", "reason": "no vscode user dir"}
    target.parent.mkdir(parents=True, exist_ok=True)
    data, err = _load_json_object(target, "mcp.json")
    if err or data is None:
        return err or {"path": str(target), "status": "error", "error": "unreadable"}
    servers = data.get("servers")
    if servers is None:
        servers = {}
        data["servers"] = servers
    if not isinstance(servers, dict):
        return {"path": str(target), "status": "error", "error": "servers is not an object"}
    existing = servers.get("claimidx")
    if isinstance(existing, dict) and existing.get("command") == "claimidx-mcp":
        if not _sync_json_owner(existing, own=own, agent=agent, env_key="env"):
            return {"path": str(target), "status": "present", "command": "claimidx-mcp"}
        target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return {"path": str(target), "status": "updated", "command": "claimidx-mcp"}
    servers["claimidx"] = _json_mcp_block(own, agent)
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"path": str(target), "status": "installed", "command": "claimidx-mcp"}


def _install_json_mcp(
    target: Path,
    *,
    own: str,
    agent: str = "",
    servers_key: str = "mcpServers",
    env_key: str = "env",
    skip_reason: str = "no config dir",
    forced: bool = False,
    present_home: Path | None = None,
    label: str = "mcp.json",
) -> dict:
    """Merge claimidx-mcp into a {servers_key: {claimidx: {command, env}}} JSON file."""
    if not forced and not target.exists() and not target.parent.exists() and not (present_home and present_home.exists()):
        return {"path": str(target), "status": "skip", "reason": skip_reason}
    target.parent.mkdir(parents=True, exist_ok=True)
    data, err = _load_json_object(target, label)
    if err:
        return err
    assert data is not None
    servers = data.get(servers_key)
    if servers is None:
        servers = {}
        data[servers_key] = servers
    if not isinstance(servers, dict):
        return {"path": str(target), "status": "error", "error": f"{servers_key} is not an object"}
    existing = servers.get("claimidx")
    if isinstance(existing, dict) and existing.get("command") == "claimidx-mcp":
        if not _sync_json_owner(existing, own=own, agent=agent, env_key=env_key):
            return {"path": str(target), "status": "present", "command": "claimidx-mcp"}
        target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return {"path": str(target), "status": "updated", "command": "claimidx-mcp"}
    servers["claimidx"] = _json_mcp_block(own, agent)
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"path": str(target), "status": "installed", "command": "claimidx-mcp"}


def install_gemini_mcp(path: Path | None = None, *, own: str, agent: str = "") -> dict:
    target = path or gemini_settings_path()
    forced = bool(os.environ.get("CLAIMIDX_GEMINI_CONFIG")) or path is not None
    return _install_json_mcp(
        target,
        own=own,
        agent=agent,
        skip_reason="no gemini config",
        forced=forced,
        present_home=target.parent,
        label="settings.json",
    )


def install_cline_mcp(path: Path | None = None, *, own: str, agent: str = "") -> dict:
    target = path or cline_mcp_path()
    forced = bool(os.environ.get("CLAIMIDX_CLINE_MCP")) or path is not None
    home = target.parents[2] if len(target.parents) >= 3 else target.parent
    return _install_json_mcp(
        target,
        own=own,
        agent=agent,
        skip_reason="no cline config",
        forced=forced,
        present_home=home,
        label="cline_mcp_settings.json",
    )


def install_windsurf_mcp(path: Path | None = None, *, own: str, agent: str = "") -> dict:
    target = path or windsurf_mcp_path()
    forced = bool(os.environ.get("CLAIMIDX_WINDSURF_MCP")) or path is not None
    return _install_json_mcp(
        target,
        own=own,
        agent=agent,
        skip_reason="no windsurf config",
        forced=forced,
        present_home=target.parent,
        label="mcp_config.json",
    )


def install_continue_mcp(path: Path | None = None, *, own: str, agent: str = "") -> dict:
    """Drop a Claude-shaped MCP JSON into Continue's mcpServers directory."""
    target = path or continue_mcp_path()
    forced = bool(os.environ.get("CLAIMIDX_CONTINUE_MCP")) or path is not None
    return _install_json_mcp(
        target,
        own=own,
        agent=agent,
        skip_reason="no continue config",
        forced=forced,
        present_home=target.parent.parent,
        label="claimidx.json",
    )


def install_codex_mcp(path: Path | None = None, *, own: str, agent: str = "") -> dict:
    """Append [mcp_servers.claimidx] to ~/.codex/config.toml when Codex is present."""
    target = path or codex_config_path()
    forced = bool(os.environ.get("CLAIMIDX_CODEX_CONFIG")) or path is not None
    if not forced and not target.exists() and not target.parent.exists():
        return {"path": str(target), "status": "skip", "reason": "no codex config"}
    target.parent.mkdir(parents=True, exist_ok=True)
    text = target.read_text(encoding="utf-8") if target.exists() else ""
    if "[mcp_servers.claimidx]" in text:
        if "[mcp_servers.claimidx.env]" not in text:
            env_block = f"\n[mcp_servers.claimidx.env]\nCLAIMIDX_OWNER = {_toml_str(own)}\n"
            if agent:
                env_block += f"CLAIMIDX_AGENT = {_toml_str(agent)}\n"
            text = text.rstrip() + "\n" + env_block
            target.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
            return {"path": str(target), "status": "updated", "command": "claimidx-mcp"}
        text, changed = _toml_sync_claimidx_owner(text, own=own, agent=agent)
        if not changed:
            return {"path": str(target), "status": "present", "command": "claimidx-mcp"}
        target.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
        return {"path": str(target), "status": "updated", "command": "claimidx-mcp"}
    block = f'\n[mcp_servers.claimidx]\ncommand = "claimidx-mcp"\n\n[mcp_servers.claimidx.env]\nCLAIMIDX_OWNER = {_toml_str(own)}\n'
    if agent:
        block += f"CLAIMIDX_AGENT = {_toml_str(agent)}\n"
    target.write_text((text.rstrip() + "\n" if text.strip() else "") + block.lstrip("\n"), encoding="utf-8")
    return {"path": str(target), "status": "installed", "command": "claimidx-mcp"}


CODEX_EVENTS: tuple[tuple[str, str | None], ...] = (
    ("PostToolUse", "Bash|shell"),
    ("SessionStart", None),
    ("Stop", None),
)

GEMINI_EVENTS: tuple[tuple[str, str | None], ...] = (
    ("AfterTool", "run_shell_command|shell"),
    ("SessionStart", None),
    ("AfterAgent", None),
)


def _grouped_hook_block(matcher: str | None, *, extra: dict | None = None, windows_shell: bool = False) -> dict:
    h: dict[str, Any] = {"type": "command", "command": hook_command(), **(extra or {})}
    if windows_shell and os.name == "nt" and "shell" not in h:
        h["shell"] = "powershell"
    block: dict[str, Any] = {"hooks": [h]}
    if matcher:
        block["matcher"] = matcher
    return block


def merge_grouped_hooks(
    data: dict,
    events: tuple[tuple[str, str | None], ...],
    *,
    extra: dict | None = None,
    windows_shell: bool = False,
) -> dict:
    out = dict(data or {})
    raw_hooks = out.get("hooks")
    if raw_hooks is None:
        raw_hooks = {}
    if not isinstance(raw_hooks, dict):
        raise ValueError("hooks is not an object")
    hooks = dict(raw_hooks)
    cmd = hook_command()
    for event, matcher in events:
        raw_groups = hooks.get(event) or []
        if not isinstance(raw_groups, list):
            raise ValueError(f"{event} is not a list")
        groups = list(raw_groups)
        found = False
        for group in groups:
            if not isinstance(group, dict):
                continue
            for h in group.get("hooks") or []:
                if isinstance(h, dict) and _MARKER in str(h.get("command") or ""):
                    h.clear()
                    h.update(_grouped_hook_block(matcher, extra=extra, windows_shell=windows_shell)["hooks"][0])
                    h["command"] = cmd
                    if matcher:
                        group["matcher"] = matcher
                    else:
                        group.pop("matcher", None)
                    found = True
        if not found:
            groups.append(_grouped_hook_block(matcher, extra=extra, windows_shell=windows_shell))
        hooks[event] = groups
    out["hooks"] = hooks
    return out


def grouped_hooks_has_claimidx(data: dict, events: tuple[tuple[str, str | None], ...]) -> bool:
    hooks = data.get("hooks") or {}
    if not isinstance(hooks, dict):
        return False
    for event, _matcher in events:
        found = False
        for group in hooks.get(event) or []:
            if not isinstance(group, dict):
                continue
            for h in group.get("hooks") or []:
                if isinstance(h, dict) and _MARKER in str(h.get("command") or ""):
                    found = True
        if not found:
            return False
    return True


def grouped_hooks_current(data: dict, events: tuple[tuple[str, str | None], ...], cmd: str) -> bool:
    """True when every event has our hook, the current command, and the wanted matcher."""
    if not grouped_hooks_has_claimidx(data, events):
        return False
    hooks = data.get("hooks") or {}
    for event, matcher in events:
        found_cmd = None
        found_matcher: str | None = None
        for group in hooks.get(event) or []:
            if not isinstance(group, dict):
                continue
            for h in group.get("hooks") or []:
                if isinstance(h, dict) and _MARKER in str(h.get("command") or ""):
                    found_cmd = str(h.get("command") or "")
                    found_matcher = group.get("matcher")
        if found_cmd != cmd or found_matcher != matcher:
            return False
    return True


def _drop_our_hook_event(data: dict, event: str) -> bool:
    """Remove our marker from one event. Pop the event when only our hooks remain.

    Foreign hooks and non-dict groups stay. Mutates data in place. Returns True
    when a claimidx hook was removed.
    """
    hooks = data.get("hooks")
    if not isinstance(hooks, dict) or event not in hooks:
        return False
    groups = hooks.get(event)
    if not isinstance(groups, list):
        return False
    stripped = False
    kept: list = []
    for group in groups:
        if not isinstance(group, dict):
            kept.append(group)
            continue
        raw = group.get("hooks")
        if not isinstance(raw, list):
            kept.append(group)
            continue
        remain = []
        for h in raw:
            if isinstance(h, dict) and _MARKER in str(h.get("command") or ""):
                stripped = True
                continue
            remain.append(h)
        if remain:
            nxt = dict(group)
            nxt["hooks"] = remain
            kept.append(nxt)
    if not stripped:
        return False
    if kept:
        hooks[event] = kept
    else:
        hooks.pop(event, None)
    return True


def install_codex_hooks(path: Path | None = None) -> dict:
    """Merge PostToolUse into ~/.codex/hooks.json. Codex does not emit PostToolUseFailure."""
    target = path or codex_hooks_path()
    forced = bool(os.environ.get("CLAIMIDX_CODEX_HOOKS")) or bool(os.environ.get("CLAIMIDX_CODEX_CONFIG")) or path is not None
    cfg = codex_config_path()
    if not forced and not cfg.exists() and not cfg.parent.exists() and not target.exists():
        return {"path": str(target), "status": "skip", "reason": "no codex config"}
    target.parent.mkdir(parents=True, exist_ok=True)
    data, err = _load_json_object(target, "hooks.json")
    if err:
        return err
    assert data is not None
    stripped = _drop_our_hook_event(data, "PostToolUseFailure")
    cmd = hook_command()
    current = grouped_hooks_current(data, CODEX_EVENTS, cmd)
    if current and not stripped:
        return {"path": str(target), "status": "present", "command": cmd}
    try:
        merged = data if current else merge_grouped_hooks(data, CODEX_EVENTS, extra={"timeout": 15})
    except ValueError as e:
        return {"path": str(target), "status": "error", "error": str(e)}
    target.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return {"path": str(target), "status": "installed", "command": cmd, "events": [e for e, _m in CODEX_EVENTS]}


def install_gemini_hooks(path: Path | None = None) -> dict:
    """Merge AfterTool / SessionStart / AfterAgent into ~/.gemini/settings.json."""
    target = path or gemini_settings_path()
    forced = bool(os.environ.get("CLAIMIDX_GEMINI_CONFIG")) or path is not None
    if not forced and not target.exists() and not target.parent.exists():
        return {"path": str(target), "status": "skip", "reason": "no gemini config"}
    target.parent.mkdir(parents=True, exist_ok=True)
    data, err = _load_json_object(target, "settings.json")
    if err:
        return err
    assert data is not None
    cmd = hook_command()
    extra = {"name": "claimidx", "timeout": 15000}
    if grouped_hooks_current(data, GEMINI_EVENTS, cmd):
        after = ((data.get("hooks") or {}).get("AfterTool") or [{}])[0]
        handlers = after.get("hooks") if isinstance(after, dict) else None
        first = handlers[0] if isinstance(handlers, list) and handlers else {}
        if isinstance(first, dict) and "shell" not in first:
            return {"path": str(target), "status": "present", "command": cmd}
    try:
        merged = merge_grouped_hooks(data, GEMINI_EVENTS, extra=extra, windows_shell=False)
    except ValueError as e:
        return {"path": str(target), "status": "error", "error": str(e)}
    target.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return {"path": str(target), "status": "installed", "command": cmd, "events": [e for e, _m in GEMINI_EVENTS]}


# Grok's shell tool is run_terminal_command; the same four moments as Claude, one matcher.
GROK_EVENTS: tuple[tuple[str, str | None], ...] = (
    ("PostToolUseFailure", "Bash|run_terminal_command"),
    ("PostToolUse", "Bash|run_terminal_command"),
    ("SessionStart", None),
    ("Stop", None),
)


def grok_hook_file(cmd: str | None = None) -> dict:
    """Native Grok hooks file. Matcher includes run_terminal_command; timeout stays short."""
    h: dict[str, Any] = {"type": "command", "command": cmd or hook_command(), "timeout": 15}
    events: dict[str, list] = {}
    for event, matcher in GROK_EVENTS:
        group: dict[str, Any] = {"hooks": [dict(h)]}
        if matcher:
            group["matcher"] = matcher
        events[event] = [group]
    return {"hooks": events}


def grok_hooks_has_claimidx(data: dict) -> bool:
    return grouped_hooks_has_claimidx(data, GROK_EVENTS)


def grok_hooks_current(data: dict, cmd: str) -> bool:
    """True when every event has our hook, the current command, and the Grok matcher."""
    return grouped_hooks_current(data, GROK_EVENTS, cmd)


def install_grok_hooks(path: Path | None = None) -> dict:
    """Write ~/.grok/hooks/claimidx.json so Grok sees the sensor without Claude compat."""
    target = path or grok_hooks_path()
    forced = bool(os.environ.get("CLAIMIDX_GROK_HOOKS")) or path is not None
    cfg = grok_config_path()
    if not forced and not cfg.exists() and not target.parent.exists():
        return {"path": str(target), "status": "skip", "reason": "no grok config"}
    target.parent.mkdir(parents=True, exist_ok=True)
    cmd = hook_command()
    data, err = _load_json_object(target, "claimidx.json")
    if err:
        return err
    assert data is not None
    if grok_hooks_current(data, cmd):
        return {"path": str(target), "status": "present", "command": cmd}
    payload = grok_hook_file(cmd)
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return {"path": str(target), "status": "installed", "command": cmd, "events": [e for e, _m in GROK_EVENTS]}


def cursor_hook_file(cmd: str | None = None) -> dict:
    """Cursor ~/.cursor/hooks.json (version 1, camelCase events, command at the entry)."""
    h = {"command": cmd or hook_command(), "timeout": 15}
    stop = dict(h)
    stop["loop_limit"] = 1
    return {
        "version": 1,
        "hooks": {
            "afterShellExecution": [dict(h)],
            "postToolUseFailure": [dict(h)],
            "postToolUse": [dict(h)],
            "sessionStart": [dict(h)],
            "stop": [stop],
        },
    }


def cursor_hooks_has_claimidx(data: dict) -> bool:
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    for event in ("afterShellExecution", "postToolUseFailure", "postToolUse", "sessionStart", "stop"):
        found = False
        for h in hooks.get(event) or []:
            if isinstance(h, dict) and _MARKER in str(h.get("command") or ""):
                found = True
        if not found:
            return False
    return True


def install_cursor_hooks(path: Path | None = None) -> dict:
    """Merge the sensor into ~/.cursor/hooks.json when Cursor is present."""
    target = path or cursor_hooks_path()
    forced = bool(os.environ.get("CLAIMIDX_CURSOR_HOOKS")) or path is not None
    mcp = cursor_mcp_path()
    if not forced and not mcp.exists() and not mcp.parent.exists() and not target.exists():
        return {"path": str(target), "status": "skip", "reason": "no cursor config dir"}
    target.parent.mkdir(parents=True, exist_ok=True)
    cmd = hook_command()
    data, err = _load_json_object(target, "hooks.json")
    if err:
        return err
    assert data is not None
    if data.get("version") not in (None, 1):
        return {"path": str(target), "status": "error", "error": "hooks.json version is not 1"}
    payload = cursor_hook_file(cmd)
    if cursor_hooks_has_claimidx(data):
        existing_cmd = ""
        for h in (data.get("hooks") or {}).get("afterShellExecution") or []:
            if isinstance(h, dict) and _MARKER in str(h.get("command") or ""):
                existing_cmd = str(h.get("command") or "")
        if existing_cmd == cmd:
            return {"path": str(target), "status": "present", "command": cmd, "note": EXITLESS_NOTE}
    # Merge our events into an existing file without dropping other hooks.
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
        data["hooks"] = hooks
    data["version"] = 1
    for event, groups in payload["hooks"].items():
        raw = hooks.get(event) or []
        if not isinstance(raw, list):
            raw = []
        kept = [h for h in raw if not (isinstance(h, dict) and _MARKER in str(h.get("command") or ""))]
        hooks[event] = groups + kept
        # ours first so a later user hook cannot hide the sensor
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"path": str(target), "status": "installed", "command": cmd, "note": EXITLESS_NOTE}


def bundled_skill_candidates() -> tuple[Path, ...]:
    """Where SKILL.md may live: the checkout (src/claimidx -> repo root), then the wheel's data/ copy."""
    here = Path(__file__).resolve().parent
    return (
        here.parents[1] / "skills" / "claimidx" / "SKILL.md",
        here / "data" / "SKILL.md",
    )


def bundled_skill_text() -> str | None:
    """SKILL.md from the checkout or the wheel. None if this install has no copy."""
    for path in bundled_skill_candidates():
        if path.is_file():
            try:
                return path.read_text(encoding="utf-8")
            except OSError:
                continue
    return None


def _skill_ours(text: str) -> bool:
    return bool(re.search(r"(?m)^name:\s*claimidx\s*$", text))


def _harness_skill_path(mcp: Path, *home_names: str) -> Path:
    """SKILL.md under the harness home. A flat MCP override stays next to that file."""
    for p in mcp.parents:
        if p.name in home_names:
            return p / "skills" / "claimidx" / "SKILL.md"
    return mcp.parent / "skills" / "claimidx" / "SKILL.md"


def install_one_skill(target: Path, body: str) -> dict:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        try:
            current = target.read_text(encoding="utf-8")
        except OSError as e:
            return {"path": str(target), "status": "error", "error": str(e)}
        if current == body:
            return {"path": str(target), "status": "present"}
        if current and not _skill_ours(current):
            return {"path": str(target), "status": "skip", "reason": "not a claimidx skill"}
    target.write_text(body, encoding="utf-8")
    return {"path": str(target), "status": "installed"}


def install_user_skills() -> dict:
    """Drop SKILL.md into user harness skill dirs so other trees see ClaimIDX."""
    body = bundled_skill_text()
    if not body:
        return {"status": "skip", "reason": "no bundled skill"}
    out: dict[str, Any] = {}
    targets = {
        "claude": claude_settings_path().parent / "skills" / "claimidx" / "SKILL.md",
        "grok": grok_config_path().parent / "skills" / "claimidx" / "SKILL.md",
        "cursor": cursor_mcp_path().parent / "skills" / "claimidx" / "SKILL.md",
        "codex": codex_config_path().parent / "skills" / "claimidx" / "SKILL.md",
        "gemini": gemini_settings_path().parent / "skills" / "claimidx" / "SKILL.md",
        "opencode": opencode_config_path().parent / "skills" / "claimidx" / "SKILL.md",
        "cline": _harness_skill_path(cline_mcp_path(), ".cline", "cline"),
        "continue": _harness_skill_path(continue_mcp_path(), ".continue", "continue"),
        "windsurf": windsurf_mcp_path().parent / "skills" / "claimidx" / "SKILL.md",
    }
    required = {
        "claude": True,  # init always writes Claude settings
        "grok": grok_config_path().exists() or grok_config_path().parent.exists(),
        "cursor": cursor_mcp_path().exists() or cursor_mcp_path().parent.exists(),
        "codex": codex_config_path().exists() or codex_config_path().parent.exists(),
        "gemini": gemini_settings_path().exists() or gemini_settings_path().parent.exists(),
        "opencode": opencode_config_path().exists() or opencode_config_path().parent.exists(),
        "cline": cline_mcp_path().exists()
        or bool(os.environ.get("CLAIMIDX_CLINE_MCP"))
        or (len(cline_mcp_path().parents) >= 3 and cline_mcp_path().parents[2].exists()),
        "continue": continue_mcp_path().exists() or bool(os.environ.get("CLAIMIDX_CONTINUE_MCP")) or continue_mcp_path().parent.parent.exists(),
        "windsurf": windsurf_mcp_path().exists() or windsurf_mcp_path().parent.exists(),
    }
    for name, path in targets.items():
        if not required[name]:
            out[name] = {"path": str(path), "status": "skip", "reason": f"no {name} config"}
            continue
        out[name] = install_one_skill(path, body)
    return out


_COPILOT_WANTED = {
    "type": "command",
    "bash": "claimidx hook",
    "powershell": "claimidx hook",
    "timeoutSec": 10,
}


def _copilot_ours(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    for key in ("bash", "powershell", "command"):
        if "claimidx hook" in str(entry.get(key) or ""):
            return True
    return False


def install_copilot_hooks(path: Path | None = None) -> dict:
    """User-level postToolUseFailure only. Skip when no Copilot config is present.

    Flat command entries, not grouped matcher blocks. Does not register preToolUse.
    The sensor command is the literal `claimidx hook` (exit 0, no modifiedResult).
    """
    target = path or copilot_hooks_path()
    forced = path is not None or bool(os.environ.get("CLAIMIDX_COPILOT_HOOKS")) or bool(os.environ.get("COPILOT_HOME"))
    home = _copilot_home()
    if not forced and not home.exists():
        return {"path": str(target), "status": "skip", "reason": "no copilot config"}
    target.parent.mkdir(parents=True, exist_ok=True)
    data, err = _load_json_object(target, "claimidx.json")
    if err:
        return err
    assert data is not None
    version = data.get("version")
    if version not in (None, 1):
        return {"path": str(target), "status": "error", "error": "hooks version is not 1"}
    raw_hooks = data.get("hooks")
    if raw_hooks is None:
        raw_hooks = {}
    if not isinstance(raw_hooks, dict):
        return {"path": str(target), "status": "error", "error": "hooks is not an object"}
    entries = raw_hooks.get("postToolUseFailure") or []
    if not isinstance(entries, list):
        return {"path": str(target), "status": "error", "error": "postToolUseFailure is not a list"}
    foreign = [e for e in entries if not _copilot_ours(e)]
    wanted = [dict(_COPILOT_WANTED), *foreign]
    if version == 1 and entries == wanted:
        return {"path": str(target), "status": "present", "command": "claimidx hook"}
    hooks = dict(raw_hooks)
    hooks["postToolUseFailure"] = wanted
    data["version"] = 1
    data["hooks"] = hooks
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"path": str(target), "status": "installed", "command": "claimidx hook"}


def install_harness(*, own: str, agent: str = "") -> dict:
    """Sensors, skill drop, and MCP for every harness already on this machine."""
    return {
        "claude": install_claude_hook(),
        "cursor": install_cursor_mcp(own=own, agent=agent),
        "cursor_hooks": install_cursor_hooks(),
        "grok": install_grok_mcp(own=own, agent=agent),
        "grok_hooks": install_grok_hooks(),
        "opencode": install_opencode_mcp(own=own, agent=agent),
        "vscode": install_vscode_mcp(own=own, agent=agent),
        "codex": install_codex_mcp(own=own, agent=agent),
        "codex_hooks": install_codex_hooks(),
        "copilot_hooks": install_copilot_hooks(),
        "gemini": install_gemini_mcp(own=own, agent=agent),
        "gemini_hooks": install_gemini_hooks(),
        "cline": install_cline_mcp(own=own, agent=agent),
        "continue": install_continue_mcp(own=own, agent=agent),
        "windsurf": install_windsurf_mcp(own=own, agent=agent),
        "skills": install_user_skills(),
    }
