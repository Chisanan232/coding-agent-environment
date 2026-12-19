# ADR-0024: PR Approval Exceptions (Owner-Delegated and Automated Dependency Maintenance)

## Status

Accepted for this repository, **effective in stages** (founder directive, SPE-262 policy item). Amends the approval rule of ADR-0014
(PR classes) and `docs/OWNER-MERGE-WORKFLOW.md`; it replaces neither. **Stages 1-2 are text only and stage 3 (the gate side, `scripts/owner-merge-gate.py`) is implemented. The maintenance exception is
still NOT in effect**: the gate only reports a qualifying bot PR in `facts.maintenance_exception_eligible`; its verdict, `AWAITING_BOT_APPROVAL`, `approve_command`
and exit code are unchanged until the runner change (PR 4) lands, `RUNNER_SUPPORTS_MAINTENANCE` is flipped with it and the owner
reinstalls the runner. Until then a bot PR still needs the owner's genuine formal `APPROVED` review on the exact head, exactly as today, and the agent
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
| PR 3 | Gate exception path (`approval_basis`, new record lines, advisory fact) | **implemented, inert**: the gate reports eligibility only; no verdict changes |
| PR 4 | Runner relaxation and skill flips (`bot-pr-maintainer`, `pr-health-check`) | exception live once the owner reinstalls the runner |

### Design points closed in PR 3 (gate side)

- **File scope.** An explicit allowlist (lockfiles plus `package.json`), not `DEP_FILES`. `package.json` is compared blob-to-blob against
  the merge base and may change only version strings of existing `*dependencies` entries; this is stricter than "scripts unchanged"
  because `bin`, `overrides` and URL specs also execute or redirect. `go.mod`, `requirements*.txt`, `pyproject.toml`, `Cargo.toml` and the
  other manifests keep the owner route.
- **Commit authenticity (security review M1).** GitHub's `verified` attests the signer, not the author, and author fields are
  caller-controlled. Every commit must therefore be authored by the one bot (type Bot) AND have `committer` `web-flow` (GitHub's own API
  identity, which is what signs Dependabot's API commits); anything else, including a missing committer, takes the owner route. Renovate
  is accepted only on the same terms (a Renovate setup that signs with its own key takes the owner route).
- **Major bump.** Dependabot's `update-type` is read from the signed bot commit message (a human cannot edit it, unlike the PR body);
  anything but patch or minor, or missing metadata, is not eligible. Renovate is limited to lockfile-only updates.
- **`base_sha`.** It is bound on the maintenance line and compared with `baseRefOid` and the live base tip. The generic
  `OWNER-MERGE-REVIEW` line stays head-only: extending it would break every existing record and the runner's parser (PR 4 scope).
- **Affirmative evidence (M2).** A second line, `OWNER-MERGE-MAINTENANCE-EVIDENCE` (at most 16 KiB), carries one sentence per dimension.
  The gate enforces exactly: at least 40 characters and 6 words, at least 5 distinct words and 3 beyond a stop-word list, no sentence
  repeated across dimensions, and each sentence must name something from this PR (a dependency name or version from the signed commit
  metadata, a changed path or file name, or a head/base short sha of 7+ hex characters). It does not and cannot check that the sentence is
  true or meaningful: a reviewer can still cite a name and write nothing of substance. That judgment is self-attested.
- **Hosted CI (L1).** At least one `SUCCESS` check, none failing or pending. The gate holds no branch-protection data; a missing or
  failing required check makes GitHub report `BLOCKED`/`UNSTABLE`, and the exception requires `CLEAN`/`HAS_HOOKS`.
- **Version ranges (L3).** `package.json` specs must be plain numeric ranges (`^1.2.3`, `~1.2`, `1.x`, `>=1.2.3`); `latest`, `*`, tags,
  URLs, paths, aliases and compound ranges are refused, in the old and the new value.
- **`non_exempt_paths_touched`.** Advisory fact for class A (no verdict change); for the exception any such path forces the owner route.
- **Not in effect.** `RUNNER_SUPPORTS_MAINTENANCE` is `False`: the gate reports eligibility and changes nothing else. When `True` (PR 4) a
  PR on this basis passes only through the installed, enrolled runner (`MAINTENANCE_EXCEPTION_REQUIRES_RUNNER` otherwise).
- **Class A output.** `non_exempt_paths_touched` is the only new fact for existing PR classes and appears only when such a path is
  touched; the differential test asserts exactly that.

### Preconditions for PR 4 to flip `RUNNER_SUPPORTS_MAINTENANCE`

1. The runner re-checks every condition above at merge time, independently of the gate, with its own tests and mutation run.
2. A founder decision on lockfile content (see accepted risks): a `resolved`-host allowlist and integrity requirement, or explicit
   acceptance of their absence.
3. Founder confirmation that agent review evidence may substitute for the owner's formal approval on bot PRs, and the accepted residual
   risks below.
4. Numeric bot account ids pinned from GitHub, or an explicit decision not to.
5. The documents listed below updated, and the owner reinstalls the runner.

### Accepted and open risks (security review of PR 3)

- **M1, ACCEPTED pending founder:** committer `web-flow` plus a verified signature does not prove who triggered the commit. A writer who
  can use the Contents API with a custom author can still produce a `web-flow`-signed commit that names the bot as author; the other
  conditions (file allowlist, version-only manifests, evidence, CI) are what bound the damage.
- **M3, OPEN:** no lockfile content is inspected. A lockfile may redirect `resolved` URLs to another host or drop integrity hashes, and the
  exception does not notice; a `resolved`-host and integrity-added check was judged not safe to build in this PR (lockfiles exceed the
  bounded blob read and each ecosystem has its own format). Renovate has no major-bump guard, only the lockfile-only scope. A `0.x`
  minor bump may be breaking. Reviewer judgment is the only control for all three.
- **Self-attestation:** the review record is posted under the owner's own token; it is process evidence, not proof of independence.

### Open design points for PR 4

- Runner re-checking of every condition above; until then the exception is design only on the runner side.
- Pin the bots' numeric account ids (not done: the gate checks `type` Bot, login, committer `web-flow` and GitHub's signature verification).
- Supporting a human reviewer role, and an automated review service, as evidence sources.
- Documents that still state the absolute owner-approval rule and must be updated when PR 4 lands:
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
- The bot accounts' numeric ids (to be pinned from GitHub, not from this text); PR 3 does not use them.
- The Dependabot `update-type` commit-message format against live PRs (PR 3 is tested against the documented format only).
- Whether `baseRefOid` tracks the current base reliably between review and merge (PR 3 additionally compares the live base tip).
- The live behavior of the relaxed runner (not built yet) and of the gate path against a real Dependabot PR.
