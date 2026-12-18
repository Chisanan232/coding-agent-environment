# ADR-0024: PR Approval Exceptions (Owner-Delegated and Automated Dependency Maintenance)

## Status

Accepted for this repository, **effective in stages** (founder directive, SPE-262 policy item). Amends the approval rule of ADR-0014
(PR classes) and `docs/OWNER-MERGE-WORKFLOW.md`; it replaces neither. **Stage 1 of 4 (this document) changes text only. The
maintenance exception is NOT in effect** until the gate (PR 3) and the runner (PR 4) changes land and the runner is reinstalled by the
owner. Until then a bot PR still needs the owner's genuine formal `APPROVED` review on the exact head, exactly as today, and the agent
never submits, simulates or substitutes it.

## Context

Routine approval is redundant in two cases: the founder (or an agent acting under the founder's delegated authority) authored the PR, and
a dependency bot produced a narrow, mechanically checkable update. The existing classes already treat the first as Class A (no formal
approval). Class B (verified dependency bot) still required the owner to click Approve on every bump, which blocks routine maintenance
without adding an independent control: the control that matters is independent review plus validation at the exact head.

## Decision

An approval exception is **not** a CI exception, a review exception or a merge-governance exception. `CI_FAILED`,
`CI_UNAVAILABLE_EXTERNAL` and the no-hosted-CI procedures are separate and unchanged. Every earlier criterion stays: eligibility, the
non-exempt categories, identity verification, exact-head review, validation, base synchronization and GitHub-enforced protection.

1. **Founder / Repository Owner exception.** A PR created directly by the founder or repository owner (`Chisanan232`), or a routine
   engineering PR by an explicitly authorized coding agent acting under the founder's delegated authority, needs no additional human
   approval solely to satisfy a routine PR approval requirement. This is today's Class A. Agents use the owner's token, so no new class or
   agent identity layer is added. Known limit: the token proves the account, not who typed. It still needs independent semantic review,
   regression validation, security checks, repository-specific engineering requirements and the merge gate.
2. **Automated Dependency Maintenance exception.** Once effective (see Staged rollout; not before), a PR by an authorized dependency
   bot (Dependabot, Renovate) may be merged autonomously by an authorized maintenance agent without routine human approval when **all** hold: the update is within authorized
   maintenance scope; the PR is synchronized with its latest target base; no unresolved conflicts; existing functionality, architecture,
   design, API contracts, security boundaries and performance are preserved; all applicable validation passed; independent semantic
   review was completed against the exact final head SHA; all blocking findings are resolved; no material product, architecture,
   security or governance decision is required. A formal GitHub `APPROVED` review is **not** an additional requirement unless GitHub
   enforces it or a higher-priority repository policy does.
3. **Evidence rule.** Independent review evidence may come from an authorized human or an independent coding agent. An automated review
   service is accepted in principle but is unsupported until the gate recognizes such a reviewer role; until then it is not evidence. It
   must state affirmative, evidence-based conclusions on compatibility, regressions, security, architectural integrity and
   final integration state. A generic no-findings comment, a successful tool run, green CI or the implementation agent's own review is
   insufficient on its own.
4. **Non-exempt (always the existing route, never this exception):** changes to approval or governance policies; material
   architectural or product design changes; security-sensitive changes needing a designated reviewer; credential, IAM, payment or
   production authorization changes; release or deployment operations that need explicit founder approval; contributions from
   unauthorized external parties.
5. **Enforcement.** Never fabricate an approval record or bypass a GitHub-enforced protection (a repository that genuinely requires a
   review, `REVIEW_REQUIRED`, still blocks). Ownership and delegation are verified from trustworthy identity and authorization evidence,
   never from a commit author name or email alone. Routine autonomous maintenance is not blocked solely by the absence of a redundant
   human approval once every independent review and validation requirement is met.

### Design of the bot path (to be implemented in the gate and runner)

Class B keeps today's identity checks (bot flag, login, bot branch, same-repository head, bot-only commit authors, dependency-file scope)
and gains a second approval basis, `approval_basis` = `owner-approval` | `maintenance-exception`. The exception basis is accepted only
when all of these hold, each checked by the gate and re-checked by the runner:

- pinned bot account numeric ids and a `Bot` user type;
- every commit verified-signed with a bot author;
- narrow file set: lockfiles and version manifests; `package.json` only when its scripts are unchanged; `Dockerfile`,
  `.pre-commit-config.yaml` and `mise.toml` keep the owner-approval route;
- not a provable major bump (Dependabot `update-type` metadata; for Renovate the reviewer judges it);
- `reviewDecision` is not `REVIEW_REQUIRED` and the merge state is not `BLOCKED`;
- behind-base 0, no conflicts, review threads resolved, no `CHANGES_REQUESTED`;
- a review record bound to both the exact head and `base_sha`: the existing `OWNER-MERGE-REVIEW` line (PASS, `blocking=0`, an
  independent allowlisted role id), a mandatory `OWNER-MERGE-PROVENANCE` line, and one new line

  `OWNER-MERGE-MAINTENANCE-REVIEW head=<40hex> base_sha=<baseRefOid> reviewer=<same role> compatibility=PASS regressions=PASS security=PASS architecture=PASS integration=PASS scope=dependency-maintenance decision_required=none`.

For Class A the gate will also print an advisory `non_exempt_paths_touched` fact (workflows, CODEOWNERS, bot configs, the gate, runner and
policy files). It changes no verdict.

### What the gate can check and what stays judgment

Gate-checkable: author and bot identity, signatures, file scope, update type where metadata exists, base currency, conflicts, threads,
`reviewDecision`, record presence and binding to head and base. Judgment, recorded in the review and not provable from GitHub:
compatibility, behavior and API preservation, security boundaries, whether a decision is required, and whether the reviewer really was
independent.

## Staged rollout

| Stage | Change | Effect |
|---|---|---|
| PR 1 | Runner parity tightening | none for approval |
| PR 2 (this ADR and the canonical text) | Documentation only | **none**; bot PRs still need the owner's formal `APPROVED` review |
| PR 3 | Gate exception path (`approval_basis`, new record line, advisory fact) | gate can print the pinned merge for an eligible bot PR |
| PR 4 | Runner relaxation and skill flips (`bot-pr-maintainer`, `pr-health-check`) | exception live once the owner reinstalls the runner |

### Open design points for PR 3 and PR 4 (found in review; must be closed before the exception can go live)

- `package.json` "scripts unchanged" needs a blob comparison; the gate has only file paths today.
- `DEP_FILES` also matches `pyproject.toml`, `Cargo.toml`, `pom.xml` and `build.gradle(.kts)`, which can carry build or executable
  configuration. The exception must use an explicit allowlist (lockfiles plus a version-only manifest check), not `DEP_FILES`.
- The "no major bump" guard depends on Dependabot `update-type` metadata whose source is unspecified and on reviewer judgment for Renovate;
  consider limiting Renovate to lockfile-only updates until a metadata source exists.
- Decide whether `base_sha` is also required on the generic `OWNER-MERGE-REVIEW` line (as the controlled review line already does), so
  the existing line's reviewer is bound to the base as well as the head.
- Runner re-checking is design only until PR 4.
- Documents that still state the absolute owner-approval rule and must be updated when PR 3 and PR 4 land:
  `docs/OWNER-MERGE-EVIDENCE-RECORDER.md`, `docs/OWNER-MERGE-AUTONOMY.md`, `docs/OWNER-MERGE-TRUSTED-ALLOW-HANDOFF.md`,
  `docs/OWNER-MERGE-ASK-FIRST-HANDOFF.md`, `docs/OWNER-MERGE-ACCEPTANCE-LEDGER.md`, the gate's `AWAITING_BOT_APPROVAL` message, ADR-0014.

## Risks

- **Permission laundering.** The review lines are posted under the owner's token, so the same account can write a record and merge.
  The record is self-attested process evidence, as for Class A today; it is not proof of independence. Mitigations: the exact head and
  base binding, the role allowlist, provenance, and later audit of the evidence trail.
- **Supply chain.** A malicious or compromised dependency update passes mechanical checks. Mitigations: narrow scope, no major bumps,
  signed bot commits, validation at the exact head, reviewer judgment on the changelog and transitive impact.
- **Review-to-merge window.** The base can move after the review; the behind-base recheck at merge time is the only mitigation. A stale review
  line on a head that was pushed over is neutralized by head pinning.
- **Compromised bot account.** A compromised bot with signed commits passes every mechanical check; the exception then rests on the
  reviewer's judgment of the changelog and transitive impact.
- **Identity spoofing.** A look-alike account or forged commit author. Mitigation: numeric ids, `Bot` type and signature checks, never
  names or emails alone.

## NOT_VERIFIED

- Whether Dependabot and Renovate commits in these repositories are verified-signed.
- The bot accounts' numeric ids (to be pinned from GitHub, not from this text).
- The exact format of Dependabot `update-type` metadata as exposed to the gate.
- Whether `baseRefOid` tracks the current base reliably between review and merge.
- The live behavior of the relaxed runner (not built yet).
