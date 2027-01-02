# Session permission-mode drift (SPE-614)

## What happened (2027-01-02)

Read-only evidence, J79 run `owner-run-257e46a91-v1/20270102T043348Z` (AASM evidence directory):

| Time (UTC) | Event |
|---|---|
| 04:33:49 | J79 identity check passes |
| 04:34:03 | `G3_install` exit 0: `/Library/Application Support/ClaudeCode/managed-settings.json` present (sha256 `bf6842bf…`, 301 bytes) |
| 04:34:09 | `G3_remove` exit 0; `G3_after.log` confirms the file is absent |
| 04:34:34 | first session transcript records `bypassPermissions` then `default` (AASM, 25 s after removal) |
| 04:44 – 04:56 | six more sessions record the same drop at their next prompt (libra-governor, local-agent, circinus, agentic-preview, saas, engineering-supervisor) |

The file, per the G3 plan log, set `permissionMode: plan`, `permissions.defaultMode: plan` and
`permissions.disableBypassPermissionsMode: disable`, plus `allowManaged{Hooks,McpServers,PermissionRules}Only`. It was present for about
six seconds.

- Observed: every session that dropped had been in `bypassPermissions` (seven sessions in all: AASM first, then six more). The NCC
  session was in `auto` and did not drop. Among the transcripts read (13 live sessions), none had a `default` record before 04:34:34.
- NOT_VERIFIED: why `auto` was unaffected (the inference is that `disableBypassPermissionsMode` only turns off bypass mode).
- NOT_VERIFIED: the mechanism, i.e. a live re-read of the managed file by a running session versus a restart or reconnect. A transcript
  records the mode only when a prompt arrives, so the ordering above shows timing, not mechanism.
- NOT_VERIFIED: that removing the managed file does not restore a dropped mode. Three sessions were still in `default` and five in
  `auto` at the time of the first scan, which is consistent with that but does not prove it.

## The detector

`scripts/session-mode-drift.py` (read-only):

- `scan` compares each live session's last recorded mode with its known-good mode and lists drifted sessions with the owner action
  (Shift+Tab in that session, or `ack`). It also reports whether the host managed file is present and whether it disables bypass mode.
  Exit 1 on drift or on a managed file that disables bypass, 2 on unreadable or invalid input (missing transcript directory, corrupt state
  or managed file). `--active-hours` (default 12) bounds which transcripts count as live.
- `record` raises known-good to the current mode where it is higher; it never lowers it. `ack SESSION` accepts a deliberate downgrade.
  A corrupt state file is an error and is never overwritten.
- Known-good defaults to the highest mode anywhere in a session's transcript, so it needs no set-up and a long stay in a lower mode does
  not hide a drop. `plan` is treated as deliberate and is not reported as drift.
- Only the host managed file at `/Library/Application Support/ClaudeCode/managed-settings.json` is read. `absent` does not prove that no
  other managed source (MDM, a drop-in directory) applies.
- Recovery is an alert and a guided instruction. The tool sends no keys, edits no settings and never overrides managed policy: the owner
  switches modes in the UI.

Limits: a transcript shows the mode of the last prompt, so a drop shows up after the next prompt, not instantly; a session that has never
been in a higher mode has no known-good above its current one.

## Isolating managed-settings QA from the live host

`managed-settings.json` lives at a host-wide path (`/Library/Application Support/ClaudeCode/`). It applies to every Claude Code process
on the machine regardless of user, `HOME` or `CLAUDE_CONFIG_DIR`. A separate `HOME` or macOS user therefore does NOT isolate it. Proposal:

1. Run AASM managed-settings install/remove tests in a VM (or a separate Mac), never on the host that runs the fleet.
2. If no VM is available, run them only when `session-mode-drift.py scan` shows no live session above `default` that the owner cannot
   switch back, and run `scan` before and after: the after-scan must match the before-scan.
3. Treat a `scan` that reports the managed file as PRESENT after a test as a failed cleanup.
