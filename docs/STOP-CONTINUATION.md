# Scoped Stop continuation (SPE-217)

`.claude/hooks/stop-continue.py` keeps a main Claude Code session working while its **trusted structured task state** lists actionable work. It
uses the documented Stop-hook contract only: input JSON on stdin (`session_id`, `transcript_path`, `stop_hook_active`, ...), and either no output
(the session stops) or `{"decision":"block","reason":"..."}` (the session continues with `reason`). A user interrupt does not run Stop hooks, so a
manual stop is never overridden by the hook itself.

## What it trusts and never does
- It reads only `~/.cache/coding-agent-environment/continuation/<session_id>.json` (0600, user-owned, no symlink, at most 16 KiB, schema 1, not
  expired), written by `scripts/continuation-state.py`. It never reads `transcript_path`, the prompt or model output, and never executes text.
  The continuation text is a fixed template plus the item id and a title limited to `[A-Za-z0-9 ._:/#,()+-]` and 120 characters.
- No state, malformed state, an unknown item status, expired state, a recorded manual stop (`<session>.stop`, a `STOP` file, or `manual_stop`),
  or a host that is not Darwin arm64 (Intel is out of scope) means the session stops normally. Any error also lets it stop.
- Only `actionable` items continue a session. `waiting` (a live dependency), `owner_only`, `unknown` and `done` never restart one. Independent
  actionable work continues while another item waits.

## Bounds
`max_per_item` (default 3), `max_total` (10), `dedup_s` (30 s) per session, lowered or raised only up to hard caps (10, 50, 3600 s). A second
continuation of an item needs a changed `progress` token (for example a commit or CI run id), so an item that made no progress is not repeated, and
`stop_hook_active` chains are bounded by the same counters. The spend is recorded **before** the answer, so a crash still counts. Counters live in
`<session>.runtime.json`; each decision appends one line to `receipts.jsonl` (no prompt text).

## Writing the state
```
continuation-state.py set --session ID --item pr-445 --status actionable --title "merge 445" --progress run-1
continuation-state.py set --session ID --item ci --status waiting
continuation-state.py manual-stop --session ID      # and: resume --session ID (moves the marker aside)
```
Statuses: `actionable`, `waiting`, `owner_only`, `unknown`, `done`. The default expiry is 6 hours, at most 24.

## What this does not do
It changes no permission, auto-mode or other hook. Installing the Stop hook group into a live settings file is a separate, backed-up, reversible
step (see the rollout tool); merging this change installs nothing.
