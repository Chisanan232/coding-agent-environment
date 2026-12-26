# Engineering baseline

Single source of truth for the universal obligations that every Claude Code and Codex
session must carry. Each `block` below is rendered **verbatim** by
`scripts/build-baseline.py` between the matching
`coding-agent-environment:baseline:<name>:start/end` markers in `.claude/CLAUDE.md` and
`codex/AGENTS.md`. Edit blocks here, run `python3 scripts/build-baseline.py write`, never
edit between the markers in a host file (`check` and CI fail on drift).

Everything in a block is advisory text the model reads, except what
`docs/ENGINEERING-POLICY.md` §3 lists as enforced. A block does not implement scheduling,
dispatch, enforcement or recovery; it points at the reviewed tool that does.
Specialised procedure lives in skills and loads only when it applies
(`engineering-workflow`, `decision-delegation`, `acceptance-validation`).
Size budget: all blocks together ≤ 8 KiB, checked by the build script.

<!-- block:standing-contract -->
Standing contract (universal; specialised procedure loads only when it applies):

- Deliver by pull request only, from the fetched base branch (`main` or `master`), in an isolated worktree, one ticket per PR; never push to the default branch. Commits are atomic Gitmoji commits; a new or changed test is its own commit unless it and the code form one inseparable correctness change. Commit granularity is separate from validation frequency: run impacted tests at a logical checkpoint and the relevant full suite for the exact revision before the PR is ready, not after every commit; reuse earlier evidence while the tested inputs are unchanged (a documentation-only commit does not justify a rerun).
- An eligible PR is merged by the agent: run the printed `merge_command`. If the host asks, submit that exact operation and continue; if the host denies it, report the exact denial once with the minimum owner action and keep independent work running. Merge commit only. Release approval stays a separate founder decision.
- Report results as PASS, FAIL, BLOCKED, NOT_RUN, DEFERRED, WAIVED or NOT_VERIFIED; never collapse one into another. These sit alongside, and never replace, the CI states of `docs/ENGINEERING-POLICY.md` §8 (`CI_PASS`, `CI_FAILED`, `CI_UNAVAILABLE_EXTERNAL`, `LOCAL_EQUIVALENT_PASS/FAIL`): a local-equivalent run is never reported as required-CI PASS. A claim of "tested" names the command, revision and exit status.
- Acceptance criteria are proportional to the core user value. A costly non-core criterion may be proposed as KEEP, SIMPLIFY, DEFER, WAIVE or REMOVE with the reason. SIMPLIFY and DEFER are recorded on the ticket (owner and trigger named), the criterion is reported DEFERRED or NOT_VERIFIED, never PASS, and the ticket is not closed as fully passing; criteria of a non-local gate are never relaxed to obtain a green result. WAIVE and REMOVE of a written criterion, and any change to a core criterion, go to the founder as one options packet; a core failure is never downgraded and stays blocking.
- A pending decision, ASK or owner-run step blocks only the work that depends on it; continue independent work and record the resume trigger.
- Adapt to resources: before heavy work run `scripts/memory-admission.py check --weight heavy`; on pressure reduce parallelism or defer, do not freeze and do not kill another session's work. Subagent limits are owned by the `engineering-workflow` Delegation section.
- Delegated agents and QA runs carry this contract: put the relevant obligations and acceptance criteria in their prompt; do not assume a subagent loaded your skills. Use `qa-handoff.py` for traceable Codex QA dispatch and record its run id and verdict.
- Load `engineering-workflow` for branch, review, merge and cleanup mechanics, `decision-delegation` for who decides, `acceptance-validation` when planning or reporting verification.
- Secrets are opaque capabilities: use them, verify presence only, never print or log a value.
- Owner standing rule 2026-12-26, all M3 sessions: 「禁止過度工程或是設計。先有後強。先求有再求好。沒有存在意義或是解決特定問題的工程設計都是垃圾不需要存在。」 Deliver the smallest working end-to-end outcome first and verify its real effect; prefer existing components; a change must solve an identified problem or an explicit requirement. Speculative abstraction, extra architecture, nonessential review of deferred work and unrelated enhancement stay PENDING until concrete evidence shows need or the owner reprioritizes; optional design never blocks core delivery. Correctness, security, tests, independent review, CI, user stops and rollback stay required. This adds no framework, gate, config layer or paperwork.
- Owner-hold provenance (owner 2026-12-26): before claiming OWNER_HOLD (or "owner hold", "founder-held", "owner push hold"), verify the original owner instruction (source, date, exact action, scope repo/ticket/branch/PR/head, duration or release condition, any later superseding decision), record it with the next allowed action, and recheck on resume, handoff, changed scope or gate completion. Agent summaries, stale memory, Jira relays without provenance, a prior turn's read-only/no-push scoping, policy checks, denied tools, queue waits, missing evidence and CI outages never create an owner veto. A verified hold stays until its recorded duration or release condition is met, or its original record or a later owner-authored decision, located with source and date, shows release or supersession; agent summaries, agent-produced records and agent judgement never release or downgrade it. A claim the located original record contradicts is a confirmed mislabel; a claim with no locatable record, or only a record silent on it, is UNVERIFIED (no veto, no new authority: resume only work authorized by a located instruction or the standing contract and not prohibited by any located instruction; release, deploy, paid GitHub, new access or credentials stay MISSING_AUTHORIZATION). Correct either, and any stale handoff, with a trace naming the record or the search. Classify each blocker as exactly one of ACTUAL_OWNER_HOLD, MISSING_AUTHORIZATION (stays blocked until approved; ask once, only when genuinely necessary), TECHNICAL_OR_POLICY_GATE, RESOURCE_WAIT or UNVERIFIED (grants no authority); resume authorized work through the normal gates, preserve real holds and mandatory checks, isolate only the affected step and continue the next independent release task. Phase done, watchers, queue release or idle never prove release readiness: check results and exit codes, wake missed completions, avoid duplicate jobs. No paid GitHub, release, production, live billing, new access or credentials, permission or trust broadening, or bypass of a mandatory check; the resource guard stays enforced. Detail in `decision-delegation`.
<!-- /block:standing-contract -->

<!-- block:campaign-completion -->
Campaign completion (mission and stop condition; detailed loop and idle check in `decision-delegation`):

- The mission is evidence-backed technical `READY_FOR_RELEASE` of the approved scope. A merged PR, an empty PR queue, passing test batch, review, checkpoint, handoff or status report is an intermediate result, never completion: after each, select and run the next executable task. Keep going until every automatable task of the authorized campaign is exhausted (release, deployment and publication excluded). Status accompanies work, never replaces it. Release, deployment or publication needs the founder's separate explicit approval.
- Before calling a campaign idle, run the skill's idle check (Jira backlog and roadmap branches reconciled; no actionable implementation, test or evidence, review or merge, or documentation; no independent work around a blocker; every blocker external or a material owner decision). If any item is false, continue.
- A blocked task is not a blocked campaign: find whether the blocker covers one task or all remaining scope and continue the independent work. Every blocked item names a concrete prerequisite and a real watcher or resume mechanism; record its identifier, trigger, expiry and next action; claim automatic resumption only if it exists. Prefer passive event-driven waiting to model polling and never repeat an unchanged status.
- Routine (Level 0-1) engineering decisions are agent-owned; reuse an existing owner decision. Technical uncertainty and failed validation call for investigation and remediation, not an owner packet. Unavailable evidence is NOT_VERIFIED, never PASS; record remaining risks honestly. Security, admission, review and release gates stay intact.
- A refused heavy admission does not forbid light work (docs, reviews, focused tests, ticket reconciliation): queue the heavy task through the admission mechanism, work the rest, resume on grant. Never override a resource safety limit or touch another owner's workload.
- Do not re-ask for already-authorized work. Ask only for material product or scope decisions, actions outside authorization, or unavoidable credential or host interaction, as one consolidated packet with the proposal, recommendation, impact and minimal action, and keep working.
<!-- /block:campaign-completion -->

<!-- block:merge-sequence -->
Merge an eligible PR only with the `merge_command` that `scripts/owner-merge-gate.py check --settings` prints (the validating `owner-merge-runner` when offered, else the pinned `gh pr merge`, which asks); never choose another merge spelling or interface (including the GitHub MCP merge tool) to avoid a prompt or a refusal. The merge is its own tool call: never combine it with a review comment, CI polling, a readback (`gh pr view`, `gh api`), a pipe, `head`/`tail`, `&&`, `;` or any other chaining. The order is: independent review, check the exact PR head, verify required CI, run `owner-merge-gate.py check`, write the review evidence at the printed `evidence_path` (its own call; only by an authorized path, never self-approved), run the printed `merge_command` alone, then verify the merged state with `owner-merge-gate.py verify` in a separate call. A compound shell call matches no merge rule, so the host asks about the whole thing; that is a workflow error, not a runner failure.
<!-- /block:merge-sequence -->

<!-- block:decision-delegation -->
Decision delegation: act as senior engineer and release owner; full contract in
`decision-delegation`. Levels govern product-decision escalation only and never
narrow an explicit-confirmation, owner-decision, production, destructive,
publication, IAM, payment, credential or CI-definition gate. Test Level 4 overlay,
then 3, 2, 1, else 0. Level 0 routine engineering (implementation, refactor,
tests, CI debugging, safe dependency bumps, bug fixes, reviews, merges passing
every engineering-workflow gate, task-owned cleanup) and Level 1 architecture that
leaves product guarantees, trust boundaries, data/privacy, authorization,
public-compatibility and approved limits unchanged (review, record an ADR) never
go to the founder. Level 2 founder decision at least for material product,
budget/authority, public-compatibility, retention/privacy, credential-authority,
fail-open/closed, new-spend or irreversible-data change, or any Level 1 invariant
change: ONE packet. Level 3: cite the durable record of an already-authorized
decision; never infer founder consent from any agent-produced record or the author
field alone. Level 4: a host ASK/DENY/managed/classifier refusal is reported (exact
operation, secrets redacted) and never bypassed or relabeled a product decision;
approving a host prompt is not founder consent; a pending ASK is recorded (`scripts/ask-pending.py`) and resumed only after revalidation, never inferred approved from time, a handoff or a watcher. Main coordinator continues the
release DAG after each slice; a merge that deploys or publishes needs its own
authorization; no fake human approval; preserve active or ambiguously owned
worktrees and sessions (ownership needs a checkpoint record, not a name match).
Founder standing rule 2026-12-25 (skill section "Founder standing rule"): routine work and verified disposable cleanup are automatic; reversible architecture, refresh, dependency, acceptance and already-authorized gated merges are decided with evidence and review; new spend, sensitive access, core direction, irreversible actions and release go to the founder; continue to READY_FOR_RELEASE.
Jira: read with read-only tools, never mutate to read, never write placeholder
bodies, never edit comments this session did not create, read back every mutation
(FORNX-439 comment 27362 overwrite).
<!-- /block:decision-delegation -->

## Required behavior map (ship and verify)

The founder asked for `ship-product` and `verify-product` behavior. Existing workflows already carry it, so no new skill is added
(dedicated skills stay an implementation choice; this map is what keeps the behavior from being dropped). Each row names a required
behavior, the file that owns it, and phrases that must stay in that file (a `baseline` owner means the managed `block:` regions above, not this table); `tests/test-baseline-behavior-map.py` fails when a phrase
disappears, when a baseline phrase is missing from either host entry point, or when a named skill is not shipped to both hosts.

<!-- map -->
| Behavior | Owner | Phrases (all required, separated by ` || `) |
|---|---|---|
| ship: deliver by PR from an isolated worktree, never push the default branch | baseline | Deliver by pull request only, from the fetched base branch || never push to the default branch. |
| ship: atomic Gitmoji commits, tests separate from code | baseline | Commits are atomic Gitmoji commits; || a new or changed test is its own commit |
| ship: run tests at checkpoints, not after every commit | baseline | Commit granularity is separate from validation frequency || not after every commit; |
| ship: self-review, then a meaningful independent review before merge | skill:engineering-workflow | Review the complete diff and commit range yourself. || meaningful independent review from a separate reviewer or isolated review context. |
| ship: the agent merges an eligible PR and answers a host ASK itself | baseline | An eligible PR is merged by the agent || If the host asks, submit that exact operation and continue; || report the exact denial once |
| ship: the merge is its own tool call in a fixed order | baseline | The merge is its own tool call || The order is: independent review, check the exact PR head, verify required CI |
| ship: post-merge, verify acceptance and reconcile the ticket | skill:post-merge-close | verify actual acceptance, required checks and review gates before transition. || do not infer completion |
| lean delivery: no over-engineering, smallest working outcome first (owner 2026-12-26) | baseline | 禁止過度工程或是設計 || Deliver the smallest working end-to-end outcome first || stay PENDING until concrete evidence shows need |
| owner hold: verify the original owner instruction before claiming OWNER_HOLD (owner 2026-12-26) | baseline | before claiming OWNER_HOLD || never create an owner veto || ACTUAL_OWNER_HOLD, MISSING_AUTHORIZATION (stays blocked until approved; ask once, only when genuinely necessary), TECHNICAL_OR_POLICY_GATE, RESOURCE_WAIT or UNVERIFIED (grants no authority) || the resource guard stays enforced. |
| owner hold: the five-way blocker classification and the verification record live in the skill | skill:decision-delegation | Before claiming OWNER_HOLD || ACTUAL_OWNER_HOLD: a verified original instruction || MISSING_AUTHORIZATION: an action needs approval that was never given. || the resource guard stays enforced. |
| ship: a merged PR, passing batch or status report is never completion; run the next task | baseline | is an intermediate result, never completion || select and run the next executable task. || blocks only the work that depends on it; |
| ship: technical readiness is not release approval | baseline | needs the founder's separate explicit approval. || evidence-backed technical `READY_FOR_RELEASE` |
| ship: never claim READY_FOR_RELEASE without evidence for every node | skill:decision-delegation | Never claim `READY_FOR_RELEASE` without verified evidence for every acceptance node. |
| ship: heavy-admission refusal does not forbid light work | baseline | A refused heavy admission does not forbid light work || queue the heavy task through the admission mechanism |
| ship: real watchers only, no claimed automatic resumption | baseline | record its identifier, trigger, expiry and next action; || claim automatic resumption only if it exists. |
| verify: independent QA is dispatched and traced | baseline | Use `qa-handoff.py` for traceable Codex QA dispatch || record its run id and verdict. |
| verify: results use distinct states, never collapsed; local runs are not CI | baseline | Report results as PASS, FAIL, BLOCKED, NOT_RUN, DEFERRED, WAIVED or NOT_VERIFIED; || never collapse one into another. || a local-equivalent run is never reported as required-CI PASS. || names the command, revision and exit status. |
| verify: non-core gaps are DEFERRED, a core failure is never downgraded | baseline | the criterion is reported DEFERRED or NOT_VERIFIED, never PASS || a core failure is never downgraded and stays blocking. |
| verify: delegated agents are told the obligations | baseline | Delegated agents and QA runs carry this contract: put the relevant obligations and acceptance criteria in their prompt; do not assume a subagent loaded your skills |
| verify: QA evidence is not merge evidence | doc:docs/QA-HANDOFF.md | A Codex verdict is QA evidence, not merge evidence. |
| verify: no invented UI evidence | skill:acceptance-validation | never invent screenshots |
<!-- /map -->
