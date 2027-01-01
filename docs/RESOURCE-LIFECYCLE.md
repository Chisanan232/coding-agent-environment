# Shared development resource lifecycle (SPE-130)

Personal Horonom hosts only. Reconciles SPE-109 (admission, reservations, orphan cleanup), SPE-117 (memory admission) and
SPE-103 (Glomeris). It adds the one thing none of them records: who owns a directory, whether anything uses it now, and
whether it holds unique evidence. It deliberately adds no daemon and no rival deletion engine: Glomeris keeps discovery,
policy and typed deletions (`docs/STORAGE-INTEGRATION.md`), and shared or redirected Cargo targets stay outside any
preauthorized scope (SPE-109, ADR-0001).

## Tool

`scripts/resource-lifecycle.py` (tests: `tests/test-resource-lifecycle.py`, synthetic fixtures only).

| Command | Effect |
|---|---|
| `inventory --self-session ID[,ID]` | Read-only. Measures every known consumer, classifies it, writes a report and one manifest per class under `~/.local/state/coding-agent-environment/gc/` (0700, files 0600, never `/tmp`). |
| `verify --manifest F` | Read-only. Re-measures each entry and reports any whose class changed. |
| `apply --manifest F --self-session ID [--ids a,b] [--dry-run]` | Deletes class A entries, or the named class B entries. Class C is refused. |

Each record has: logical bytes, allocated bytes, newest modification time, open handles and working directories (one `lsof`),
owner session and product, rebuild cost, protective markers and the receipt. Logical size is never reported as reclaimable.
`allocated_bytes` comes from `du` block counts, so APFS clones and shared blocks make it an **upper bound**; snapshots and
purgeable space are not in it at all. The only reclaim figure the tool prints is the measured change in filesystem free space
after each batch (`df` ground truth).

A target directory is only inventoried when a configured consumer glob matches it (`default_consumers`; `--consumers FILE` replaces the
list). Name patterns that are not in the list are invisible, however large: the 2026-11-02 audit found ~50 GiB of
`~/.cargo/qual-*`, `private-target-*` and `pkg-repro-target-*` outside every glob, and `~/.cargo/shared-target` (about 640 GiB) is one
unit whose `du` exceeds the 90 s limit, so it is reported with no size and no sub-units. Run `inventory --only cargo_target` as its own
pass; a full inventory also walks worktrees and caches and can exceed the load gate on a busy host.

## Classes

| Class | Meaning | Action |
|---|---|---|
| A | Owner receipt (`.ca-owner.json`) names this session, claims reproducible, no handle, no marker, no escaping link. A Cargo target also needs `"private": true`; the machine-wide shared target is never A. | `apply` deletes after revalidation. |
| B | Shared or foreign reproducible resources; scratch of sessions that are not alive; clean, reconciled worktrees. | Exact-scope manifest. `apply --ids` removes only the named entries, and the host permission prompt for that command is the ASK. |
| C | Credential-like names, unique-evidence names, `.ca-keep`, escaping symlinks, open handles, a live session, a dirty or unpushed worktree, an incomplete scan, unknown handles, unknown kind, protected roots. | Never deleted. |

For a worktree that is clean and fully pushed, the two name markers (`credential-name`, `evidence-name`) are ignored for files git
tracks in the normal state: the remote holds that content, so the name says nothing about local-only data (in the 2026-12-14
inventory this one rule was what kept 859 clean worktrees, 121.5 GiB, in class C). An untracked or ignored file with such a name,
a `skip-worktree` or `assume-unchanged` entry, a submodule (a gitlink is not a file), a branch whose upstream is a local branch rather than a remote, a symlinked or unreadable directory, a directory holding anything not tracked, a `.ca-keep`, an escaping symlink, a dirty
or unpushed worktree, or a git failure keeps the marker and the class C.

Age alone is never a reason. Unknowns fail closed to C. A receipt may waive only the name-based evidence guess
(`"evidence_free": true`); credentials, keep markers and escaping links can never be waived.

Receipt (written by whoever creates a resource it will want reclaimed, e.g. a rehearsal or build wrapper):
`{"session_id": "<owner session id>", "reproducible": true, "private": true, "evidence_free": true}`.

## Revalidation and deletion

Manifests are accepted only from the private state directory (0700) as 0600 files owned by the user, and every entry must be
exactly what the inventory would have produced: the id is recomputed from the path, the real path must match, and the
(kind, path) pair must be re-discovered under the configured consumers, so an edited or stale manifest cannot point
`apply` at another directory. A deletion root may never equal or contain a protected root (`$HOME`, `~/.claude`,
`~/.codex`, `~/.ssh`, `~/Library`, the developer tree, ...). `apply` then re-measures and re-classifies each entry
immediately before deleting it. It skips the entry if the path is gone or
is now a symlink, the inode changed, a handle or live session appeared, a marker appeared, or the top levels changed since
the manifest (any class: a changed entry needs a fresh manifest). Deletion uses the fd-based symlink-safe remover and never follows a link. Every decision is appended to
`gc-audit.jsonl` (0600). A manifest generated for a different owner is refused.

## Hardening from the independent review (PR #138)

- Open-handle detection compares the root both as listed and resolved, case-folded (`/tmp` is `/private/tmp`).
- The protected-root guard compares case-folded, NFC-normalised paths and inodes (APFS is case-insensitive).
- Removal opens the resolved parent without following a link, looks the leaf up relative to that descriptor, requires the
  manifest's device and inode, and removes from the descriptor. A second `lsof` runs immediately before each deletion.
- Unknown session liveness (missing or unreadable sessions directory, an unparseable record) and unattributable scratch are
  class C, not "owner not alive".
- A receipt is read only when it is a small regular file owned by this user that is not group- or world-writable
  (not `umask 002` output); a forged receipt is ignored, so it cannot promote a directory to A.
- Worktrees are scanned six levels deep for credential and evidence names (dependency and build trees skipped), because
  `git status` does not show ignored local files such as `.env.local`. A failing `git status` is `unknown`, and git runs
  with `--no-optional-locks`.
- Known limits: nested mount points are not detected before `rmtree`; submodule checkouts look like worktrees; class B is
  always an exact-path ASK.

## Retention and reclaim order (warm caches)

Keep a warm Cargo target when its cold rebuild is more expensive than the space it holds and the floor is not threatened.
When space must be recovered, take candidates in this order: reproducible with the cheapest rebuild first
(package caches, IDE caches), then foreign private targets idle longest with no handle, then superseded artifacts. Never
take the machine-wide shared target to hit a number, and never touch unique QA evidence or a frozen release candidate.

## Cargo build-artifact lifecycle (SPE-161)

One policy for every Rust project on the host. It reuses admission classes, the 100 GiB floor and `apply`; it adds no hook, no
gate before commit or push, and no mandatory `cargo clean`.

**Status.** Implemented: the `CARGO_INCREMENTAL=0` default for `build-cold-isolated` (`disk-admission.py run`), whole-private-target removal
through `apply`, whole `<profile>/incremental` directories as a class B `cargo_incremental` kind (explicit `--ids`; `apply` takes Cargo's
build locks first and skips a target whose lock is held; a missing lock file fails closed; never `deps/`, never the target root), an
owner receipt written by `disk-admission.py run` and the queue claim into an isolated target that call itself creates (a `build-cold-isolated`
job with an explicit `CARGO_TARGET_DIR`; never the shared target, a symlinked path or an existing directory), `scripts/cargo-deps-reclaim.py`
for shared `debug/deps` (below), and the existing disk tiers. Nothing here runs automatically: every reclaim is an explicit command.

**Shared `debug/deps` reclaim (`cargo-deps-reclaim.py`).** `classify` is read-only, resumable by hash-prefix partition and time-bounded
(default 300 s per run; the full measured `deps/` of about 2.9 million files takes two runs). `apply` is a dry run unless `--execute`.
Attribution is the artifact's own recorded `CARGO_MANIFEST_DIR`; it removes only `rcgu.o`, `.o`, `.rlib` and `.rmeta` files whose root is
gone under a prefix that still exists, never `.d` metadata, executables or libraries (a QA ledger may reference a test binary). It holds
Cargo's build locks for the run (a lock it cannot take means a build is active and nothing is deleted), refuses a `.ca-keep` marker,
unlinks an inode only when every hard link is in the deletion set, re-checks inode, link count, mtime, age and the root (absent, no symlink on the way, prefix still mounted) right before each batch is
unlinked, and stops when a batch frees under 30% of its estimate. Estimates are hard-link-deduplicated and printed apart from the measured
free-space change, which is the only reclaim figure. Measured limit of the evidence: in the 2026-11-08 run only about 4% of the bytes
(about 9 GiB of 305 GiB) carried a recorded root that was gone; about 280 GiB had no recorded root and stays.

**Ownership.**

| Target | Owner and rule |
|---|---|
| Machine-wide shared target (`build.target-dir` in `~/.cargo/config.toml`) | Serial, interactive builds of compatible projects only (same toolchain, same profile and feature set, else fingerprints churn and the cache thrashes). Never cleaned wholesale, never deleted to hit a number, no per-artifact deletion by age (see below). |
| Isolated target (`CARGO_TARGET_DIR` under a private root, `build-cold-isolated`) | Owned by the task that made it. Class A only with a receipt (`.ca-owner.json` with `"private": true` and the applying session's id, see above); otherwise `apply` returns ASK. Removed by that task through `apply` when it finishes.  |
| QA evidence or release-candidate target | Unique output: keep it, mark it (`.ca-keep`), never reclaim it without the exact-path ASK. |
| Another project's target (`nda-targets`, `private-target-*`) | Foreign. Inventory only; class B ASK. |

Two projects never share one target when their toolchain, profile or feature set differ. A job that needs a concurrent build uses an
isolated target (admission refuses two jobs on one `cargo-target:` key, and `docs/RESOURCE-ADMISSION.md` sizes the reservation).

**Incremental compilation** is the measured source of runaway growth (357 GiB of session directories in the shared target,
19,352 entries, 264 GiB older than 30 days, SPE-109). Policy by workload:

| Workload | Policy |
|---|---|
| `build-cold-isolated` (one-shot QA, release, per-ticket cold build) | `CARGO_INCREMENTAL=0`, exported by `disk-admission.py run` when the job leaves it unset (`CLASS_ENV`). A job that sets it keeps its value. |
| Interactive iteration in the shared target | Keep Cargo's default; warm rebuild speed is the point. Old incremental sessions are swept by a bounded, reviewed one-off (see Status), never by `cargo clean`. |
| Real debugging that needs full symbols | Opt in per run (`CARGO_PROFILE_DEV_DEBUG=2`), not as the default. |

Reduced default debug information (`CARGO_PROFILE_DEV_DEBUG=line-tables-only`) and `split-debuginfo` are **not** changed
globally: they change fingerprints (one cold rebuild per flip) and need measured regression evidence per project first. Do not
edit `~/.cargo/config.toml`, a workspace `[profile]` or the toolchain for this policy.

**Reclaim scope.** Prefer, in order: (1) whole private targets the task owns; (2) Cargo's own scopes on a target the caller
owns (`cargo clean -p NAME`, `--profile NAME`, `--target TRIPLE`, `--dry-run` first; `--workspace` or no scope empties the
target); (3) whole `incremental` directories through the `cargo_incremental` kind of `resource-lifecycle.py` (manifest, explicit `--ids`, audit line); (4) `cargo-deps-reclaim.py` for the shared `debug/deps` with its recorded-root proof. Not allowed:
deleting files from the shared `debug/deps` by age, by crate-name prefix or by guessed `.o` ownership; touching `.fingerprint`
or `*.d` metadata; any shared-target deletion without proof of orphaning and a bounded plan. `.fingerprint` presence is not proof (measured: only 0.0025 GiB of
`deps/` lacked an entry). Accepted proof is the artifact's own recorded `CARGO_MANIFEST_DIR` (from its `.d` file) no longer existing on disk,
re-checked at deletion time, the file unchanged since the scan and older than a day, and every hard link of the inode removed (a partial
unlink frees nothing). Never during a running build of the same workspace. Uncertain artifacts are preserved and listed.

**Measuring.** `deps/` holds about a million tiny `*.rcgu.o` objects that Cargo hard-links (up to dozens of links per inode), so a per-entry
`st_blocks` sum over-counts (measured 82.5 GiB per entry versus 51.8 GiB of unique inodes in the same sample). Size and expected
reclaim are computed per unique inode; `du` or a shell glob over `deps/` does not finish in a reasonable time, so use one streaming
`scandir` pass with a five-minute cap and a TSV, never one subprocess per artifact.

**Thresholds.** The existing disk tiers apply unchanged: below 100 GiB heavy work is refused (`HEAVY_FLOOR`), the emergency latch sets below 20 GiB and releases
at 50 GiB. Warning is the `low` tier. A target larger than its class estimate (`disk_gib`) is a signal to
sweep or isolate, never an automatic deletion. Measure free space on the Data volume before and after every cleanup batch and stop on
any inconsistency.

**Per-worktree target reclaim (`target-reclaim.py`, HORO-2959).** Reviewed form of the one-off reclaim of whole `target/` directories of per-ticket
worktrees (regenerable build output only). `plan` is read-only and prints every entry with a size estimate, plus a reason code for each skipped
one; `apply` deletes; `status` prints ledger totals. Output is JSON lines.

*Eligibility.* Every check fails closed (timeout, error, unreadable queue, stderr from `lsof`) and the entry is checked again for each deletion.
The target is not a symlink, lies inside `--root` (default `~/Bryant-Developments`), is not the shared target, `.cargo` or `private-target-*`, has
no evidence/qa/release/credential in the path, no `.ca-keep`, and no whitespace, `"`, `\`, `{`, `}` or control character in the path. Its top level holds only
Cargo's debug set (`debug`, `doc`, `tmp`, `.fingerprint`, `.rustc_info.json`, `.rustdoc_fingerprint.json`, `CACHEDIR.TAG` (required, with Cargo's signature, because `cargo clean` refuses without it), `.future-incompat-report.json`,
`.metadata_never_index`, `flycheck*`); anything else (`release`, target-triple dirs, `distrib`, `package`, `nextest`, `llvm-cov*`, `criterion`,
unknown) skips it as `contains-release-or-evidence`, unless `--include-release` is given and the marker has `allow_release: true`. The worktree
is a linked worktree (`.git` is a file) unless `--allow-main-checkout`; the current uid owns the target; `Cargo.toml` is present; HEAD is contained
in `origin/main`, `origin/master`, `remote/main` or `remote/master` and the tracked tree is clean; `.git` HEAD and index idle for
`--min-idle-hours` (default 72, never under 24 or the marker's value); no file in the target written inside that window; no open handle
(`lsof +D`, bounded); no non-terminal `disk-admission.py queue status` entry overlapping the worktree in either direction (a live row without a
worktree is unreadable and fails closed); no cargo/rustc whose cwd lies in the worktree and no other process whose whole command line names the worktree, under its resolved or its unresolved spelling (path-boundary match, so
`fornax-x` never blocks `fornax`; this process and its ancestors are ignored). Any other process naming a worktree, such as an editor or
`claude --add-dir`, makes that entry skip conservatively; not in `--exclude`/`--exclude-file`; and no `rust-toolchain(.toml)` that is not a small regular file or that sets `path`.
Squash-merge repositories (path matching `--squash-pattern`, default `agent-assembly|aasm`; empty or invalid patterns are refused) need
`--allow-squash` and a `--pr-proof` file keyed by worktree realpath naming `MERGED` at the exact current HEAD.

*Deletion.* Order per entry: `du`, then all checks, then the ledger reservation, then path identity (symlink, abspath, root containment, same device as the data volume) and the same cheap deterministic checks again (queue, `.ca-keep`,
contents allow-list, `CACHEDIR.TAG`, tracked-tree status, recent-write scan, handles, cwd/ps), then path identity once more after the slow scans, then
`<cargo> clean --manifest-path <wt>/Cargo.toml --target-dir <target> --config build.build-dir=<TOML-quoted target>`. Cargo is the absolute
`--cargo` path (default `~/.cargo/bin/cargo`, never PATH; must be a regular executable owned by root or the user and not group/world writable),
the working directory is the ledger directory, `RUSTUP_TOOLCHAIN` is set from `--toolchain` (default `stable`), and `CARGO_*`, `RUSTC*`,
`RUSTFLAGS` and `RUSTDOCFLAGS` are dropped from the environment, so nothing in the worktree chooses what runs. A failed recheck releases the
reservation uncharged. A window between the last recheck and the clean remains and cannot be removed without a kernel-level lock; the
checks narrow it, they do not close it. Git calls run with fsmonitor and hooks disabled; a directory still present after the clean is reported and stops the run. Never `rm -rf`.

*Authorization.* Each run needs a marker `target-reclaim-consumed-<id>.json` (`authorization_id`, `cap_gib`, `started`, `root`, `expires`,
`allow_release`, optional `min_idle_hours`) in the ledger directory (`~/.cache/coding-agent-environment/reclaim`). `--root` and `--cap-gib` must
match it and it must not be expired. **The marker is an honor-system, same-uid gate, not an owner-only control**: any process running as this user
can write one. It stops accidental and unreviewed runs, not a hostile local process. The append-only ledger `target-reclaim-<id>.jsonl` (file 0600,
directory 0700, flock + fsync) takes a `reserved` charge before deletion and finalizes it to max(estimate, min(measured `df -kP` delta, 2 × estimate)) (a deliberate conservative over-charge: the delta can include
other processes' frees, so it is capped; the cap itself is an honor-system same-uid limit, not a hard one); a crashed run
leaves its reservation counted in full. A torn trailing line (a crash mid-append, never before a deletion) is ignored and trimmed at the next open;
unparsable content anywhere else refuses the run. `--root` must be at least three path components deep, not `$HOME`, and on the same device as `/System/Volumes/Data`. An empty leftover
`target/` counts as removed. A whole directory is never partly deleted, so an entry larger than the remaining cap is skipped,
and `apply` refuses when under 1 GiB remains. It also stops at `--target-free-gib`, at the cap, on a failed deletion, on an unreadable `df`, and
when free space drops by more than 2 GiB across a deletion. There are no environment-variable hooks; tests inject a `Runner` through
`main(argv, runner=...)`. One opt-in test runs a real `cargo clean` (set `TARGET_RECLAIM_REAL_CARGO=1`; only the test file reads it) and checks
that `Cargo.toml`, `Cargo.lock` and `src` survive.

*Marker lifecycle (deadline visibility).* The marker's own `expires` is a separate deadline from the script's allowlist and from any PR. `target-reclaim.py status --authorization-id <id>` now always prints a `marker` object: `state` (`absent`, `unsafe`, `invalid`, `valid`, `expiring` within 7 days of the deadline, or `expired`), `expires`, `remaining_s`, `cap_gib`, `root`, `allow_release`, `min_idle_hours`, and for `expiring`/`expired` a `renewal` text naming the smallest decision: an owner-written marker with a new authorization id and the same scope. The tool never writes, renews or extends a marker. `scheduler-observe.py` (the read-only observer each supervisor tick already runs) watches the newest marker (`--reclaim-dir`, default the ledger directory) and reports each transition once: `expiring: renewal decision due`, `expired: reclaim apply refused, other work unaffected, renewal decision needed`, and `renewed (<id>)`; an unchanged state is never repeated. The observer's first successful reading of the marker (a first run, a state file written before this source existed, or a source that failed until then) reports a marker that is already due once and then stays quiet; marker files that cannot be read (corrupt or with unsafe permissions) are counted and reported once as unreadable, and never replace or hide the state of a readable marker. After the deadline only `apply` refuses (`authorization-expired`); `plan`, builds, admission and every other tool never read the marker.

*Status.* The tool and its tests exist in the repository. It is not installed, scheduled or enabled anywhere: nothing runs it automatically, and
every reclaim needs a fresh marker.

**Cost trade-off.** Dropping the shared `debug/deps` cost is a cold rebuild of every dependency for every project that uses it
(minutes to tens of minutes per workspace on this host), so the cache is kept unless it is proven orphaned or the floor is at risk.
`CARGO_INCREMENTAL=0` costs warm rebuild speed only on isolated one-shot targets, where there is none to lose.

**Cleanup after a ticket or worktree.** The task lists the private targets it created in its closeout and removes them through
`apply` (class A); `post-merge-close` still removes only the worktree.

## Cleanup triggers

| Trigger | Action |
|---|---|
| Task or PR finished | The creator removes only what it made and receipted, through `apply`. Worktrees: owned, inactive, clean, fully reconciled only (never a broad prune). |
| Obsolete worktree | Appears as class B (clean, upstream-reconciled) in the next inventory; removed on an ASK for that exact entry. Its reasons say `branch-merged-into-default` (HEAD is an ancestor of the remote default branch, local refs only) or `branch-merge-unverified` (not an ancestor, or no upstream to compare with: open work, or a squash or rebase merge that ancestry cannot see). Ask first for the `branch-merged-into-default` entries; a `branch-merge-unverified` entry needs the PR state checked before it goes into an `--ids` list. |
| Expired QA scratch | Scratch of a dead session is class B and may hold unique evidence. Evidence worth keeping belongs under `~/.local/state/` or in the repository, not `/private/tmp`. |
| Pressure tier `low` or lower | Run `inventory`, use the class B manifest for the ASK, never improvise `rm`. |

## Why `/private/tmp` is not a safe home for evidence

During this campaign a ledger and an owner packet written under `/private/tmp/claude-*/.../scratchpad` vanished, and several
scratch directories show one identical modification time. macOS ships a temp-file reaper (`/usr/libexec/dirhelper`) that
removes files unused for days. The deletion is consistent with that but unproven (there are no logs). Treat anything under
`/private/tmp` as disposable by the OS, not only by other sessions.

## Why the disk keeps refilling (measured on the personal host, 2026-10-29)

- The SPE-109 gate hook is installed but in **warn** mode (no `mode` file): the audit log holds about 1,100 heavy
  classifications, none ever denied, 73 of them while the tier was `low`.
- The snapshot refresher is not installed (the snapshot is days old) and no reservation exists. Nothing reserves bytes.
- Callers pick their own `CARGO_TARGET_DIR` (per-ticket private targets accumulate in `$HOME` and the developer tree).
- The gate sees Claude's Bash tool only. Codex, launchers, `make`/`just`/`npm run`, IDE analysis and product scripts bypass it.

## Operator decisions (not taken by the agent)

1. **Enforce mode** (create the `mode` file with `enforce`). At the current tier this immediately refuses all heavy work in
   every session, including release qualification, so the timing is the founder's decision.
2. **Install the snapshot refresher** (`disk-admission.py refresher-plist`, steps in `docs/STORAGE-INTEGRATION.md`).
3. **Per-product wrappers**: each product repo (AASM, Fornax, NDA, ...) runs heavy commands as
   `disk-admission.py run --bytes N --label L -- COMMAND`, and uses a bounded, named target directory. Each is a ticket and
   PR in that repository.
4. **Class B manifests** are deleted only after the founder's exact-path ASK.

## Classifier correction (2026-11-19, SPE-176)

`~/.cargo/shared-target/debug/incremental` (about 67 GiB) was classified C by `credential-name` and `evidence-name`, so the
documented `cargo_incremental` reclaim scope could never be used. Cause: `measure` scans the top level of a `cargo_incremental`
directory and applies the filename regexes; rustc names each directory `<crate_ident>-<hash>`, and test crates are named
after what they test (`agent_id_bound_to_token_test-<hash>`). A filename is not evidence of a secret.

| Measured (names only, 2026-11-19) | Count |
|---|---|
| Top-level entries | 10,357 |
| Matching `credential-name` (credential 98, secret 33, token 12) | 143 |
| Matching `evidence-name` (evidence, ledger, attestation, receipt, manifest) | 426 |
| Entries not shaped `<crate_ident>-<13 base36>` or not a directory | 0 |
| Session dirs `s-<a>-<b>-<c>` / lock files `s-<a>-<b>.lock` inside crate dirs | 7,046 / 15,576 |
| Any other entry, link or non-regular file inside a crate dir | 0 |
| Crate dirs with no entry at all | 0 |
| Crate dirs holding only lock files (rustc leaves them after a session dir is collected) | 6,139 |
| Regular files inside session dirs (all 7,046 listed) | 258,128 |
| Non-regular or unknown-named entries inside session dirs | 0 |
| Largest lock file (limit 0 bytes: any content under a lock name is rejected) | 0 bytes |
| Smallest / largest `.o` (zero-size `.o` rejected) | 584 B / 12.7 MiB |
| Largest `metadata.rmeta` (no size bound: 47.4 MiB observed, a x4 bound would not stop a hidden secret) | 47.4 MiB |
| Session dirs named `...-working` (accepted, rustc's own in-progress suffix) | 22 |
| Session-dir files with link count above 1 (hard-link check not used: rustc hard-links work products) | 235,081 of 259,566 |

Closed set inside a session dir, all regular files: `dep-graph.bin`, `dep-graph.part.bin`, `query-cache.bin`, `work-products.bin`,
`metadata.rmeta`, and `<25 base36>.o`.

Fix: `is_generated_incremental_tree` verifies positively, to session-file depth, that every top-level child is a non-empty
`<crate_ident>-<13 base36>` directory holding only `s-*-*-*` session dirs (containing only the closed set above, as regular files) and
empty `s-*-*.lock` regular files, with no symlink anywhere. Only then are the two name markers dropped for
`cargo_incremental`. A crate dir with only lock files is accepted because 6,139 real ones are exactly that. Any deviation, unreadable entry or exhausted entry (1,000,000) or time (20 s) budget keeps the old behaviour for the whole
directory. `keep-marker`, escaping symlinks, `.ca-keep`, open handles, live sessions, build locks and protected roots are unchanged,
as are `cargo_target` and every other kind, the `evidence_free` receipt rule, `apply` and revalidation.

## Routine worktree housekeeping (SPE-217)

Worktrees accumulate because `post-merge-close` only runs when a ticket completes the full loop, and the 2026-12-13 inventory found 961
clean upstream-reconciled and 270 unpushed worktrees (about 129 GiB each) across the development tree. There is no new daemon: the existing
pieces are enough, and removal stays an ASK.

1. Run `inventory --only worktree` as its own background pass (about one second per worktree, so roughly 20 minutes for 1,200; the load
   gate applies). Do it when the disk tier is `watch` or lower, or about weekly, not on a timer that reads the whole tree.
2. Take the class B manifest. Select entries whose reasons include `branch-merged-into-default`; for the rest, check the PR state first.
3. `apply --manifest ... --ids <comma list>` is the single ASK for that exact list. Each removal is revalidated (identity, handles,
   markers, live session) and audited in `gc-audit.jsonl`.
4. `apply` removes the directory and then only that worktree's registration (`.git/worktrees/<name>`, verified two-way before it is
   deleted). It never runs `git worktree prune`, which would also drop another session's registration whose directory is momentarily
   missing. The branch ref is kept. Registrations of worktrees removed by other means stay stale until their owner removes them.
5. Dirty, unpushed, credential-marked, live-session or `git worktree lock`ed worktrees stay class C and are never offered.

## Docker Desktop storage (SPE-217)

Docker's disk image is not under `resource-lifecycle` (its contents are not paths on the host), and it has its own ownership
problem: anonymous volumes and test images outlive the session that made them. `scripts/docker-inventory.py report` is read-only
and classifies what `docker system df -v` already lists.

| Resource | Class | Handling |
|---|---|---|
| Image used by any container, running or stopped, or whose count Docker did not report | in-use | Never removed; unknown counts fail safe. |
| Image with a registry digest for that repository:tag, unused, in `PUBLIC_NAMESPACES` (Docker official images, mcr.microsoft.com, quay.io/pypa, quay.io/keycloak) | public-pulled | Re-pullable. The only class with a removal line (`docker rmi -- <ref>`, no `-f`, ref checked against Docker's grammar). |
| Any other pulled image (another Docker Hub organisation, ghcr.io, `*.pkg.dev`, `localhost`, ...) | other-pulled | Reported only: a private repo or a moved tag cannot be re-pulled. |
| Untagged image | dangling | Reported only: a QA record may still cite its id. Search the evidence locations for the id first. |
| Image built here (no registry digest) | local-build | Reported with its owner (Eridanus, Horologium, Fornax, Circinus, Libra, AASM, Local Agent, NDA by name); the owner decides. |
| Volume referenced by a container | attached | Never removed; it is that container's data. |
| Anonymous volume (64-hex name) with no container | anonymous | Can still hold a database. Never removed without the content audit below. |
| Named volume | named | Created on purpose (compose project, cargo cache, QA target). Reported with its owner. |

**Content audit before removing any volume.** Copy the volume into a scratch volume (`alpine cp -a`, source mounted `:ro`, no network),
then for a Postgres data directory start nothing: run `postgres --single -D /data -j template1` from the matching major image
(version from `PG_VERSION`) to list databases and, per database, user tables with `reltuples`; add `pg_controldata` for the time
of the last checkpoint. Keep the resulting audit (database names, table names, row estimates, last activity) with the
Jira record before deleting; a local copy may also go under `~/.local/state/coding-agent-environment/docker-audit/`. A volume whose databases or tables look like retained evidence, or which belongs to a running
campaign, stays. Nothing here removes a volume by age alone.

**Host free space lags.** Docker Desktop returns freed blocks to macOS lazily; judge a reclaim by host free space measured later,
not by `docker system df` alone.


### Moving Docker's disk image to the external volume: readiness only (SPE-611)

`scripts/docker-external-readiness.py` is read-only and answers "is it safe to ask the founder to move `Docker.raw` to the enrolled volume".
It never starts, stops, moves, prunes or configures Docker and never writes `Docker.raw` or `settings-store.json`.

| Subcommand | Verifies |
|---|---|
| `check --json [--manifest-out F]` | Volume identity against the enrolment (exists, is a real mount point, UUID equals the enrolled one; unmounted, a plain directory or a changed UUID is FAIL with a named reason); target free >= 1.5 x allocated `Docker.raw`; internal free after a rollback copy still >= the admission floor (`HEAVY_FLOOR`, never lowered); `Docker.raw` present, allocated vs virtual size, sparse; quiet window (no CLAIMED/GRANTED container-suite or `docker` queue entry); the one-off saving and the measured per-job fall (NOT_MEASURED when the evidence is insufficient). `--manifest-out` records image ids/tags and volume names. A stopped Docker is NOT_RUN (verdict INCOMPLETE), never started. |
| `compare --manifest BEFORE --manifest AFTER` | Any image, tag or volume present before and missing after (exit 1). Additions are not a loss. |
| `plan [--measure]` | The restart and rollback steps; a copy-time estimate only with `--measure` (one temp file <= 256 MiB on the verified volume, deleted afterwards), otherwise NOT_MEASURED. |

`docker_volume_ok()` (importable) is the guard a `docker`-keyed job asks: OK while Docker's `DataFolder` is not on the enrolled volume (today
always, no behaviour change); once it is, OK only while the identity check passes, else REFUSE so the job waits and never falls back to the
internal disk. It is not wired into `heavy-run` or the scheduler yet; the later reviewed change is one call in the `docker`-key start path:
`ok, why = docker_volume_ok(); if not ok: stay pending with why`.

Explicitly NOT done: no Docker restart, no migration, no prune or deletion, no Docker Desktop setting change. The move itself stays Docker
Desktop's own Settings > Resources > Advanced > Disk image location, under a separate founder approval, with the guard wired first.
