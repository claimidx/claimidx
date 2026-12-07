# Local fix memory from your own app or script

ClaimIDX keeps the fix that made a failing command pass on this machine, and shows it again when the same failure returns. Hooks, `claimidx run`, the MCP server and the API below all share one local index (`~/.claimidx/index.sqlite`, or `$CLAIMIDX_DB`), so a fix kept by one host is recalled by every other host on the same machine.

Everything here is local. A kept fix is not a claim: it is never shared, queued or replayed, and nothing touches the network. Secret-shaped fix text is withheld, not stored. `CLAIMIDX_LOCAL_RECALL=0` turns it all off.

The pattern is the same in every option:

1. A command fails: call **recall** with the error (or the command and its output, plus the directory it ran in).
2. On a hit, show the kept fix to the agent as evidence, not as a command to run blindly.
3. Once the command passes after a fix, call **capture** with the failure, the fix (a diff, pin or config line) and the passing check.

## 1. In-process Python (simplest)

```python
from claimidx import localfix

hit = localfix.recall(error_text, cwd=project_dir)
# or: localfix.recall(command="python app.py", output=stderr_tail, cwd=project_dir)
if hit["hit"]:
    show_to_agent(hit["text"])        # ready-made message
    fix = hit["fix"]                  # fix_k, fix_b (diff or pin), check, kept_at, age, solve_s, cwd, err

# ...later, after the agent's fix makes the check pass:
localfix.capture(
    error_text,
    command="python app.py",
    fix=diff_or_pin,                  # e.g. "PyYAML==6.0.2" or a unified diff
    check="python app.py",            # the command that passes now
    cwd=project_dir,
    solve_s=seconds_spent,            # optional, feeds `claimidx impact`
)
```

Signatures (stable; both return plain JSON-safe dicts and never raise on bad input):

```python
localfix.recall(error_text: str | None = None, *, command: str = "", output: str = "",
                cwd: str | None = None, store=None) -> dict
# {"ok", "hit", "fp", "kept_fp", "match", "strength", "fix", "text", "reason"}  (+ "stale", "stale_files" when stale)
# reason: "hit" | "no-match" | "disabled" | "no-error"; match: "fingerprint" | "error" | None; strength: "exact" | "weak" | None

localfix.capture(error_text: str | None = None, *, command: str = "", output: str = "",
                 fix: str = "", fix_kind: str = "", check: str = "",
                 cwd: str | None = None, solve_s: int | None = None, store=None) -> dict
# {"ok", "kept", "fp", "reused", "replaced", "fix_withheld", "kept_at", "reason"}
# reason: "kept" | "reused" | "withheld" | "disabled" | "no-error" | "no-fix"
```

Pass the same `cwd` to both calls: it scopes the fingerprint to the project. A fingerprint match works from any directory on this machine. If the fingerprint misses but the error text is the same, recall still hits **in the same repo** (the same git root, or the same directory when there is no repo) and reports `match: "error"` with `strength: "weak"`. The text it prints labels that as a weaker match. A same-error hit in a different repo is not returned.

**Stale marks (0.7.36).** When a fix is kept, ClaimIDX stamps the lockfiles it can see in `cwd` and in that directory's git root (`uv.lock`, `poetry.lock`, `Pipfile.lock`, `pdm.lock`, `package-lock.json`, `npm-shrinkwrap.json`, `pnpm-lock.yaml`, `yarn.lock`, `bun.lockb`, `Cargo.lock`, `go.sum`, `Gemfile.lock`, `composer.lock`, `gradle.lockfile`; nothing deeper, and never `requirements.txt`, `pyproject.toml`, `package.json`, `go.mod` or `Cargo.toml`). If one of them has different content when the fix is recalled (or was deleted), the hit carries `stale: true` and `stale_files` (top level and inside `fix`), and the text gains one line: `CLAIMIDX this fix may be stale: uv.lock changed since it was kept. Re-run the check before reusing it.` The fix and its check are still returned: the mark is a warning, never a filter. A touch, a line-ending rewrite or a branch round trip is not a change. The stamp is local only: it never travels over private sync, so a synced fix is never marked, and a fix kept before 0.7.36 has no stamp until its check passes again after a recall.

## 2. MCP over stdio

Spawn `claimidx-mcp` (or `uvx --from claimidx claimidx-mcp`) and call two tools:

- `claimidx_recall` with `{"error_text": ...}` or `{"command": ..., "output": ..., "cwd": ...}`
- `claimidx_capture` with `{"error_text" or "command"+"output", "fix": ..., "check": ..., "cwd": ...}`

Set `CLAIMIDX_MCP_TOOLS=core` to list only the core tools.

## 3. Shell-out (Lua or any language)

```bash
claimidx recall --fmt json "ModuleNotFoundError: No module named 'yaml'"   # or pipe the error on stdin
claimidx capture --fmt json "ModuleNotFoundError: No module named 'yaml'" \
  --command "python app.py" --fix "PyYAML==6.0.2" --check "python app.py"  # --fix-file fix.diff for a diff
```

`claimidx recall` exits 0 on a hit, 1 on no match (or when turned off), and 2 on bad input. `claimidx capture` exits 0 when kept.

```lua
-- Lua: ask ClaimIDX for your own earlier fix
local function recall(err, cwd)
  local tmp = os.tmpname()
  local f = assert(io.open(tmp, "w")); f:write(err); f:close()
  local p = io.popen(string.format('claimidx recall --fmt json --cwd %q < %q', cwd, tmp))
  local out = p:read("*a"); p:close(); os.remove(tmp)
  local res = json.decode(out)          -- your JSON decoder
  if res and res.hit then return res.fix, res.text end
  return nil
end
```

Piping the error through a file avoids quoting issues with quotes and newlines in error text.

## Private sync between your own machines

Local fix memory is per machine. To carry kept fixes between machines you own, turn on private sync on each one: `claimidx sync-private init --folder DIR` on the first (it prints a join code once), then `claimidx sync-private join - --folder DIR` on each other machine (or `join <code> --folder DIR`, or `--code-file FILE`; Windows PowerShell 5.1 pipes work too), and `claimidx sync-private run` to send and receive. It is off by default, opt-in per machine, end-to-end encrypted, and separate from the public commons: synced records stay local fixes, never claims. The same `recall(...)` call then returns a synced fix, with `origin` set to the machine name it came from.
