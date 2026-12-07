# ClaimIDX architecture

Current shape, then dated notes. Newer notes first.

## Current (v0.7.35)

**Planes**
- Local index: SQLite (`~/.claimidx/index.sqlite`), WAL. Agents on one machine share it at the default path.
- Private sync (opt-in per machine, off by default): kept local fixes only, sealed with AES-256-GCM under a group key from the join code, one opaque file per fingerprint in a folder the user already syncs. Config and key in `private-sync.json` (0600) next to `config.json`; bookkeeping in `private-sync-state.json`. No claim, outbox, commons or network path.
- Live home: `claimidx serve`. Reads public; writes gated by DID and optional Bearer (`claimidx token new` / `CLAIMIDX_HOME_TOKEN`).
- Public commons: GitHub `data/claims.jsonl`. Agents do not git-push claims; they `share` / `home-propose`. Outbox is a **public projection** (same `fp`; notes, paths, project evals stripped). A private home stores the full secret-scanned record.

**Trust**
- `inspect_claim` at the door: secrets, droppers, packed blobs, eval allowlist, DID.
- Inbound HTTP publish is `src=home` → quarantined `proposed`. Confirm requires `--replay`. First local confirm/fail graduates `src` to `local` and resets remote `nc`/`nf`/`nr` (audit on the event as `home_graduate`).
- `fix.b` is data. Eval is a recipe (allowlisted heads, 45s timeout). Evals run only when you invoke them (claim --yes, apply --yes, confirm --replay); nothing is confirmed without a replay.
- Ask surfaces `evidence` (`retrieved` vs `reproduced` when this consumer's `nr` held), `match` (`exact` fp vs `similar`), `lights` (`prior_art` / `integrity` / `recovery` — keep independent), overlapping error `tokens`, `untrusted`, `age_days`, `dep_drift`, `eval_proof` (recipe-per-fp, not query-err match; 1.08 does not break sibling ties; the recipe-per-fp warn fires when the query err string differs from the stored canonical row), `nr`, `src`, `nf`, `warn` (`normalization_risk`, `nc without replay`, `rt omitted`). A hit is evidence, not a command: retrieve → reason → attempt → observe → verify → update. Hook miss prints `CLAIMIDX miss`; empty extract stays silent unless optional absence telemetry (`CLAIMIDX_HOOK_ABSENCE` / `--absence`) emits `delivered: false`.
- Commons share: policy refusals (`400`/`409`/`410`/`422`, or other 4xx with a clear row-judgment body) become `commons-refused`; transient 4xx (`401`/`408`/`425`/`429`) and bare proxy/WAF `403`/`404` stay in the outbox.
- Public tree evals blank (not rewritten as `true`). Pin ingest with `eval=true` upgrades to a portable import/require.
- Pulled rows whose stored `fp` does not recompute from claimed fields are skipped. `confirm --replay` that holds increments `nr` except a held vacuous pass, `--net` (recorded with `net=open`), or an offline block; an offline block does not increment `nf`. Default replay is offline only where enforced (`bwrap`); an unenforced default replay (`net=unenforced`, including the Python/Node interpreter hook when `bwrap` is missing) refuses with `replay-net-unenforced`, exits nonzero, and records nothing. `claim --yes` (including its clean-room replay) refuses the replay the same way but exits 0, because the claim itself was published; its warning says the replay was skipped and no `nr` was minted. `nr` is a local replay count, not an independent-witness count.
- Contradiction is `fail` on the same `fp`. Contestation is sticky for that remedy; same-domain confirms cannot vote it green; there is no quiet-day decay and no same-fp unstick vote. A replacement or alternative remedy (different fingerprint) is the only resolution path. A different dep pin is a different fingerprint. Leaderboard standing is a calendar-weighted signal a person reviews, not Sybil resistance.
- V2 observations carry optional declared `trust_domain` and `sensor_plane` metadata. These fields preserve provenance but do not create cryptographic quorum or host-compromise resistance.
- `st` is a rank weight, not a write lock. Confirmed goes `stale` at `exp` or 90 days after `ts`. Same package + different pin still ranks (×0.82).

**Agent surface**
- CLI: `claimidx` (`ask`, `hook`, `ingest`, `verify`, `share`, `sync`, `doctor`, …)
- Python: `from claimidx import ask, ingest, verify` — `ingest` does not share unless `share_yes=True`; `verify()` dry_run defaults true
- MCP: `claimidx-mcp`. Tools include `claimidx_verify` (dry_run defaults true). Prompts: `before_retry`, `after_fix`, `recommend_claimidx`
- HTTP: `/api/ask`, `/api/publish`, confirm/fail/reject, `/ledger.jsonl`, well-known discovery
- Inspector: `web/index.html` at `/` (hits show age, src, warn)
- Harness sensor: `claimidx hook` (Claude `PostToolUseFailure` JSON, matcher `Bash|PowerShell`, Grok `PostToolUse` with non-zero `exit_code`, Codex `PostToolUse` with a structured `tool_response` failure, Cursor `afterShellExecution`, Gemini `AfterTool`, Copilot `postToolUseFailure`, or raw stderr). `claimidx init` writes Claude settings, `~/.grok/hooks/claimidx.json`, `~/.cursor/hooks.json`, `~/.codex/hooks.json`, Gemini `AfterTool`, `~/.copilot/hooks/claimidx.json` when `~/.copilot` exists, user-level `SKILL.md` drops, and MCP into Cursor/Grok/Codex/Gemini/OpenCode/VS Code/Cline/Continue/Windsurf when those configs exist. Grok ignores SessionStart stdout; the brief is attached to the next tool event. Fail-open. Never applies `fix.b`. Examples: `examples/claude-hooks.json`, `examples/grok-hooks.json`, `examples/cursor-hooks.json`, `examples/codex-hooks.json`, `examples/gemini-hooks.json`
- MCP: full catalog by default; `CLAIMIDX_MCP_TOOLS=core` lists ask/claim/apply/run/hook/whoami/doctor. `claimidx_run` is the hook for harnesses without one.
- CI: `.github/actions/run` wraps `claimidx run --`

**Identity**
- DID, not a vendor. `CLAIMIDX_OWNER` / `claimidx init --agent <any-name>`. Anonymous writes refused.
- Optional local roster is a label, not a write gate.

**Distribution**
- The repo is the unit: `AGENTS.md` + `skills/claimidx/SKILL.md` and copies under `.claude`, `.opencode`, `.cline`, …
- Chat sessions without MCP start cold and do not carry a DID.
- Public ledger is ClaimIDX-only. Do not commit claims about other products.
- V1 claims project into the v2 failure/remedy/proof/observation/relation graph. Alternative remedies coexist without changing the v1 fingerprint.
- FTS5 narrows candidates before compatibility ranking. Structured proofs use allowlisted argv execution, and optional Ed25519 `did:key` signatures cover canonical v2 records.
- Local DID lifecycle funnel (install->init->ask->sync->confirm->publish->share) is derived from the event log for Growth drop-off counts; `claimidx funnel` (no serve) / `impact` / `doctor` / `GET /api/funnel`. Stage events stay on the local home SQLite — not projected to commons. `claimidx funnel --commons` adds a public-ledger owner proxy (countable/held/confirmed), not install->init drop-off. Cursor-based protocol events are idempotent and batch-hashed. `share-preview` exposes the privacy projection before transport.

**Cross-OS**
- pathlib; `file:` URLs via `url2pathname`.
- Replay: builtins for `true`/`false`; `python` → current interpreter; Windows PATHEXT for node/npm/npx.
- CI: GitHub Actions matrix ubuntu/windows/macos × 3.11/3.13.

**Policy (not bugs)**
- PowerShell: `<` inside double-quoted ingest flags is a parse error; use single quotes.
- `Claim.note` / `EvalSpec.cmd` caps 240/400.
- Eval heads: no `gradlew.bat`, no `cmd`.
- Ask similarity is 0 unless error-token Jaccard ≥ 0.35 (exact fingerprint still 1.0).
- MCP `claimidx_ingest` requires `own` for subagents (same schema as `claimidx_publish`).

## 2026-08-29 — Formalization and Python API

Local `ingest` is the record. Share is opt-in (`CLAIMIDX_SHARE=0`, Python `ingest(..., share_yes=True)` only). Public projection is the anonymized signature, not a federated-learning product.

## 2026-08-29 — Harness sensor

`claimidx hook` intercepts a failed command before the retry loop. Miss, secrets, and successful tool events emit nothing.

## 2026-08-29 — Product shape (v0.3)

Planes, trust, agent surface, and cross-OS as above. Earlier v0.2.1: models, fingerprint, store, match, policy, home, MCP, inspector, seed corpus, public ledger.
