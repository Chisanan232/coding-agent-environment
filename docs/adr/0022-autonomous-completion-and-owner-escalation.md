# ADR-0022: Autonomous Completion and Owner Escalation Policy

## Status

Accepted (founder directive in chat, 2026-12-12, recorded verbatim in the description of SPE-251). Extends the campaign-completion contract of SPE-144 and the Level 0-4 decision model of
`decision-delegation`; it does not replace them.

## Context

Campaigns repeatedly stopped early on a proxy for completion: an empty PR queue, an empty heavy queue, a finished status report, or a
blocked task treated as a blocked campaign. Two real cases (2026-12-11): eight queue entries stayed blocked on a disk floor while the
sessions that owned them sat idle, and three of those entries were later GRANTED and EXPIRED unclaimed because no live waiter claimed
them, so work the owner believed done had not run. Direct cross-session notices were held or expired (permission-mode mismatch), so a
prerequisite learned only through a message was lost. Some failures were also routed to the owner as choice packets instead of being
investigated.

## Decision

Keep running until every genuinely automatable task of the authorized campaign is exhausted.

1. An empty PR queue, an empty queue of any kind, a quiet inbox, a merged PR and a status report are intermediate results.
2. Before calling a campaign idle, run the eight-item idle check in `decision-delegation` (backlog reconciled, roadmap branches checked,
   no actionable implementation, test or evidence, review or merge, documentation, no independent work around a blocker, every blocker
   external or a material owner decision). Any false item means continue. An idle report lists the eight results.
3. A blocked task is not a blocked campaign. Every blocked item records a concrete prerequisite, the independent work still running, and a
   real watcher (identifier, trigger, expiry) and resume action.
4. Routine engineering decisions are agent-owned; an existing owner decision is reused. Technical uncertainty is investigated. A failed
   validation is root-caused and fixed, not forwarded as an owner choice.
5. Unavailable or unproduced evidence is NOT_VERIFIED, never PASS; remaining risks are documented.
6. Waiting is passive and event-driven where a mechanism exists. A prerequisite is learned from state (queue status, PR state, a file, a
   Jira field), never only from a message. A held, refused or expired message is recorded NOT_DELIVERED and not resent while held.
   A granted or claimed entry that expired unclaimed is not done.
7. Unchanged status is not repeated. Unavoidable owner-only operations are consolidated into one packet per campaign.
8. No security, resource admission, review, merge or release requirement is relaxed, and release, deployment and publication keep the
   founder's separate approval.

## Implementation (no new framework)

- `docs/ENGINEERING-BASELINE.md` `campaign-completion` block, rendered into both hosts by `scripts/build-baseline.py` (size budget 8192 bytes,
  now 8116).
- `decision-delegation` skill: "Idle check and blocked items".
- Reference decision order and fixture in `tests/test-campaign-completion.py` for queue-empty, blocked-session, expired-claim,
  missed-notification, failed-validation, unavailable-evidence, unchanged-status and owner-packet scenarios.
- Existing watchers are reused, none added: `campaign-resume.py` / SPE-96 events, `ask-pending.py`, admission-monitor and
  `scheduler-observe.py` (`NO_CHANGE`), Monitor `until` loops.

## Consequences

- The text is advisory to the model. The tests prove the documented order and that the text is present in both hosts and the skill; they do
  not prove that a live model obeys it, which needs a fresh-process host probe (`docs/ADOPTION-AND-RELOAD.md`).
- Live sessions pick the policy up only after the managed span is installed into the user-level files and the session restarts
  (`docs/ROLLOUT-USER-CLAUDE-MD.md`, `scripts/profile-install.sh --claude-skills`, `scripts/sync-check.sh --claude-clauses`).
- Remaining risk: a model can still misjudge "genuinely automatable"; the idle report's eight cited results make that reviewable.

## Rollback

Revert the commit and re-render (`scripts/build-baseline.py write`); reinstall the skills.
