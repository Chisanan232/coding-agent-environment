# Scoped Stop continuation (SPE-217)

`.claude/hooks/stop-continue.py` keeps a main Claude Code session working while its **trusted structured task state** lists actionable work. It
uses the documented Stop-hook contract only: input JSON on stdin (`session_id`, `transcript_path`, `stop_hook_active`, ...), and either no output
(the session stops) or `{"decision":"block","reason":"..."}` (the session continues with `reason`). A user interrupt does not run Stop hooks, so a
manual stop is never overridden by the hook itself.

## What it trusts and never does
- It reads only `~/.cache/coding-agent-environment/continuation/<session_id>.json` (0600, user-owned, no symlink, at most 16 KiB, schema 2), written by `scripts/continuation-state.py`. It never reads `transcript_path`, the prompt or model output, and never executes text.
  The continuation text is a fixed template plus the item id (`[A-Za-z0-9._-]`, at most 64 characters). Titles are for humans and receipts and are never fed to the agent.
- No state, malformed state, an unknown item status, expired state, a recorded manual stop (`<session>.stop`, a `STOP` file, or `manual_stop`),
  or a host that is not Darwin arm64 (Intel is out of scope) means the session stops normally. Any error also lets it stop.
- Only `actionable` items continue a session. `waiting` (a live dependency), `owner_only`, `unknown` and `done` never restart one. Independent
  actionable work continues while another item waits.

## Per-item expiry (no revival)
Every item carries its own `expires` (at most 24 h ahead, enforced by the hook as well as the writer). An item past its own expiry is stale and ignored;
writing or renewing one item never renews another, and there is no document-level expiry. A stale actionable item therefore stays stale when a different item
is written later; a state with no live item lets the session stop.

## Bounds
`max_per_item` (default 3), `max_total` (10), `dedup_s` (30 s), `max_chain` (2: a first continuation plus up to two chained ones, so three consecutive at most, while `stop_hook_active` is true) per session, lowered or raised only up to hard caps (10, 50, 3600 s, 5). A second
continuation of an item needs a changed `progress` token (for example a commit or CI run id), so an item that made no progress is not repeated, The spend is recorded **before** the answer, so a crash still counts, and the whole read-decide-spend step runs under a per-session lock so concurrent duplicate
Stop events spend once. A runtime counter file that exists but is unreadable or not private stops the session (it never resets the budget). Counters live in
`<session>.runtime.json`; each decision appends one line to `receipts.jsonl` (no prompt text).

## Writing the state
```
continuation-state.py set --session ID --item pr-445 --status actionable --title "merge 445" --progress run-1
continuation-state.py set --session ID --item ci --status waiting
continuation-state.py manual-stop --session ID      # and: resume --session ID (moves the marker aside)
```
Statuses: `actionable`, `waiting`, `owner_only`, `unknown`, `done`. The default expiry is 6 hours, at most 24.

## Lifecycle for enrolled sessions (state producer)
The producer is the session's own authorised tooling, using `continuation-state.py`, at phase boundaries; nothing is derived from a transcript.
1. **New session:** `enroll --session ID --item PHASE --title ... --progress TOKEN` once at start (refuses when a live state exists; an expired one is moved aside).
2. **Phase handoff:** `handoff --session ID --from PHASE_A --to PHASE_B --receipt "PR 446 merged at abc1234, verified"` makes A `done`, B `actionable`, and appends one line with the receipt's SHA-256 to `handoffs.jsonl`; `--from` must be a live actionable item.
3. **Live dependency:** `set --item CI --status waiting` (never restarts the session); **owner decision:** `--status owner_only`.
4. **Completion:** `set --status done` on the last item, or let the items expire: the session stops normally.
5. **Budget:** `max_total` is a per-session lifetime cap (default 10, at most 50 via `set --max-total`); a multi-phase session raises it deliberately. `budget-reset` (terminal only) moves the counters aside, and is also the repair for a damaged counter file, which otherwise stops the session.
6. **Manual stop:** `manual-stop` (hook stops and never restarts the session); `resume` needs a terminal.
**Existing sessions** enrol the same way on their next turn boundary; until a session has a state file it is unaffected. The writer and the hook share one per-session lock (a busy or non-regular lock never hangs the hook: it stops the session). Trust limit: the state is a same-user file, so
this bounds accidental loops and stale work; it is not a boundary against a compromised session.

## Installing (owner-run, reversible)
`python3 scripts/stop-continue-rollout.py plan` prints the settings hash and the one Stop group it would add (nothing is written). `apply --expect-settings-sha <hash>` re-checks that hash,
copies the hook into the hooks directory, writes a 0600 backup and a receipt, and changes only `hooks.Stop`; it refuses a changed settings file, an already installed hook or a different
destination file. `verify` checks the installed group and file hash; `rollback --receipt <file>` restores the backup unless the settings were edited afterwards, and moves the hook aside. Running it
edits live settings, so it is an owner or authorized step. The file is re-serialised: `plan` reports whether other bytes would be reformatted and `apply` then needs `--accept-reformat`; a symlinked or malformed settings file is refused; a session that is denied stops and reports.

## Activation is a separate, verified step
Merging this change, running the CLI, or running on Darwin arm64 does **not** activate anything. The hook is active for a session only after (a) a rollout installs the single
Stop group into that session's live settings (backed up, reversible) and (b) a real Stop event for that session produces a line in `receipts.jsonl`. Until both are observed the
status is NOT_VERIFIED.

## What this does not do
It changes no permission, auto-mode or other hook. Installing the Stop hook group into a live settings file is a separate, backed-up, reversible
step (see the rollout tool); merging this change installs nothing.
