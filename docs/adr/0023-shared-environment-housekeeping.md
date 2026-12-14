# ADR-0023: Shared Environment Housekeeping, Ownership Tracking and Honest Continuation

## Status

Accepted (founder directive in chat, 2026-12-14: permanent shared-environment remediation across both development hosts). Extends
ADR-0017 (resource-aware scheduling), ADR-0022 (autonomous completion) and `docs/RESOURCE-LIFECYCLE.md`; it replaces none of them.

## Context

Host measurements on the M3 Max host, 2026-12-13/14: 1,258 worktrees under the development tree (961 clean and upstream-reconciled at
about 129 GiB, 270 unpushed at about 129 GiB, 27 dirty); Docker Desktop held 108 images (61 built locally) and 138 volumes (130
anonymous, 135 unattached), about 55 GB reported unused; a campaign registered a durable resume with an engine whose agent is deliberately not installed,
so nothing could ever wake it; a founder-authorized local-first CI allowance needed an exact, reviewable boundary; and authorized
cross-session messages were held by receivers in a different permission mode. The CIB (Intel) host could not be inspected from the M3 host.

## Decision

1. **No new daemon, no new monitor.** Housekeeping extends the existing tools: `resource-lifecycle.py` (worktrees, caches),
   `disk-lifecycle.py` (the only housekeeping timer, df-only) and the read-only `docker-inventory.py`. Removal of anything that is not a class A
   reproducible cache stays an ASK for an exact list.
2. **Worktrees.** `apply` removes a worktree directory and then only that worktree's own `.git/worktrees/<name>` registration, after a
   two-way gitdir check; it never runs `git worktree prune`. A `git worktree lock`ed, dirty, unpushed, marker-bearing or live-session
   worktree is class C. Class B reasons say `branch-merged-into-default` or `branch-merge-unverified`; ancestry cannot see squash merges,
   which therefore need a PR-state check before they are offered. Since PR #404, for a clean worktree pushed to a real remote, a credential- or
   evidence-looking NAME on a regular file git tracks in the normal state is not a protective marker (the remote holds it; 859
   worktrees, 121.5 GiB, were class C for that reason alone). Untracked, ignored, skip-worktree, assume-unchanged and gitlink entries,
   a local-branch upstream, symlinked or unreadable directories and any git failure keep the marker.
3. **Docker Desktop.** Only an unused image with a registry digest for that repository:tag in `PUBLIC_NAMESPACES` is a removal candidate
   (`docker rmi -- ref`, never `-f`). Private or other-organisation pulls, dangling images and local builds are reported with an owner.
   A volume is removed only by exact name, never by `prune`, and only after a content audit (scratch copy mounted read-only with no
   network, Postgres single-user catalog listing, `pg_controldata` last activity) whose result is kept with the Jira record and,
   optionally, a local copy under `~/.local/state/coding-agent-environment/docker-audit/` (2026-12-14, owner-reported and not verifiable from this
   repository: of the 127 unattached anonymous volumes surveyed, 112 held Postgres data and were audited by catalog: 66 were removed and 46
   kept; 14 empty ones were also removed). The criteria used on 2026-12-14 are an owner audit policy, not enforced by a tool: unattached and
   anonymous, every database name in a test allowlist, at most 1000 estimated rows, idle 14 days or more. A product-named database,
   a recent, large, attached or unaudited volume stays.
4. **Honest continuation.** A wait that no loaded agent can resume must say so: `campaign-resume.py register` prints a warning unless
   launchd confirms the agent. Waiting uses a real watcher in the session or a durable owner-installed agent, never a registration alone.
5. **Controlled CI paths.** `controlled_script_paths` in the owner's local-first trust file is validated to `scripts/`-prefixed
   patterns (no absolute path, no `..`); by policy the owner lists exact paths, not globs, each added only after an independent review
   of that file and the owner's explicit authorization. A pinned build manifest (for example a root `Cargo.toml`) cannot be added
   there and needs its own decision; `controlled_package_scripts` is a separate exact-path map for `package.json` test scripts only.
6. **Messages.** A held or expired cross-session message is NOT_DELIVERED, is not resent while held, and its content is mirrored on the
   Jira ticket. Reliable delivery needs a receiver's permission mode (or its inbound-message setting, not verifiable from this
   repository) changed, which is an owner decision.
7. **Other hosts.** Each host's inventory is run on that host (its own session or the owner); results from one host are never pooled with
   another's. Unverified host facts are NOT_VERIFIED.

## Consequences

Reclaim stays bounded and auditable; no resource floor, FIFO rule, review gate or permission boundary changes. The cost is that squash-merged
worktrees and non-test volumes need an owner or PR check, and the CIB host needs its own pass.

## Rollback

Revert this ADR, `docs/RESOURCE-LIFECYCLE.md` and the tools (the `campaign-resume.py register` warning is already on main; removing it means reverting that script and `docs/CAMPAIGN-RESUME.md` too); nothing here installs a service. Removed Docker
volumes and locally built images cannot be recreated from this repository: the audit record lists what was removed, and public images
come back with `docker pull`.
