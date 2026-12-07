"""Command normalization for "the same command passed" (local fix memory only).

Never hashed into a fingerprint, a loop key or anything stored in a claim or synced: it only decides whether a
later passing command is the one that failed. Two spellings are the same command when they run the same thing:

1. Leading/trailing whitespace and a ``claimidx run --`` wrapper are dropped.
2. The command is split shell-style (POSIX rules, or Windows rules when it looks like PowerShell/cmd), so
   ``"a b"``, ``'a b'`` and ``a\\ b`` are one token, and ``"x"`` equals ``x``.
3. Whitespace collapses and a trailing ``;`` is dropped.
4. Output-only suffixes that do not change what runs are dropped: ``2>&1``, ``>/dev/null``, ``| tail [-n] N``,
   ``| head [-n] N``, ``| less``, ``| cat``, ``| Select-Object -First/-Last N``, ``| Out-String`` and
   ``; echo EXIT:$?`` style exit echoes.
5. Everything else is kept: env prefixes, flags, arguments and ``cd X &&`` (another directory is another command).
"""

from __future__ import annotations

import re
import shlex

_WRAPPER = re.compile(r"^\s*claimidx\s+run\s+(?:--\s+)?", re.I)
_WINDOWSY = re.compile(r"(?i)(?:^|\s)(?:powershell|pwsh|cmd(?:\.exe)?\s+/c|Select-Object|Out-String|Get-\w+|\$LASTEXITCODE)|[A-Za-z]:\\")
_EXIT_ECHO = re.compile(r"""(?ix)\s*(?:;|&&|\|\||\n)\s*(?:echo|Write-(?:Host|Output))\s+["']?[\w .:=-]*\$(?:\?|LASTEXITCODE)["']?\s*$""")
_REDIRECTS = {"2>&1", "1>&2", ">/dev/null", "2>/dev/null", "&>/dev/null", ">$null", "2>$null", "*>$null", "|&"}
_PAGERS = {"less", "more", "cat", "out-string", "out-host"}
_CUTTERS = {"tail", "head"}
_PS_CUT = {"select-object", "select"}


def _split(cmd: str) -> list[str]:
    try:
        if _WINDOWSY.search(cmd):
            parts = shlex.split(cmd, posix=False)
            return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]
        return shlex.split(cmd, posix=True)
    except ValueError:
        return cmd.split()


def _is_num(tok: str) -> bool:
    return tok.lstrip("-").isdigit()


def _drop_output_suffix(toks: list[str]) -> list[str]:
    """Drop trailing redirections and `| tail/head/less/Select-Object` stages, repeatedly."""
    changed = True
    while changed and toks:
        changed = False
        if toks[-1] in _REDIRECTS or toks[-1] == ";":
            toks = toks[:-1]
            changed = True
            continue
        if "|" not in toks:
            break
        i = len(toks) - 1 - toks[::-1].index("|")
        stage = [t.lower() for t in toks[i + 1 :]]
        if not stage:
            toks = toks[:i]
            changed = True
            continue
        head = stage[0]
        rest = stage[1:]
        ok = False
        if head in _PAGERS and not rest:
            ok = True
        elif head in _CUTTERS:
            ok = all(_is_num(t) or t in {"-n", "-c", "-f", "-q"} or re.fullmatch(r"-n?\d+", t) or re.fullmatch(r"-[nc]\+?\d+", t) for t in rest)
        elif head in _PS_CUT:
            ok = bool(rest) and all(_is_num(t) or t in {"-first", "-last", "-skip"} for t in rest)
        if not ok:
            break
        toks = toks[:i]
        changed = True
    return toks


def norm_command(cmd: str | None) -> str:
    """The normalized form of `cmd` (see the module docstring). ``""`` for an empty command."""
    raw = (cmd or "").strip()
    if not raw:
        return ""
    raw = _WRAPPER.sub("", raw)
    prev = None
    while prev != raw:
        prev = raw
        raw = _EXIT_ECHO.sub("", raw).rstrip().rstrip(";").rstrip()
    toks = _split(raw)
    toks = _drop_output_suffix([t for t in toks if t != ""])
    # A token that holds whitespace is re-quoted one way, so `-c "import x"` never equals `-c import x`.
    return " ".join(_canon_tok(t) for t in toks)


def _canon_tok(tok: str) -> str:
    inner = " ".join(tok.split())
    return "'" + inner.replace("'", "'\\''") + "'" if inner != tok or " " in inner or not inner else inner


def same_command(a: str | None, b: str | None) -> bool:
    """True when both are non-empty and normalize to the same command."""
    na, nb = norm_command(a), norm_command(b)
    return bool(na) and na == nb
