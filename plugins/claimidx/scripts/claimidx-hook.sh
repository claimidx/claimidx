#!/bin/sh
# ClaimIDX hook launcher for the Claude Code plugin.
#
# Feeds the hook payload to `claimidx hook`: a failed command is looked up in the local index,
# and when the same command later passes, the fix is kept on this machine. It never shares,
# never prompts, and never blocks the host: every path below exits 0.
#
# Order: uvx (no install needed), then a `claimidx` already on PATH, then one short install hint.
SPEC='claimidx>=0.7.33'
payload=$(cat)
if command -v uvx >/dev/null 2>&1; then
  if out=$(printf '%s' "$payload" | uvx --quiet --from "$SPEC" claimidx hook 2>/dev/null); then
    printf '%s' "$out"
    exit 0
  fi
fi
if command -v claimidx >/dev/null 2>&1; then
  if out=$(printf '%s' "$payload" | claimidx hook 2>/dev/null); then
    printf '%s' "$out"
    exit 0
  fi
fi
# Neither runs: say so once (per plugin data dir), then stay silent.
if [ -n "${CLAUDE_PLUGIN_DATA:-}" ] && [ ! -e "$CLAUDE_PLUGIN_DATA/install-hint-shown" ]; then
  if mkdir -p "$CLAUDE_PLUGIN_DATA" 2>/dev/null && : >"$CLAUDE_PLUGIN_DATA/install-hint-shown" 2>/dev/null; then
    event=$(printf '%s' "$payload" | sed -n 's/.*"hook_event_name"[[:space:]]*:[[:space:]]*"\([A-Za-z]*\)".*/\1/p' | head -n 1)
    printf '{"hookSpecificOutput":{"hookEventName":"%s","additionalContext":"ClaimIDX plugin: install uv (https://docs.astral.sh/uv/) or run pip install claimidx so failed commands can be looked up."}}\n' "${event:-PostToolUse}"
  fi
fi
exit 0
