# Owner-operated merge workflow

Reduces the repeated work around a merge without changing who authorizes it. See
`docs/adr/0013-owner-merge-safety-gate.md` for the layers (GitHub permission, GitHub
protection, host authorization, gate verdict).

## Per pull request

1. The author finishes the PR and records an independent review at the final head. The
   reviewer is a separate context, never the author or coordinator:

   ```bash
   python3 scripts/owner-merge-gate.py evidence-line --head <full sha> \
       --reviewer claude-independent-agent --harness claude --session <review subagent or session id>
   # post the printed lines (the record plus its provenance line) as one PR comment with `gh pr comment`
   ```

2. Gate it (read-only):

   ```bash
   python3 scripts/owner-merge-gate.py check --repo OWNER/REPO --pr N --owners <owners>
   ```

   - `PASS` (exit 0) prints the `merge_command` and its `executor`: the owner-merge-runner when it is installed, allowlisted and host-allowed (ALLOW), otherwise the pinned `gh pr merge` (ASK). See `OWNER-MERGE-ENTRYPOINTS.md`.
   - `WAIT` (exit 2): CI pending or mergeability unknown. Run it again.
   - `ERROR` (exit 3): `gh` or the network failed. Fix that first; do not loop.
   - `REFUSE` (exit 1): read the reason codes and fix the cause; never reclassify a failure.

3. Run the printed command. The host decides whether the agent may run it:
   - If it is allowed, the agent runs it and then runs `verify` (below).
   - If the host denies it, the denial stands. Run the same printed command yourself in the
     session with the `!` prefix (`! gh pr merge N --repo R --merge --match-head-commit <sha>`),
     or retry it from `/permissions` > Recently denied. Do not have the agent reroute it.

4. Verify the result, read-only:

   ```bash
   python3 scripts/owner-merge-gate.py verify --repo OWNER/REPO --pr N --head <reviewed sha>
   ```

   `VERIFIED` means the merge commit exists, has the reviewed head as a parent and is on the base.
   Update the ticket only after this, then release only worktrees and branches this task owns.

## Several PRs

```bash
python3 scripts/owner-merge-gate.py queue --repo OWNER/REPO --prs 5,6,7 --owners <owners>
```

prints each verdict in order and one runnable command. After a merge, every other PR is
behind the base: update it, re-review at its new head, and run `check` again. Lockfile PRs
therefore merge strictly one at a time.

## External CI unavailable

Only with a verified billing, quota or outage cause: run the full local equivalent, post
`OWNER-MERGE-CI-UNAVAILABLE head=<sha> cause=<billing|quota|outage> local_equivalent=PASS`,
and pass `--ci-unavailable`. Any genuinely failing check still refuses.

With `cause=billing` only, a failed or cancelled GitHub Actions job that GitHub refused to start for billing is not treated as a
genuine failure. Every failed check must qualify, otherwise the PR is `CI_FAILED` as before:

- It is a completed `CheckRun` of this repository's Actions (`detailsUrl` is `.../actions/runs/<run>/job/<job>`) on the exact head,
  concluded `FAILURE` or `CANCELLED`, confirmed by the check-run API (GitHub Actions app, same head and name) and the job API.
- The job executed zero steps (steps empty or all `skipped`).
- Its check-run annotations contain "recent account payments have failed or your spending limit needs to be increased"; or it is
  `CANCELLED` and its annotation says the strategy was canceled because job `X` failed, where `X` is exactly one billing-annotated,
  zero-step job of the same workflow run. A cancelled sibling of a real failure refuses.
- Anything else refuses: a job that ran a step, a non-Actions check (for example SonarCloud) that is not successful, a missing,
  truncated (100 or more) or unrecognised annotation, any API error or unexpected shape, or a record for another head or another
  cause (the latest record at the head must be `cause=billing`; `quota` and `outage` keep the old behaviour where any failed check
  refuses). Pending checks still `WAIT`, and any non-failed check must be successful.

The waived jobs stay `FAILURE`/`CANCELLED` in `facts.ci_unavailable_checks` (name, conclusion, job id, reason) and `facts.ci_verdict`
says `NOT_A_CI_PASS`: the verdict records that the local-equivalent evidence stands in for jobs that never ran, not that CI passed.
If the waiver is declined, `facts.ci_unavailable_refused` lists why. The record and flag are supplied by the authenticated
identity, so the gate bounds what the record can cover; it does not independently verify the billing cause beyond GitHub's own annotation.

### One eligibility policy for billing-blocked hosted jobs (SPE-259)

The gate decides whether a hosted job may be waived; the runner (when it is the executor) applies the same hosted-side proof plus the structured local evidence. Both require, for every non-successful entry of a waived check:

1. a GitHub Actions `CheckRun` of this exact head SHA (job id, run id, head and app `github-actions` match; no other app publishes the same name);
2. a completed job with zero executed steps and, in the runner, no runner assigned (the gate also accepts a cancelled matrix sibling of exactly one billing-blocked job of the same run);
3. GitHub's billing annotation on that job (the runner reads `check-runs/<id>/annotations?per_page=100`; missing, empty, truncated or unrecognised annotations prove nothing);
4. for the runner, fresh local-equivalent evidence pinned to the head (`LOCAL_EQUIVALENT_PASS`, every check `exit_code` 0, within `max_evidence_age_hours`).

Local coverage is declared by the repository's runner allowlist entry, never by a fabricated hosted check name: with `required_local_checks` the complete local record covers any such hosted job whose OS label (`macos`, `ubuntu`/`linux`, `windows`) this host can cover (local evidence is recorded on this machine); without it, the older exact rule applies and the hosted check name must be listed in the evidence. A hosted job that executed (any step, any runner), a `TIMED_OUT`, `NEUTRAL`, `ACTION_REQUIRED` or in-progress verdict, a required check missing from the rollup, a failing local check and a stale or wrong-head record all still refuse, and independent review and branch protection are unchanged. Waived jobs are reported as `CI_UNAVAILABLE_EXTERNAL` and `local_equivalent`, never as a hosted PASS.

### Hosted equivalents for another platform (`hosted_equivalents`, SPE-259 option A)

A hosted job whose OS label this host cannot cover (for example `test (ubuntu-latest)` on a macOS host) is never covered by host-local evidence. The owner can approve, per repository only (nothing is enrolled by default), an exact mapping from the hosted name to local checks that really ran on the required platform:

```json
"hosted_equivalents": {"test (ubuntu-latest)": {"checks": ["linux-test"], "platform": "linux", "arch": "x86_64"}}
```

- The entry is valid only with `local_equivalent_ci: true`; every mapped check must also be in `required_local_checks`; a name that carries an OS label can only map to that label's platform (`darwin`, `linux`, `win32`).
- A mapping decides alone: every mapped check must be present, passing, fresh, at the exact head and have recorded exactly the required `platform`. Evidence without a recorded platform counts as the evidence host's own platform. There is no fall-through to the unmapped routes.
- The hosted side is unchanged: the job must be a never-started, billing-annotated job at the exact head; an executed failure is `CI_FAILED`. The result is reported `CI_UNAVAILABLE_EXTERNAL` with `local_equivalent`, never a hosted PASS.
- Platform proof comes from the recorder, not from the agent: the owner's `local-first-ci.json` check declares `"platform": "linux"` and its program must be an absolute path outside the worktree. The recorder gives that check a fresh `OWNER_MERGE_PLATFORM_NONCE`; the owner's wrapper prints `OWNER-MERGE-PLATFORM <nonce> linux` from inside the Linux environment (value from `uname -s` in the same container that runs the tests; the test command never receives the nonce). Without that line the check is recorded failed (exit 126). `evidence` copies the proven platform into `local_ci.checks[].platform`.
- A repository with a mapping must use signed evidence (`require_signed_evidence` with an `evidence_key_file`): the platform field is only as trustworthy as the file that carries it. The mapped route also needs an explicit recorded platform; unlabelled evidence is never accepted for it.
- The wrapper must print the probe line itself and must not forward `OWNER_MERGE_PLATFORM_NONCE` into the repository's test processes (for example no `docker run -e OWNER_MERGE_PLATFORM_NONCE`); anything that receives the nonce can forge the platform.
- A hosted name that names several platforms (a matrix label) is covered only when the evidence platform matches every label.
- CPU architecture (optional `"arch": "x86_64"|"aarch64"`, only with `platform`): GitHub's `ubuntu-latest` is x86_64, so an aarch64 container is not evidence for it. A mapping that declares `arch` is covered only by checks whose evidence records exactly that `arch`; missing or different arch is "architecture mismatch" (no host fall-back), and the runner reports it in the refusal reasons. A hosted name with an architecture token (`arm`, `arm64`, `aarch64`, `x64`, `x86`, `amd64`, as whole tokens) cannot map to the other architecture. Mappings and evidence without `arch` behave exactly as before and the recipe digest is unchanged; the owner decision is now that **`ubuntu-latest` requires x86_64**, enforced when the mapping declares `arch: x86_64`. A mapping without `arch` (including any enrolled before this change) stays architecture-agnostic and still accepts aarch64 evidence until it is re-enrolled with `--arch x86_64`; re-enrol such a mapping to get the requirement. The enrol script refuses to drop or change a declared `arch`.
- Architecture proof: the trust-file check declares `"platform": "linux", "arch": "x86_64"` and the wrapper prints the four-token line `OWNER-MERGE-PLATFORM <nonce> <platform> <arch>` from inside the environment, with `arch` from `uname -m` there normalised (`arm64`->`aarch64`, `amd64`->`x86_64`). The recorder requires platform and arch to equal the declared ones; a three-token line, another arch or any other nonce-bearing line records the check failed (exit 126). `evidence` copies the proven arch into `local_ci.checks[].arch`, and the gate and `evidence` command compare it with the trust file like the platform. Emulated x86_64 (`docker run --platform linux/amd64`) counts as genuine x86_64 execution when the probe inside that container says so; it is slow.

Incompatibility is detected before a merge command is printed: when the gate waived hosted jobs and the runner would be the executor but the repository's allowlist entry lacks `local_equivalent_ci`, `check` refuses with `RUNNER_CI_POLICY_INCOMPATIBLE` (resolver `owner_enrolls_local_equivalent_ci`). Repositories that enrolled `local_equivalent_ci` with `required_local_checks` (Circinus, circinus-sdk, Local Agent) follow the new route; repositories with an exact-name mapping keep it.

The same early check covers a SKIPPED required check (SPE-590): the gate counts a skipped check as green, the runner never does unless the repository enrolled `local_equivalent_ci` and a same-named local pass exists. When the runner would be the executor and the allowlist is not enrolled, the gate refuses with `RUNNER_SKIPPED_REQUIRED_CHECK_UNCOVERED` (ASK `owner_enrolls_local_equivalent_ci`) and names the one missing proof, instead of printing PASS and letting the runner refuse. For a repository that IS enrolled (`local_equivalent_ci`), the gate also checks up front that a passing command of exactly the skipped check's name is in a posted `OWNER-MERGE-LOCAL-CI` record for this head and otherwise refuses once with `RUNNER_SKIPPED_REQUIRED_CHECK_NO_LOCAL_PASS` (SPE-595; typically the record predates the trust entry that names the check, so it must be recorded again). It is advisory and only adds a refusal; the runner still verifies the evidence. A printed `--admin` carries an `admin_rule` field: it comes from `standing_admin_targets` in the local-first trust entry (the base is listed there), and is unrelated to `NO_CI_EVIDENCE`, which stays a refusal in both paths.

**Unavailable SonarCloud (SPE-592, FOUNDER-20261228-MERGE-GATE-REFORM).** In a private repository a non-required CheckRun named exactly `SonarCloud Code Analysis` whose every entry is completed with conclusion CANCELLED, TIMED_OUT or STALE did not produce a result: the gate does not count it as `CI_FAILED` or `MERGE_STATE_NOT_CLEAN`, the runner exempts it, and both report it as NOT_VERIFIED (`facts.not_verified_checks`, a runner note), never as a pass. A FAILURE (a real quality-gate finding), a pending or StatusContext entry, a required Sonar check, a public repository or an unreadable visibility keep blocking. `tests/test-owner-merge-gate.py` `SonarUnavailableParity` pins the same decision from the gate and the runner for every case. SPE-594: the gate takes that row out of the rollup once (`rollup_without_unavailable_sonar`), so it also cannot defeat the billing waiver or make the zero-check paths (a posted CI-UNAVAILABLE record, no-hosted-ci, local-first) unreachable; the evidence-line controlled-review check uses the same filtered rollup.

GitHub reports `mergeStateStatus` UNSTABLE while a non-required check has failed. When the billing waiver covers every failed check and nothing is pending, the gate treats that UNSTABLE as explained (`facts.merge_state`) and does not refuse on it; any other merge state (BLOCKED, DIRTY, BEHIND, unrecognized) and any failure the waiver does not cover still refuse.

## Canonical gate flags per CI class (SPE-600)

`--ci-unavailable` and `--ci-exception` are different paths. They read different records and one never stands in for the other.
Run `check` with the flags in this table. `--owners` must contain the repository owner (organization or user), or the gate
refuses `UNAUTHORIZED_REPO`; list nothing else to make a path match. Separately, the PR class comes from the authenticated `gh`
user, not from `--owners`: class A needs the PR author to be that user. For an organization repository `--owners` names the
organization while the authenticated user is a person.

| CI class | Flags | Record the gate needs | Never accepts (for a base not listed in the entry's `standing_admin_targets` or `standing_normal_targets`) |
|---|---|---|---|
| Hosted CI green | `check --owners <owner>` | review comment | any waiver |
| CI exists but Actions could not start for billing (completed FAILURE or CANCELLED jobs with zero steps and GitHub's billing annotation) | `check --owners <owner> --ci-unavailable` | `OWNER-MERGE-CI-UNAVAILABLE head=<sha> cause=billing local_equivalent=PASS` | a job that ran a step, a pending or queued job, a non-Actions failure, the trust file or an `OWNER-MERGE-LOCAL-CI` record |
| Quota or outage (`cause=quota` or `outage`) | `check --owners <owner> --ci-unavailable` | the same record with that cause; only with an empty rollup | any failed check (`CI_FAILED`) |
| Head carries a skip directive (`[skip ci]`, `[skip actions]`, `skip-checks: true`, ...) in a repository with a local-first trust entry (a public repository only with `public_ok`) | `check --owners <owner> --ci-exception` | `OWNER-MERGE-LOCAL-CI` record from the recorder plus the trust entry | any hosted check that ran, failed or is pending; an `OWNER-MERGE-CI-UNAVAILABLE` record |
| Repository with no workflows | `check --owners <owner> --ci-exception` | `OWNER-MERGE-CI-EXCEPTION basis=no-hosted-ci` | a repository that has a workflow directory |

A queued run with no runner and no annotation is neither unavailable nor failed: it stays `CI_PENDING` until it completes. The one
exception is a base listed in `standing_admin_targets`, where a run queued unchanged for 2 hours goes to the local-first basis
(see the standing admin merge section below). For a base listed in `standing_admin_targets` or `standing_normal_targets`,
`--ci-exception` also covers a billing-annotated zero-step failure with only the `OWNER-MERGE-LOCAL-CI` record as evidence.
`standing_normal_targets` never prints `--admin` and has no queue-stall rule.

`tests/test-owner-merge-gate.py` `CanonicalFlags` pins, for an entry with no standing targets, that `--ci-unavailable` ignores the
local-first basis and that `--ci-exception` does not accept a billing record for failed checks.

## A required check cancelled before it ran a step (SPE-603)

The gate reports a completed `CANCELLED` required check as `CI_FAILED`, and that stays true: nothing is waived. On 2026-12-31 the
`macos-15` check `native-resource-wire` of this repository concluded `CANCELLED` with zero steps on the first attempt for PRs #482,
#483 and #485 (PR #482 needed a second rerun, #484 passed first time); every rerun that ran its steps passed. The agent may rerun
such a check itself instead of waiting or asking:

1. Confirm no step ran: `gh run view <run-id> --json jobs` shows the job `cancelled` and its `steps` list empty (zero steps ran,
   the same evidence rule the billing waiver uses). A job with any executed step, failed or cancelled mid-run (a timeout, a hung step),
   is a real failure: reproduce it, never rerun it into a pass.
2. `gh run rerun <run-id> --failed`, then wait for the attempt to finish; the same exact head and its review stay valid.
3. Run `owner-merge-gate.py check` again. Only a genuinely green required check, on the attempt that ran its steps, lets the merge
   proceed. A repeated cancellation after several reruns is a runner-capacity problem to report, not a pass.

## Standing admin merge for an approved personal repository

The owner may authorize standing CI substitution for a private repository they
personally administer. In the owner-controlled local-first recipe, set
`standing_admin_targets` to exact, authorized integration refs. The separate
version-branch policy still applies. The approval belongs to the repository
and listed targets. Each merge still needs evidence tied to its exact PR,
head, base and recipe.

1. Run the full configured local recipe with `owner-merge-local-ci.py record`
   in a clean worktree at the current head. Include the applicable test suite,
   lint, type checks and security checks. Retain the command logs and their
   digests. Post the recorder output according to the local-first instructions.
2. Obtain a clean independent review of the exact head and resolve blocking
   findings. Run `owner-merge-gate.py check --ci-exception`. Where the standing
   rule applies, the local record supplies the technical evidence and the
   owner’s policy supplies the authorization. A separate per-PR approval
   marker is unnecessary.
3. Use the single command printed by the gate after native host authorization.
   A qualified substitution selects the exact-head, direct GitHub CLI admin
   merge. A successful hosted pipeline follows the normal merge path. Verify
   the merge parent, target and actual merged state in a separate call.

## Standing local validation with a normal merge

An owner may separately authorize a private organization repository for local
validation followed by the ordinary merge command. Add exact refs to
`standing_normal_targets` in that repository's existing `local-first-ci.json`
entry. This setting is distinct from `standing_admin_targets`; it never grants
or prints `--admin`. The gate requires the authenticated user to have active
organization-admin membership and repository `ADMIN` permission, an owner
authored PR, an exact listed base, the existing fresh local evidence and review,
and the ordinary clean/mergeable state. GitHub branch protection and required
formal reviews continue to apply, and a blocked ordinary merge remains refused.

The standing path accepts an empty check rollup only when neither the base nor
head has workflow files, the PR file inventory is complete, and GitHub reports
zero Actions runs for the head. It also accepts the existing billing waiver only
when every failed check is authoritatively a GitHub Actions job with zero steps
and GitHub's billing annotation. A real or pending job, unknown job/quota
evidence, stale or mismatched local evidence, or a changed PR/base during
evaluation refuses or waits. Reports keep hosted checks as `NOT_RUN` or
`BILLING_BLOCKED_NOT_RUN`; local-equivalent evidence is never described as a
hosted CI pass. The repo must still use the normal merge path: no runner
enrollment or admin exception is implied. If the repository is already enrolled
in the owner-merge-runner, this basis refuses and asks for hosted CI; it does not
route around the runner's validation contract.

Hosted CI that ran and genuinely failed still blocks. The gate requires
affirmative hosted evidence before substituting local results and reports the
hosted state separately. Healthy pending CI and ambiguous evidence remain
pending. A GitHub rule or native host refusal applies to the printed command.
The standing rule preserves formal review gates and any separate deployment or
release authorization.

## Repository with no hosted CI (legacy approval outside standing scope)

A repository that defines no CI workflow at all (its `.github/workflows` directory does not exist) can never report a check, so
`NO_CI_EVIDENCE` would block every PR. When the founder has approved the exception for a named PR, post, as the authenticated
user and in a comment that also states the actual local validation and review evidence (commands, revision, exit status, test
counts, review verdict, what was not run),
`OWNER-MERGE-CI-EXCEPTION head=<sha> basis=no-hosted-ci local_equivalent=PASS` (`owner-merge-gate.py ci-exception-line --head SHA`
prints it) and pass `--ci-exception`. The gate accepts it only for that exact head, with zero checks on the head, when the
workflows directory is absent at both the base branch and the reviewed head (a 404 in gh's own error text; a successful answer, empty
output, a rate limit, a 5xx or anything else counts as "has workflows"), the PR changes no file under `.github/workflows/` (an unknown or
truncated file list refuses), and with a clean review record. It speaks for GitHub Actions only: an external CI app that has not
reported yet looks the same as no CI. The record and the flag are both supplied by the authenticated identity, so the gate cannot
verify the founder's per-PR approval; it bounds what the record can cover, it does not make it independent. Checks that
ran and failed or are pending still refuse or wait. It records that local evidence stands in for CI; it is not a CI pass and is
never reported as one. It does not replace `--ci-unavailable`, which is for a verified external outage of CI that exists.

## Private repository whose head skips hosted CI (local-first basis, SPE-135)

A private repository can have workflows and still show an empty check rollup: the head commit message carries a GitHub skip
directive (`[skip ci]`, `[ci skip]`, `[no ci]`, `[skip actions]`, `[actions skip]` or a `skip-checks: true` trailer), so no Actions run
exists for it. An empty rollup is never evidence by itself, and neither `--ci-unavailable` (a billing, quota or outage cause) nor the
no-hosted-ci exception (no workflows directory) fits. The local-first basis is the third, separate one. It is not a CI pass.

Owner-approved trust file, installed by the responsible agent (the founder ratified this on 2026-11-04: human authoring is not an acceptance requirement). The agent installs only content the owner approved, with mode 0600 in a 0700 directory, preserves unrelated entries, and validates it with the gate's own loader before first use. It runs as the same OS user, so the file is a record of approved commands, not a barrier against the agent; the independent review and the pinned/not_covered lists carry the control: `~/.config/coding-agent-environment/local/local-first-ci.json`
(loaded with the same checks as the version-branch policy: fixed directory, no symlink, caller-owned, not group/world-writable, 64 KB,
duplicate keys rejected). Per repository: `checks` (`name` + `argv`, in order), `max_age_hours` (1 to 168, default 24), `pinned_paths`
(globs whose change is not covered unless explicitly opted into controlled project-script updates), optional `controlled_script_paths`
(globs only beneath `scripts/`; each changed pinned path must match one), `env` (optional fixed environment variables; known redirect keys
such as `GIT_*`, `PYTHON*`, `PATH`, `LD_*`, `CARGO_*` and `NPM_*` are refused, a denylist and not proof that no other variable
matters; check names must also map to distinct log file names) and `not_covered` (what a local run cannot prove, for example hosted
windows or ubuntu matrix legs).

1. The owner commits with a skip directive. 2. `scripts/owner-merge-local-ci.py record --repo R --pr N --base B --worktree PATH` runs
exactly the owner's argv in a clean worktree (no shell) and prints one `OWNER-MERGE-LOCAL-CI {json}` line; run the heavy suite through
the heavy-lane wrapper. 3. Post that line unedited and unfenced as the authenticated user, plus an independent `OWNER-MERGE-REVIEW`
record. For a controlled script update, the reviewer records the current base commit and recipe digest as described below. 4.
`owner-merge-gate.py check ... --ci-exception`.

`--ci-exception` only states intent; the owner-controlled trust file is the authorization. The standing project-work decision permits
the reviewed source change without a new per-PR founder authorization; it does not grant new CI, production, credential or release authority.
The gate refuses unless all hold: the repo is in the trust file;
it is private; the rollup is empty; GitHub reports no Actions run for the head; the head commit has a skip directive; the PR changes no
`.github/workflows/**` file and changes no pinned path except a pinned path explicitly matched by `controlled_script_paths`; its file
inventory is complete and lists fewer than 100 files; the latest visible record for this head is by the
authenticated user, not edited and not minimized; its repo, PR, base, head and base commit (against the compare merge base) match;
its commands and its `env` map equal the configured ones exactly, in order; every exit code is 0; it finished no more than 60 seconds in the future,
within `max_age_hours`, and no later than the comment's server-side creation time; and a clean review record exists. A recorded
non-zero exit at this head is `LOCAL_CI_FAILED` (DENY) and a later pass does not override it. An empty rollup with no skip directive, or
any Actions run for the head, is `CI_PENDING`. Record schema 1 now carries a top-level `env` object (the owner's `env` only); a record without it is `LOCAL_CI_MALFORMED`. On success the facts carry `ci_exception=local-first`, `hosted_checks=NOT_RUN`,
`ci_verdict=NOT_A_CI_PASS: LOCAL_EQUIVALENT_PASS`, `local_ci_digest` and `not_covered`.

Controlled source updates are opt-in per repository through `controlled_script_paths`, whose patterns are restricted to `scripts/`,
and optionally `controlled_package_scripts`, an exact path map whose only accepted value is `["test"]` (for example
`{"package.json":["test"],"desktop/package.json":["test"]}`). A package path must be a normalized exact `package.json` path; globs,
traversal, lifecycle scripts and every other package script key are refused. Every changed pinned path must match one of the explicit
controlled opt-ins and `pinned_paths`. For a mapped package manifest, the gate reads only its base/head Git blobs by immutable object
identity, rejects a blob larger than 64 KiB, and requires strict UTF-8 JSON with no duplicate keys or non-standard numbers. Both
manifests must have a non-empty string `scripts.test`; their only semantic difference may be that value, with all other JSON types
preserved. The file must be a regular modified blob with unchanged mode. The gate never runs the package script. The independent
reviewer must inspect and validate the test command and its effects; this scope does not authorize dependencies, hooks, engines,
workflows or other privileged changes.

The gate checks the complete PR file list against the exact
merge-base and head commit trees using the captured base commit, then rereads the PR base/head after record validation; incomplete, renamed, mismatched or concurrently changed
inventory refuses. A controlled review line extends the usual review record with
`base_sha=<current base commit> recipe_sha256=<digest> scope=project-scripts authorization=standing-project-work`. The digest is
SHA-256 of the normalized ordered check names/argv and configured environment map. The review must bind the current head, base and
recipe and report `PASS` with zero blockers; it remains independent self-attested review evidence, not a GitHub approval or CI pass.
The gate returns an agent remediation reason when this review is missing, stale, malformed or ambiguous.
The review's `base_sha` is the current base tip; the local-CI record's `base_sha` remains the merge base. A refreshed review can coexist
with clean legacy or stale-tuple history; applicable failures and competing current-tuple records still refuse. Authorization is
standing, without per-PR approval or authorization expiry; existing evidence freshness and head/base/recipe invalidation still apply.
The independent review covers test validity and indirectly invoked scripts, including attempts to fabricate evidence, bypass checks
or introduce separately reserved IAM, host-permission, credential, production, paid-spend or release authority.
Surviving changed controlled scripts must be regular Git blobs (`100644` or `100755`): a symlink binds a pathname rather than the
executed bytes. Deleting a script link or replacing it with a regular file is not rejected by this mode check.

Threats considered. Replay to another head, base or PR: exact match plus an age window. Weaker commands: argv must equal the owner's
file, which the agent installs from owner-approved content (same OS user; see the residual risks). A script a command calls being edited by the PR: pinned paths, the workflow-change refusal and the
independent review. Skipping a hosted check that would have failed: only owner-listed private repositories, hosted result reported
`NOT_RUN`, never a pass. Backdating or editing a record: server-side `createdAt` and the unedited check. Residual risks, stated plainly:
- An agent that installs the trust file can widen its commands, pinned paths or `not_covered`. The standing project-work authorization covers only the controlled source-update workflow; trust-file content remains owner-governed. Independent review is required for a controlled script update, and the agent never approves its own content. A host deny rule on the directory is optional hardening, not a requirement.
- The record is written under the same GitHub identity and OS user as the agent. A forged line cannot be detected cryptographically (an
  HMAC would be tamper evidence only); the independent review and the owner's merge review are the controls.
- A failing run that was deleted or never posted cannot be seen by the gate. Only a posted failure denies. The failure scan reads every
  line of every raw comment body of the authenticated user's own comments (so a third party cannot cause a denial), also quoted with `>`
  or indented, fenced, or in a minimized comment; a line that starts with the record prefix, names this head and cannot be parsed counts
  as a failure. A failing record inside an inline code span, a list item or an HTML comment is not matched (the line must start with
  the prefix). An edit replaces a comment's body, so text removed by an edit is not visible. The skip trailer is accepted after one
  blank line; GitHub's documentation says two, and the Actions-runs check backstops the difference except for a short timing race.
- The trust file lives in a directory no host rule protects, so the agent could write it. The owner may add a host deny rule for
  `~/.config/coding-agent-environment/local/` as an owner action; this repository does not edit `settings.json`.
- The clean-tree test sees tracked and untracked files but not git-ignored ones (a venv, a cache, a build directory), which can still
  influence a check. Checks run with a scrubbed environment (`PATH`, `HOME`, `USER`, `LOGNAME`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TMPDIR`,
  `TERM`, `TZ` plus the owner's `env`); the kept names are printed by the recorder, and the owner's `env` map is written into the record.
- The recorder adds the hosted-equivalent context itself, never from the caller's environment: `PULL_BRANCH` and `PR_TITLE` from `gh pr view`
  (which must report the worktree HEAD), `GIT_BASE` (the merge base) and a repo-local `CARGO_TARGET_DIR` (`<worktree>/target`, which must be
  git-ignored), because the detached worktree has no branch and the host's cargo `build.target-dir` is shared across worktrees. The record
  carries the first three as `context`; a changed PR title or branch, or a record without `context`, is `LOCAL_CI_CONTEXT_MISMATCH` or
  `LOCAL_CI_MALFORMED` and the checks must be rerun. In the posted `context` a Jira issue key in the branch or title has its hyphen masked
  (`HORO-2549` becomes `HORO_2549`), so the Jira GitHub app finds nothing to link and the comment stays unedited; the checks still run with the
  true values and the gate compares the record with the same mask applied to the live PR.
- A macOS local run does not cover hosted windows or ubuntu legs (`not_covered` makes that visible).
- A malformed or untrusted default trust file makes every `--ci-exception` run exit 3 (ERROR/DENY), including for repositories that do not
  use this basis. This is fail-closed by design; fix or remove the file.
- A rename is read from the REST file list too: any rename, or a file list that disagrees with `gh pr view`, refuses (`LOCAL_FIRST_SCOPE`).
  Skip directives are matched exactly and case-sensitively (the five bracketed phrases, or `skip-checks: true` / `skip-checks:true` as
  the final line of the message after a blank line); anything else waits.
- The `owner-merge-runner` is unchanged: a local-first repository is not on its allowlist, and a missing required check there is never
  exempted, so the merge is the direct pinned `gh pr merge`, which the host still asks about.

## Local checks as runner evidence (`required_local_checks`)

When the allowlist entry lists `required_local_checks`, the runner refuses unless the review-evidence file carries a `local_ci` block.
Nobody types that block: `scripts/owner-merge-local-ci.py record` persists the run it executed as
`~/.claude/owner-merge-evidence/local-ci-<owner>__<repo>-<pr>-<head12>.record.json` (mode 0600, exactly the printed `OWNER-MERGE-LOCAL-CI` line; the
logs sit beside it as `local-ci-<owner>__<repo>-<pr>-<head12>-<name>.log`), and `evidence` builds the file from it.
Sequence, each step its own call, all at the same exact head:

1. `owner-merge-local-ci.py record --repo R --pr N --base B --worktree PATH` (exit 0 = every check passed; add `--evidence-host codex` for the Codex directory).
2. Independent review at that head, then the `OWNER-MERGE-REVIEW head=<sha> verdict=PASS blocking=0 reviewer=<id>` comment (`owner-merge-gate.py evidence-line`).
3. `owner-merge-local-ci.py evidence --repo R --pr N --head SHA [--key-file KEY]` writes `<owner>__<repo>-<pr>-<head12>.json` (0600, atomic) and prints only its path and SHA-256.
4. `owner-merge-gate.py check --repo R --pr N --owners O --settings ...` and run the printed `merge_command` first with the runner's `--dry-run`, then alone without it.
5. `owner-merge-gate.py verify --repo R --pr N --head SHA` in a separate call.

`evidence` refuses (exit 2, nothing written) unless: the record file is a private regular file whose repo, PR and head equal the arguments;
the live PR (`gh pr view`) is at that head with the recorded base, head ref and title, and the recorded base commit is still the live merge base (otherwise re-record); the recorded checks (names, argv, order, `env`) equal the
owner's trust file; every recorded check exited 0 and every `required_local_checks` name (plus any `--require NAME`) is present; every
log file re-read from disk hashes to its recorded SHA-256; the oldest start is within the smaller of the allowlist's `max_evidence_age_hours` and the trust file's `max_age_hours`;
and the authenticated user's `OWNER-MERGE-REVIEW` comment for this head exists and is accepted by the same rules as `check` (every at-head record PASS with blocking=0, so a later clean
record never hides an earlier failing one; reviewer id not the authenticated login, `self`, `author` or `coordinator`; the controlled format where `check` requires it). Reviewer and `reviewed_at` come from it; `--reviewer`, if given, must match, and
the reviewer must be allowlisted. `evidence-json --from-review-comment` applies the same review rules. `--key-file` signs the file, which is needed when the allowlist requires signed evidence. An existing file for another repo, PR or head,
or a link, is never overwritten; an unchanged record reproduces the same bytes (idempotent), and an older file for the same head (for example from `evidence-json`) is replaced.
`tests` in each `local_ci` check is always 0: the recorder does not count tests, and the runner only requires a non-negative integer.
`evidence-json` is unchanged and still produces evidence without a `local_ci` block.

Recordings made before the record file existed left only the `.log` files (digests are not stored anywhere on disk). If the authenticated user posted the
recorder's printed line as a PR comment (the local-first flow above), `evidence --from-pr-comment` uses that line under the gate's local-first comment rules (the authenticated user's newest unfenced record for the head, unedited and not minimized per the GraphQL flags, posted no earlier than the run finished) and still re-verifies every log digest; the fallback does not repeat the gate's scan for failing lines in fenced, quoted or minimized text; `owner-merge-gate.py check` remains the control for that. Otherwise
run `record` once more at the same head. Limit: the record and logs are written by the same OS user that runs the tool, so this removes hand-typed results but cannot prove a forged record
(a user who can edit the record and the logs together); the signature and the host's own classifier are the remaining controls.

## Squash merge for an opted-in repository (SPE-213)

Squash is the integration strategy for ordinary implementation PRs in a repository the owner has switched, one coherent commit per
PR. It is opt-in per repository and changes nothing for any other repository: the default stays `--merge`.

**Opting in (owner only).** In `~/.claude/owner-merge-runner-allowlist.json` set `"merge_method": "squash"` and
`"jira_projects": ["SPE", ...]` for the repository, reinstall the runner (`scripts/install-owner-merge-runner.sh`), and only then enable
"Allow squash merging" on the GitHub repository. Keep "Allow merge commits" on and never enable "Require linear history": sync,
merge-back, promote and forward-port PRs need merge commits. No host permission rule changes; the agent never chooses the method, the
runner builds the squash argv itself.

**Which PRs squash.** `merge_plan` (runner) decides. Forward-port, line-integration and promote heads (`fwdport/`, `lineint/`,
`promote/`), bot heads, the default branch and version-branch heads keep `--merge`: a squash would drop their provenance trailers or
rewrite version ancestry. Every other PR needs one Jira key shared by its branch (`<phase>/<KEY>/<type>/<summary>`) and its title
(`[KEY] <gitmoji> (<scope>): <summary>`), the key's project in `jira_projects`, and a safe title (no quotes, backticks, `$`, control,
bidi or zero-width characters; the gitmoji is checked by Unicode category, a joiner is only valid between two symbols). A PR without a
consistent key is refused, never merged another way (`SQUASH_KEY_MISSING`, `SQUASH_KEY_MISMATCH`, `SQUASH_TITLE_UNSAFE`).

**The commit.** Subject `<gitmoji> (<scope>): <summary> [KEY] (#N)`, body exactly four trailers: `Jira`, `PR`, `Reviewed-Head`, `Base`.
Nothing from the PR description or the review comments is copied. Detailed evidence stays in the PR, Jira and the evidence records.

**Gate and runner.** `check` prints `merge_method` and a `verify_command`. In a squash repository an ordinary PR is only offered
through the runner (`SQUASH_REQUIRES_RUNNER` otherwise); `queue` applies the same rules and `host-denied` prints the runner command.
A listed repository whose `merge_method`/`jira_projects` are malformed is refused (`SQUASH_CONFIG_INVALID`), never treated as `merge`.
The gate loads `owner-merge-runner.py` from its own directory to share `merge_plan`, so the two scripts must be installed together. The runner reads the default branch and `allow_squash_merge`, refuses with
`SQUASH_NOT_ENABLED` before any merge call if the repository does not allow squash, re-decides the plan on its second evaluation
pass (a title or branch change between passes refuses), and its `check_argv` accepts a squash argv only when subject, key, PR, head
and base agree with its body.

**Verify (read-only).** `owner-merge-gate.py verify --repo R --pr N --head H --method squash [--clone PATH]`. VERIFIED needs one
parent, the squash commit on the base, the four trailers matching the PR and the subject's `[KEY]`, the PR's final head equal to the
reviewed head, and a content proof by tree equality: when the squash parent is an ancestor of the reviewed head, the squash tree must
equal the head's tree; when the base moved after review, `--clone` is required and the squash tree must equal what
`git merge-tree --write-tree <parent> <head>` produces, otherwise the result is `CONTENT_UNPROVEN` and exits non-zero. Patch-id is
deliberately not used: it ignores line positions and breaks when the base moves. A mismatch is an incident to investigate, not a gate
to waive.

**Stacked PRs.** When a parent PR is squash merged, its child still carries the parent's commits, so the child's diff against the new
base would duplicate them. `check` holds a child (`STACK_PARENT_SQUASHED`) only when its base branch still sits exactly on the final
head of a parent PR that merged into the default branch as a single-parent squash commit; a reused or long-lived branch name, a parent
merged with a merge commit, or a deleted base branch (GitHub retargets those children itself) never holds. Reconcile without
rewriting shared history: retarget the child to the default branch (`gh pr edit N --base <default>`), merge the default branch into the
child with a normal merge commit (no force-push), then refresh review and CI at the new head. Merging the default branch into a child
that touched the parent's lines can conflict; resolve it in the child like any other merge conflict.

**Rollback.** Set `merge_method` back to `merge` (or remove the keys) in the allowlist; the next merge uses `--merge`. Already
squashed history is left as it is.

## Version integration branches (Development-Ahead / Sequential Release)

`main` is the protected cumulative release baseline. A founder-approved version integration branch (for example
`integration/mvp-5.0`, or `mvp-4.0/HORO-2046/integration`) may receive eligible feature PRs before that version ships; future-version
work never enters `main` early. The gate recognises such a base only when it is listed in an explicit policy file:

```json
{"schema": 1, "repos": {"Owner/Repo": {"branches": [{"branch": "integration/mvp-5.0", "version": "5.0"}],
                                       "future_head_prefixes": ["mvp-6.0/"]}}}
```

- Path: `--version-policy FILE`, else `~/.config/coding-agent-environment/local/version-branches.json` when it exists. It is local, owner-governed,
  a regular file owned by the caller and not group/world-writable. It lives outside every product repository, so a PR cannot authorize its own
  base. No file means the previous behaviour (every non-default base is refused).
- Naming is never inferred; only listed branches count, per repository. A `release`/`prod`/`deploy`/`gh-pages` branch cannot be listed (the
  policy refuses to load).
- Listing a base changes one thing: `BASE_NOT_DEFAULT_OR_DEPLOY` no longer applies to it. Exact-head independent review, CI, threads,
  conflicts, staleness, class and merge-commit rules are evaluated exactly as for `main`.
- A PR into the default branch whose head is a listed integration branch (or starts with a `future_head_prefixes` entry) is refused with
  `FUTURE_VERSION_INTO_MAIN`. Promoting an integration branch to `main` is a release step with its own founder GO; this gate never performs it.
- Known limit: the `FUTURE_VERSION_INTO_MAIN` check is by head name (case-insensitive), not commit ancestry. A differently named branch cut from an
  integration branch is not detected by this gate; the exact-head independent review must check that no future-version commits are included.
- A path segment that starts with an environment word cannot be listed: `staged`/`stage`, `staging`, `stg`, `beta`, `alpha`, `canary`, `hotfix`, `uat`, `preprod`, `qa`, `live` as a bare prefix (so `staging-eu`, `stagingeu`, `betafix`, `stg2`, `qa2` and `livefix` too), and any of those words (plus `prd`, `prod`, `production`, `release`, `deploy`, `sandbox`) as a whole `-`/`/`/`.`/`_`-separated token anywhere in the name (`mvp-staging`, `x-beta`, `mvp-qa`). A future-head prefix is a literal `startswith` (`mvp-6.0/` does not cover a head named exactly `mvp-6.0`; list that branch under `branches`), and a future head is refused only into the default branch, not into another listed version line. This is a deliberate fail-closed over-match: rename the branch instead of listing it. A name that is not a valid git ref (an empty, dot-leading, dot-trailing or `.lock` component, `..`) cannot be listed either. Base matching is case-exact; head (future-version) matching is case-insensitive. An invalid entry makes the whole policy fail to load
  (exit 3, nothing is approved), never a partial approval.
- Loader limits (SPE-133): the file is read without blocking (a FIFO or device is refused), at most 64 KiB, with `schema` exactly integer `1`, a regular file rather than a symlink, no duplicate JSON keys, `future_head_prefixes` a list of non-empty refs, and no `//` in any ref. Directories above the owner-config root are not permission-checked.
- Adding or removing an entry is a founder decision recorded outside the PR it unblocks.

### One-time stacked chain (SPE-257)

A reviewed stack in which every PR's head is the next PR's base and the last PR targets the default branch (for example `#11 -> A`,
`#10 -> B`, `#9 -> C`, `#6 -> main` with `A`, `B`, `C` each also a head) needs no gate change and no permanent allowlist. The owner lists
exactly the intermediate bases for the duration of the chain and removes them again before the final merge:

1. **Phase A.** The owner installs a candidate of the policy that adds only the exact intermediate bases (`A`, `B`, `C`) for that one
   repository, after checking that its only difference from the installed baseline is those entries (record both sha256 values and the
   owner's authorization on the ticket). The agent never writes the file. While the entries exist, any other PR of that repository whose
   base is one of them also stops being refused for its base (it still has to pass every other gate), so keep phase A short. Merge in order, `#11`, then `#10`, then `#9`, each through the
   normal sequence (independent review at the exact current head, `check`, evidence, `merge_command`, `verify`). A PR whose head is the
   previous base has a new head after that merge, so its review record is renewed for the new head (the reviewer can confirm that the new
   head's tree equals the tree `git merge-tree` predicted for the approved stack).
2. **Phase B.** Before the final merge the owner restores the baseline (its recorded sha256 must come back; if there was no baseline file,
   or none for this repository, phase B is removing the file or the repository entry again). The last PR's head `C` is
   still a listed integration branch while the entries exist, so with them in place the gate correctly refuses it with
   `FUTURE_VERSION_INTO_MAIN`; once they are removed it is an ordinary PR into the default branch and passes the same gates as any other.
3. Never list the final head permanently, never list a prefix to cover the chain, and never bypass the merge runner. A draft PR is
   refused as `DRAFT` at every stage; its author marks it ready when its turn comes.

`tests/test-owner-merge-gate.py` pins both phases (`test_one_time_stacked_chain_is_listed_then_delisted_before_the_final_merge`) and that a listed
base authorizes only that exact branch. The merge runner has its own per-repository allowlist (`~/.claude/owner-merge-runner-allowlist.json`):
the repository must already be listed there on the host that merges, and it must use the default `merge` method: a repository opted into
`merge_method=squash` refuses non-ticket heads such as these with `SQUASH_KEY_MISSING`, so check its allowlist entry before phase A.

## Independent AI review (founder correction 2026-10-31)

A second human reviewer is not required for the founder's owner-controlled repositories. The review before an agent-performed merge may come from another AI agent or session, as long as it is genuinely independent of the author and the coordinator.

- Runner evidence uses a stable reviewer id that the repository's allowlist lists under `reviewers`: by convention `claude-independent-agent` (or `codex-independent` for a Codex session), with kind `independent-agent`. The id names a reviewer type, not a person and not a particular run.

### Reviewer role id and run provenance (SPE-152)

Two different facts are recorded in two different places, and neither may stand in for the other:

| Fact | Where | Value |
|---|---|---|
| Reviewer **role** (what the runner allowlist authorizes) | `reviewer=` on the `OWNER-MERGE-REVIEW` line, `reviewer` in the evidence JSON | A stable id the repository's allowlist lists: `claude-independent-agent` for a Claude review, `codex-independent` for a Codex review, or another listed id such as `independent-review-agent` |
| Review **run** (which subagent or session actually did it) | `OWNER-MERGE-PROVENANCE head=<sha> reviewer=<role> harness=<claude\|codex\|human> session=<opaque id>` line in the same comment; `reviewer_harness` and `reviewer_session` in the evidence JSON | The subagent id, session id or run id; free of secrets |

The supported way to record a genuine independent review:

1. The coordinator launches a fresh, read-only review of the exact head in a context that did not write the change (a Claude review subagent, or a Codex session through `qa-handoff.py`), and reads its PASS/FAIL result.
2. The coordinator runs `owner-merge-gate.py evidence-line --head <full sha> --reviewer <role id> --harness <claude|codex> --session <run id>` and posts the printed lines as one PR comment. The run id belongs in `--session`, never in `--reviewer`.
3. `check` reports the recorded role and provenance. After `check`, `evidence-json --repo <owner/repo> --pr <n> --head <full sha> --from-review-comment --reviewer <role id> --harness <h> --session <id>` writes the runner file (use the same harness and session as the comment; they are carried, never authority).

Detected before the final runner call, not by it: `evidence-line`, `evidence-json` and `check` refuse a `reviewer` that looks like one run (it embeds `subagent`, a run/session/agent id, a UUID or a long hex suffix: `REVIEWER_ID_NOT_A_ROLE`); `check` refuses a provenance line that names another reviewer or a harness that contradicts the role (`REVIEW_PROVENANCE_MISMATCH`); and `check` compares the recorded role with the repository's runner-allowlist `reviewers` when the owner-merge-runner is installed and the repository is enrolled (`REVIEWER_NOT_ALLOWLISTED`; the direct `gh pr merge` and standing admin-merge paths never consult that list, so they are not affected). The fix for each is to record the review again with a listed role id; the runner still refuses an id that is not on its allowlist, whatever provenance accompanies it.

Unchanged: `self`, `author`, `coordinator` and the authenticated login are never independent; the record is bound to the exact head and must be PASS with `blocking=0`; provenance is self-attested like the record itself, is never authority, and an absent provenance line does not block a merge (the role id is what the allowlist authorizes). A reviewer that is not independent of the author, or an id invented to match the allowlist without a real review, is a process violation that the gate cannot prove from GitHub; the evidence trail (role, harness, session) is what lets a later audit check it.
- If a repository's allowlist sets `independent_github_reviewers`, the runner additionally requires a real GitHub APPROVED review at the exact head from one of those other logins; this rule does not remove that option.
- Optional per-repository `required_local_checks` (list of unique non-empty strings): when set, the runner refuses unless the review evidence carries a `local_ci` block (`LOCAL_EQUIVALENT_PASS`, `head` equal to the expected head, fresh `run_at`) that lists every named check with `exit_code` 0. It applies whether or not `local_equivalent_ci` is on, and it only adds a requirement; it never exempts a hosted check. `required_checks` may be `[]` only when `required_local_checks` is non-empty and `require_server_side_protection` is not false (the local gate then replaces the hosted gate); both empty, or `required_checks` missing or not a list, is refused. `reviewers` stays required, server-side protection is still verified, and every hosted check present in the rollup still has to be green (a non-required SKIPPED entry is tolerated as before). Evidence for another repo, PR or head is already refused by the evidence checks.
- Provenance stays in the review comment: the actual agent, session or run identifier, the exact reviewed SHA, the findings and the evidence. If a later commit lands after the review, say what changed and whether it was re-reviewed. Never relabel a self-review as independent and never invent an identity.
- The author, or the coordinator that wrote a fix, is not the reviewer of that fix. A reviewed fix still needs a review of its own head.
- The runner reads `~/.claude/owner-merge-runner-allowlist.json`: a repository needs an entry with its real `required_checks` and `reviewers` before the runner will merge it, and its base branch needs server-side required checks that cover them (`protection_capability: private-free-app-level` only for a private repository on a plan without branch protection; that mode is app-level enforcement, not server-side protection). Editing that file is an owner-authorized step, so a session reports the repository name instead of editing it.
- Pull requests by anyone other than the owner (class B and C below) still need the owner's genuine GitHub approval on the exact head. Agent review does not replace it. The only planned exception is the class B maintenance exception of ADR-0024, which is **not in effect**: the gate side exists, but the runner change (PR 4) and the owner's runner reinstall are still required.
- Publication, tagging and deployment are not covered by any of this and keep their own approval.

## What this does not do

`PASS` means every check GitHub reported on that head passed (at least one succeeded); it cannot know
which checks a repository should have. It does not approve a PR, satisfy a required formal review, change branch protection, merge
into a release or deployment branch (or promote an integration branch to the default branch), or authorize deployment or publication (it cannot see whether merging to the default branch deploys).

## Merge decision: ALLOW / ASK / DENY (SPE-118)

`check` also prints a `decision` that combines five separate dimensions (owner class, engineering gate, GitHub approval requirement, GitHub merge
eligibility, host tool permission). With `--settings <settings.json>` it reads only the permission rules to judge the exact pinned command; without it the host
dimension is `not_evaluated` and a passing PR is ASK, never ALLOW. A missing approval, stale evidence or a host prompt is ASK with a named resolver; a failed
check, a cross-repository head, a closed PR, repository rules or a host deny rule is DENY. The gate verdict (PASS/WAIT/REFUSE) and its exit code are unchanged.
The operator procedure, exact rules, apply and rollback commands and the test list are in [OWNER-MERGE-OPERATOR-GUIDE.md](OWNER-MERGE-OPERATOR-GUIDE.md).

## Pull request classes (SPE-116)

`check` reports `class` in its output. The class decides who must approve; the gate never
changes it and fails closed when it cannot verify the author.

| Class | Author | Extra requirement before PASS | Gate prints |
|---|---|---|---|
| A | The authenticated owner identity | Repository admin, or a verified code owner with write permission for every changed file (CODEOWNERS read from the default branch; teams and unsupported syntax never count; `dir/*` covers direct children only; a PR editing CODEOWNERS, renaming files or changing 30+ files never qualifies; only a 404 falls through to another CODEOWNERS file) | the pinned merge command |
| B | A verified dependency bot (`dependabot`, `renovate`: bot flag, bot branch, bot-only commits, dependency manifests only) | A real GitHub APPROVE by the owner identity itself (not any other reviewer or bot) on the exact head | `WAIT` with `approve_command` until the owner (never the agent) approves, then the pinned merge command |
| C | Anyone else, including a failed bot check | A genuine GitHub APPROVED review by the owner on the exact head; the agent's comment never substitutes; `--admin` is never printed | the pinned merge command |
| unverified | Missing, deleted or ghost author | Refused: request owner review | nothing |

Class B approval basis (ADR-0024, **gate side implemented, NOT in effect**: the runner still requires the owner's approval, so until the
runner change (PR 4) lands and the owner reinstalls the runner, `check` only adds `facts.maintenance_exception_eligible` for a qualifying
PR; its verdict, `approve_command` and exit code stay as in the table, and every class B PR needs the approval in the table). The basis is `owner-approval` (the table) or
`maintenance-exception`, which replaces only that formal approval. A PR with no maintenance record is evaluated exactly as before. The
exception holds only when all of these are true; any one failing leaves the PR waiting for the owner's approval, with the reasons in
`facts.maintenance_exception_refused`:

- class B provenance, at most 10 commits, each authored by the bot (`type` Bot, same login as the PR author), GitHub-verified-signed and
  committed by `web-flow` (a different or missing committer takes the owner route; numeric bot ids are not pinned yet);
- changed files are modified lockfiles (`package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`, `poetry.lock`, `uv.lock`, `Cargo.lock`,
  `Gemfile.lock`, `go.sum` and the like) or a `package.json` whose only change is version strings of existing dependency entries (no
  scripts, `bin`, `overrides`, new entries, or anything but plain numeric ranges such as `^1.2.3`: no `latest`, `*`, URL, path or alias).
  Lockfile contents are not inspected (accepted/open risk in ADR-0024); `go.mod`, `requirements*.txt`, `pyproject.toml`, `Cargo.toml`,
  `Dockerfile`, `mise.toml` and the other manifests keep the owner route. No path in `non_exempt_paths_touched` (`.github/`, `.claude/`,
  CODEOWNERS, bot config, ADRs, the merge gate, runner and policy files) may be touched; for a class A PR that fact is advisory only;
- Dependabot: every `update-type` in the signed commit metadata is patch or minor (missing, prerelease or major means the owner route);
  Renovate: lockfile-only changes, because no metadata source exists;
- `reviewDecision` is not `REVIEW_REQUIRED`, the merge state is `CLEAN`/`HAS_HOOKS` and mergeable, no conflicts, threads resolved, behind
  base 0, hosted CI genuinely green: at least one `SUCCESS` check and none failing or pending (an approval exception is not a CI
  exception; no `--ci-unavailable` or local-first basis counts). Required-check completeness comes from GitHub's merge state, not gate data;
- the review record, all posted by the authenticated user, bound to the exact head and to `base_sha` (which must equal `baseRefOid` and
  the live base branch tip). Build it with `owner-merge-gate.py maintenance-evidence-line`: the `OWNER-MERGE-REVIEW` line (head only,
  unchanged), a mandatory `OWNER-MERGE-PROVENANCE` line, `OWNER-MERGE-MAINTENANCE-REVIEW head=<40hex> base_sha=<40hex> reviewer=<role>
  compatibility=PASS regressions=PASS security=PASS architecture=PASS integration=PASS scope=dependency-maintenance
  decision_required=none`, and `OWNER-MERGE-MAINTENANCE-EVIDENCE head=<40hex> {json}` (at most 16 KiB) with one sentence per dimension. The gate
  enforces: at least 40 characters, 6 words, 5 distinct words; mostly-generic wording and sentences copied between dimensions are refused;
  each sentence names something from this PR (a dependency name or version from the signed commit metadata, a changed path or file name,
  or a head/base short sha). The reviewer is the canonical
  `claude-independent-agent` or `codex-independent` and the same on every line. The gate checks structure, bindings, identity and that each sentence cites this PR; it cannot check
  that a sentence is true or substantive, which is the reviewer's self-attested judgment.

The exception is not a CI exception and never covers the non-exempt categories of ADR-0024. The agent still never submits or simulates a
GitHub approval.

For B and C the owner identity must be the repository owner account or an active org
administrator; write access alone is not enough.

The review record's `reviewer` id is self-attested by the same identity that posts it; the gate rejects only obviously non-independent ids, so "independent" means the process was followed, not that GitHub proved it.

Limit: the gate runs under the owner's own GitHub token, so GitHub shows an agent-submitted
approval and a personal one identically. The gate can prove an approval exists for the exact
head, not who typed it. For class C the agent must never submit the approval; that is
process-only too, as the host's Self-Approval rule covers only agent-authored PRs. For class B the approval is the owner's personal action: the
agent must not run `approve_command`. That separation is process-only; neither the gate nor
the host enforces it, so an agent-submitted APPROVE would pass the gate and is a policy
violation, not a control.

Bot PRs merge one at a time: `queue` marks only the first PASS runnable. After each merge,
refresh the base, update the next branch with a merge from the base (no history rewrite), let
the bot or the owner resolve lockfile conflicts, and run `check` again; any new head needs a
new review record and a new approval.

If the host denies a merge, record it and stop:

```bash
python3 scripts/owner-merge-gate.py host-denied --repo OWNER/REPO --pr N --head <sha> --message "<host text>"
```

It prints `HARNESS_PERMISSION_BLOCK`, offers no alternate flag or tool, and exits 1.
