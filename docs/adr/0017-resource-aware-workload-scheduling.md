# ADR 0017: Resource-aware workload scheduling (SPE-150)

Status: accepted for the repository. **Revision 3 (SPE-172, draft, awaiting owner sign-off) records the first trial evidence and revises the
third-lane protocol; it does not enable a third lane.** Revision 2 (SPE-160) adds the machinery for a **second heavy lane** and the evidence tooling for
a conditional third. **The cap is 2 in the stable and wide tiers, set by the single constant `HEAVY_LANES` in the final "flip"
commit described below; reverting that commit restores 1 and is the rollback.** **Revision 7 (SPE-160) enables the third lane as a monitored,
reversible pilot (`THIRD_LANE_ENABLED = True`, wide-tier cap 3) on the owner's instruction of 2026-11-16, ahead of a trial PASS; the lane-3 trial
evidence (revision 6 criteria) is still collected to decide whether to keep it as the default, and reverting the revision 7 pull request is the
rollback.** Supersedes the clause "One heavy lane" in decision 3 of [ADR 0015](0015-memory-aware-admission-and-gh-first.md);
the rest of ADR 0015 stands. **Revision 8 (SPE-176) merged a fourth-lane mode that shipped off; revision 14 enables it as a monitored, reversible pilot (`FOURTH_LANE_ENABLED = True`) after revision 13a closed its head-protection prerequisite.**

## Context

ADR 0015 fixed "one heavy lane" because it was the only safe rule available: admission knew bytes of disk and process names, not
what a job needs. The rule is safe and wasteful at once. A small crate build and a workspace build both take the whole lane, while
the host may have most of its memory and cores idle. SPE-150 replaced the lane count with a model of what each workload costs, and
shipped it behind the old cap so it could be measured before it decides anything.

## Decision

The intended long-term rule is admission by a measured resource budget; "one heavy lane at a time" is a cap, not a permanent rule. Revision 1 shipped the budget beside the cap; revision 2 (below) makes it decide for lanes beyond the first.

1. **Workloads, not processes.** A workload is a process tree (the wrapper that exec'd the job and every descendant), owned by one
   reservation or queue entry. Admission reasons about owned workloads; an unowned running heavy tree is *unmanaged*.
2. **Declared cost.** A job declares a class (`build-crate`, `build-workspace`, `build-cold-isolated`, `container-suite`, `light`,
   `remote`) and may raise, never lower, the class estimate of memory, cpu slots and disk. A record with no class keeps the legacy
   meaning: the whole budget and all cores.
3. **Budget arithmetic, under the existing lock.** projected memory = host used + the unmeasured remainder of every owned workload
   (estimate minus measured resident memory, measured only if the sample is newer than the record) + 8 GiB per unmanaged tree + the
   request. A request fits only if projected <= RAM x (1 - headroom), cpu slots <= cores, no exclusion key is shared, the 100 GiB disk
   floor holds, and the band is not RED. The host is sampled before the lock, never inside it.
4. **Bands.** GREEN (all memory-admission EXIT bounds met), AMBER (not RED, some EXIT bound unmet) and RED (any ENTER refusal or
   unreadable input). Headroom 0.30 in GREEN and 0.40 otherwise. The load used for banding is corrected for admitted work.
5. **Exclusive key = the resolved target directory.** Two live workloads must not share a Cargo target directory (or the Docker
   daemon). Every gate that may run beside another workload uses its own `CARGO_TARGET_DIR`; a shared `build.target-dir` is a hidden
   second resource the budget cannot see.
6. **Banded per-job caps.** The grant carries jobs and test threads by band: GREEN the class values, AMBER the larger of `min_jobs`
   and half the request, RED none. They are exported to the job's environment only for a declared Cargo class, only from a budget with
   status ok, and never above the job's own setting.
7. **Shadow first.** Each step ships recorded and unenforced, with the old rule still deciding, and moves only on measured evidence
   and an authorized change. The budget is computed beside the lane cap and reported as `fits_if_cap_were_2` (and, since revision 2,
   `fits_if_cap_were_3`).

**Invariants that no step may weaken:** atomic admission (check and record under one lock), headroom, ownership (a lane is freed only
on proof the whole workload ended), FIFO queue order, backpressure (a refusal keeps the grant and the reason names the resource and
numbers) and no preemption (nothing is signalled, released or reaped on behalf of another job).

## Current state (honest)

| Piece | State |
|---|---|
| Lane cap (`HEAVY_LANES`, read through `heavy_lane_cap()`) | **2** in stable and wide (the flip commit of revision 2; 1 before it and again after its revert); never above `LANE_CEILING` = 3 |
| Declared classes and estimates | shipped (PR #171); a declared estimate is what lane 2 is charged |
| Resource budget and `fits_if_cap_were_2` / `fits_if_cap_were_3` | reported everywhere (#174); **enforced for lanes 2 and up** (revision 2) |
| Reservation-aware memory veto | shipped (#175); its cap now follows `heavy_lane_cap()`; a second tree also needs the EXIT bounds |
| Banded per-job caps in the child environment | shipped (#176); revision 2: RED exports `min_jobs`, an unavailable budget exports the declared figures, oversized integers are safe, the exported jobs are recorded as `granted_jobs` |
| Third lane | **enabled as a pilot** (`THIRD_LANE_ENABLED = True`, wide tier cap 3, revision 7); reverting that change restores two lanes |

The constants (class estimates, 8 GiB allowance, headroom, `host_used` = active + wired + compressed pages) are guesses until measured.

## Staged concurrency: what had to be measured first (revision 1 list, status in revision 2)

Revision 1 recorded what a raised cap needs. Their status after revision 2:

1. Shadow `fits_if_cap_were_2` against real contention: now collected as trial telemetry (see "Trial plan"); the cap-2 trial is the
   first real data. Measurement lines carry `swap_used_bytes` and the budget verdict is logged per site.
2. The cost of the host sample on `reserve`, `claim` and the 60 s snapshot, and the 3 s deadline margin: unchanged and still open. A
   sample that misses its deadline now means **no second lane** (never a guess), so the cost shows up as lost concurrency, not risk.
3. Calibration of `host_used` and the class estimates against measured peaks: still open. **Estimate recalibration needs measured
   evidence from the trial and is deliberately not part of revision 2**; the constants are unchanged.
4. RED must still export `min_jobs`: done (revision 2).
5. A guard for oversized integers: done (revision 2).

## Revision 2: two heavy lanes (SPE-160)

### Instruction

Recorded in Jira SPE-160 (founder, 2026-11-08), summarised here, not a verbatim quote: raise the normal heavy-lane concurrency from
1 to 2 and keep 3 as a conditional ceiling; keep the `HEAVY_FLOOR` disk reserve, strict first-in-first-out queue fairness and active
job claims; use per-job CPU, memory and disk estimates and Cargo job limits so concurrent builds do not each claim the whole machine;
never interrupt or requeue a running job; collect trial telemetry; under pressure stop admitting and let active jobs finish; have the
admission logic tested and the rollback documented before rollout.

### Design

- **One function decides the lane count.** `heavy_lane_cap(tier, latch)` is 0 while latched or below stable, `HEAVY_LANES[tier]`
  otherwise, plus one in the wide tier only when `THIRD_LANE_ENABLED`, and never more than `LANE_CEILING` (3). `reserve`, `queue
  advance`, `queue claim`, `snapshot` and the budget all read it. `memory-admission.py` derives its cap from the same function (the
  widest cap of any tier, since it cannot see the tier; the disk gate applies the tier's own) and falls back to 1 if it cannot load
  it. There is no runtime flag file: a file an agent can write is a forgeable cap.
- **Lane 1 is exactly today's rule.** The disk tier, latch, byte floor, ownership and queue order admit it, and it never reads the
  budget, so a failed host sample cannot stop a lone job.
- **Lanes 2 and up also need the budget** (`_budget_refusal`): a host sample, a budget with status ok, `would_admit` (which already
  honours the tier's cap, the CPU sum, memory headroom, exclusion keys, the byte floor and refuses a request with no estimate) and
  band GREEN. A missing, failed or timed-out sample means an effective cap of one. A refusal reason starts `budget: ` and lists the
  resources that failed. A same-process refresh of an already running reservation is exempt from the budget (it holds its lane), so
  a running job is never refused its renewal because the host turned AMBER.
- **Strict first-in-first-out grants.** `queue advance` grants the head, recomputes the budget beside that grant from the same host
  sample, and tries the next entry; it stops at the first entry that does not fit, so a smaller later entry never overtakes a larger
  head (amended by revision 9: bounded backfill past a head blocked only by an exclusion key, shipped off). Bytes of grants made
  earlier in the same call count toward the 100 GiB floor. A claim re-checks the budget under the lock; a
  refusal keeps the grant (backpressure), and the grant window still lapses after an hour.
- **Per-job limits.** A job started by `run` or `run --queue-id` gets `CARGO_BUILD_JOBS` (and test threads) from the band: GREEN the
  class values, AMBER about half, RED the class minimum, an unavailable budget the declared figures, and never above what the job set
  itself. The value actually exported is recorded as `granted_jobs` on the reservation and on the CLAIMED holder (additive; not a
  declared field, not in the fingerprint). In the budget a running Cargo-class holder **without** a recorded `granted_jobs` is
  charged every core (and a lower recorded figure is charged as itself).
- **Production consequence.** Only Cargo jobs started through `run` / `run --queue-id`, and non-Cargo classes, export a job limit
  themselves. A holder created by the `reserve` CLI or by the non-exec `queue claim` CLI for a declared Cargo class records the
  `granted_jobs` it would have exported (the band grant, or the declared slots when there is no usable budget) and is charged those
  slots, not every core (SPE-171); the claim output carries `cargo_build_jobs` and a warning that the supervising process must run
  the job with `CARGO_BUILD_JOBS` at or below it. A legacy holder with no estimate, a classed record that carries no limit, and
  any job claimed before SPE-171 are still charged all cores or the whole budget and keep the second lane closed until they finish.
  The recorded non-exec limit is NOT enforced: nothing can make a supervisor honour it. The charge is a declaration; the safety net
  is the measured-load gate (`load_credit` is `min(slots, measured cpu rate)`, so a holder that really burns more than it declared
  still raises the load the next lane sees), not the charge. A non-exec refresh of an existing holder never changes its record. Both
  `queue claim` and `reserve` print `cargo_build_jobs` and the warning.
- **Pressure.** Lanes 2 and up need band GREEN: memory pressure level 1, swap I/O at most 4 MiB/s, compressor at most 25% of RAM and
  load per core (corrected for admitted work) at most 2.0, i.e. the memory gate's EXIT bounds. The memory gate also asks for these
  before it admits a tree beside a running one. AMBER or RED means no new concurrent job; lane 1 keeps today's ENTER thresholds.
  Nothing is ever signalled: active jobs finish.

### Shared-target limitation (read before expecting any speed-up)

Every live Cargo job in this environment shares one target directory (`cargo-target:/Users/bryant/.cargo/shared-target`, the
exclusive key). The budget refuses two jobs that share a key, so **cap 2 yields no extra concurrency for ordinary builds until the
trial jobs run as `build-cold-isolated` with their own `CARGO_TARGET_DIR`**. Isolated targets are a byte reservation too (size them
with `--bytes`; delete them with the workload). That is the intended first use of the second lane and the substance of the trial.

### Trial plan

1. Run isolated, classified jobs (`--class build-cold-isolated`, own `CARGO_TARGET_DIR`) through `queue enqueue` and `run --queue-id`
   so that two overlap, with `disk-admission.py snapshot --json` refreshing every 60 s (the printed `refresher-plist`).
2. Compare overlapped runs to solo runs of the same class with `disk-admission.py queue trial-report --since ISO [--until ISO]
   [--baseline-since ISO --baseline-until ISO] [--json]`. It is read-only (writes nothing), takes no lock and reports per job the
   wait, run (an upper bound from the release time and a lower bound from the last sample) and queue-to-completion, peak concurrency
   and pressure, swap growth, minimum free disk, per class solo baseline versus overlapped slowdown and jobs per busy hour, and the
   share of budget verdicts with `fits_if_cap_were_3` true.
3. Third-lane criteria, all required (missing data is **insufficient**, never PASS): at least 10 overlapped finished jobs across at
   least 2 classes; median queue-to-completion at least 20% better than the solo baseline; worst class slowdown at most 1.6; no
   pressure sample above 1 during an overlap; swap growth at most 2 GiB; minimum free disk at least the floor plus 60 GiB;
   `fits_if_cap_were_3` true in at least half of the verdicts.

### Enabling a third lane

Only a separate, reviewed pull request flips `THIRD_LANE_ENABLED` to `True`. It must carry the `trial-report` PASS output and the
owner's sign-off, and is not auto-merged. `LANE_CEILING` is not raised by that change; raising it is a further decision.

### Rollback procedure

Revert the flip pull request's merge commit (it sets `HEAVY_LANES` stable and wide to 2, updates the pins and the status wording); nothing else needs to
change. Effects, in order:

1. The memory gate follows automatically (its cap is derived from `heavy_lane_cap()`); no second constant exists to forget.
2. Jobs admitted under cap 2 keep running and stay CLAIMED / reserved. Nothing is signalled, released, requeued or reaped. A lane is
   freed only on proof the whole workload exited, as always.
3. New work is refused with `lane-cap: N of 1 ...` until the count of live holders drops below 1; `queue advance` reports `lane
   occupied`. Snapshot shows `heavy_lanes_allowed` 1 with `active_heavy_jobs` 2 until one ends.
4. A GRANTED but unclaimed entry keeps its grant, but the grant window (1 h) may lapse before a lane frees; a lapsed grant becomes
   `EXPIRED` (terminal), so the owner re-enqueues it with `--again`, which puts it at the back (a fairness loss, not data loss).
5. While two holders are live after a rollback, a same-process `reserve` refresh by either is refused with `lane-cap` (as before
   this change); the running job is not killed, and its pid-bound reservation is simply not renewed.
6. Only `run` / `run --queue-id` record `granted_jobs`. A standalone `reserve` or non-exec `queue claim` holder records no job limit,
   so it is charged all cores and no second lane opens beside it.
7. Never run `queue release` or `queue cancel` on a running entry to "make room": release is for a holder proved gone, and neither
   touches a process.
8. Mixed checkouts are safe: a checkout still at cap 1 only refuses more, and it reads the new fields (`granted_jobs`,
   `swap_used_bytes`) as unknown keys. Verified by loading the pre-change script against a reservation, a CLAIMED entry and a
   measurement line that carry them.

## Revision 3: trial evidence and the third-lane protocol (SPE-172, draft)

Status of this revision: **proposed**. Until the owner signs it off, the text above ("Trial plan", step 3) is the protocol in force. The
code in this change implements the revised criteria below; `THIRD_LANE_ENABLED` stays `False` in every commit except the last, which is
the flip and must not merge until the owner has signed off and a `trial-report` PASS is attached.

### Trial evidence 2026-11-11

Measured by a read-only analysis of the queue state, receipts and measurement logs (no state was written). Logs rotate at 1 MiB, so
the verdicts cover about 12 h; the job and overlap figures cover the 63 h since cap 2 was enabled.

| Measure | Result | Reading |
|---|---|---|
| Budget verdicts | 2,887 | 88% came from stale cap-1 copies of the script: 116 of 133 checkouts still have `HEAVY_LANES` = 1 |
| `fits_if_cap_were_3` true | 3.4%, i.e. 12 of 358 revision-2 verdicts | Weighted by polling (one queue entry alone produced 125 of the 358), so it measures re-polling, not distinct situations |
| Reason: request had no class | 58.2% | Artifact: the request is charged as legacy (whole budget) |
| Reason: running holder charged 16 CPU slots, no `granted_jobs` | 25.4% | Artifact, fixed by PR #226 (not part of this change) |
| Reason: holder with no class charged the whole memory budget | 12.6% | Artifact |
| Reason: memory projected over the limit | 14.8% | Real in the model but uncalibrated. Container-suite memory lives in the Docker VM, so it measures about 0 while its 12 GiB estimate is charged on top of `host_used`: likely double counting |
| Reason: Docker exclusion key | 13.1% | Real |
| Reason: shared Cargo target exclusion key | 9.3% | Real |
| Reason: disk floor | 0% | Not binding |
| Minimum free disk | 149.0 GiB (159,936,757,760 B) at 2026-11-11T14:03:03Z | One job running, no overlap. Builds ran serially and grew the shared target by about 383 GiB; free fell from 203.7 to 149.0 GiB. The old criterion takes the minimum over all samples, so it measured the host, not concurrency |
| Overlap | 3 overlapped jobs, about 93 to 160 s of two-way overlap in 63 h | Peak concurrency 2, never 3; peak pressure 1; swap growth 0 |
| Throughput, nominal cap 1 vs cap 2 | 1.05 vs 1.45 jobs/h wall clock | Nominal, not a demonstrated gain |
| Wait median / p90 | 11 / 182 min at cap 1 vs 158 / 381 min at cap 2 | Dominated by about 41 h of Circinus container-suite jobs that share the Docker key |

Reasons overlap (one verdict can list several), so the percentages do not sum to 100.

**What the evidence shows.** The trial has not produced a third-lane signal in either direction: almost every refusal is an artifact of
stale copies, missing classes or an unrecorded `granted_jobs`; the real exclusions (Docker, shared target) are the declared limits of the
design; and there has been essentially no concurrency (a few minutes) to judge safety by. It does show that two criteria of revision 2
measured the wrong thing: the disk criterion (host-wide minimum, driven by serial shared-target growth) and the `fits_if_cap_were_3`
share (polling-weighted, and counting verdicts made on an empty host, which trivially fit).

### Revised stage-3 trial protocol

Criteria names are unchanged. Changes, all in `trial_report`:

1. **Stage gates** (`overlapped_jobs`, `overlapped_classes`, new `overlap_hours`) count finished jobs that ran with **exactly N jobs at
   once** (N = 2, `TRIAL_STAGE_N`, the stage that evidences a third lane), a job's figure being the larger of its sampled `concurrent`
   and the claim intervals. Required: at least 20 such jobs; at least 2 declared classes with at least 5 each (`unclassified` does not
   count); at least 5 h during which exactly N jobs were running. Previously: 10 overlapped jobs across 2 classes. A stage with less is
   `insufficient`, never PASS.
2. **`min_free_bytes`** is evaluated over overlap samples only (`concurrent` of at least 2) as `free - reserved >= floor + 60 GiB`, where
   `reserved` is the declared bytes of the jobs live at that sample; a sample whose live jobs have no byte figure is not evaluated. The
   window-wide minimum free disk and its time are reported (`window_min_free_bytes`, `window_min_free_at`) and are **not gated**. No
   evaluable overlap sample is `insufficient`.
3. **`fits_if_cap_were_3_share`** counts only verdicts made with exactly `TRIAL_STAGE_N` jobs running (`count == 2`: `fits()` is `count + 1 <= limit`, so a verdict with fewer
   running says nothing about a third lane), once per queue entry and situation (entry, running count, band and the *kinds* of resource reason: the text before the first colon, such as memory, cpu, byte floor or band RED; `excl_key overlap with ...` has no colon and keeps its clashing labels; the live figures in a reason's text do not separate situations); the required share (at least half) is unchanged.
   Known limits of the report, to be read with a PASS: reserved bytes are rebuilt from jobs claimed inside the window only (a job already
   running at the window start, GRANTED-not-yet-claimed entries and orphans are not counted, so the margin can be optimistic), and
   `overlap_hours` counts finished jobs only (an unfinished third job hides a three-way period as two-way).
4. Unchanged: median queue-to-completion at least 20% better than the solo baseline, worst class slowdown at most 1.6, no pressure sample
   above 1 during an overlap, swap growth at most 2 GiB.

### Prerequisites before a trial can say anything

1. Every checkout runs revision 2 code: bring the 116 stale checkouts to it, or route every job through one canonical copy of the script.
2. Every Cargo job goes through `run --queue-id`, so `granted_jobs` is recorded.
3. Every job declares a class; an unclassified job is charged as a legacy request and holds the second lane closed.
4. Recalibrate `host_used` and the container-suite memory so the Docker VM is not charged twice (open item 3 of revision 1).
5. Reject a misdeclaration such as q000389: a job declared `build-cold-isolated` whose exclusion key is nevertheless the shared target
   (it holds the key every other build needs while claiming isolation). Declare the key the job really uses.
6. Keep the logs for the whole trial: copy or raise the 1 MiB rotation so the verdicts of the full window survive (today about 12 h).
7. Reclaim disk to at least 200 GiB free before the trial starts; the shared target grew about 383 GiB in the observed window.

### The remaining gap

The only direct evidence for the third lane is a PASS from the revised `queue trial-report` over a window that meets the prerequisites.
Today there are 3 overlapped jobs and minutes of overlap against 20 jobs and 5 h required, and the two real exclusions (Docker key,
shared target) still serialise most work. Whether a third lane would help at all is therefore open; the trial of the second lane has to
run first, with the prerequisites in place.

### Consolidated sign-off statement

The owner is asked to sign off on this: (a) the evidence table is accepted as the record of the first trial; (b) the revised criteria
and prerequisites replace step 3 of the trial plan; (c) `THIRD_LANE_ENABLED` is flipped only by a separate pull request carrying a
PASS from the revised report; and (d) the flip, which lives alone in its own draft pull request, is the rollback
unit, must not merge before (c) is satisfied, and is reverted to restore today's state. Sign-off of (a) and (b) does not authorise (d).

## Revision 4: class memory estimates recalibrated against measured peaks (SPE-160)

Owner approval to recalibrate was given on 2026-11-12 with two conditions that this revision keeps: the 30% host headroom and every
existing admission safeguard are unchanged, and the overlap trial is rerun on real queued work after rollout.

### Why

The trial of revision 3 ran 23 real jobs and none overlapped (peak concurrent 1). The receipts show why: while q000391 (`container-suite`)
ran, q000396 (`build-crate`) was refused with `memory: projected 90.7 GiB > 89.6 GiB (RAM x (1 - 30%))`. The host sat at about 77 GiB
`host_used` when idle (about 73 GiB at the moment of the refused decision: 90.7 - 12 - 6 = 72.7 GiB), so the budget left was only 13 to 17 GiB, and the
12 GiB `container-suite` charge plus the 6 GiB request consumed it.
`host_used` was audited and is not the defect: it counts active + wired + compressed pages, which is lower than an Activity-Monitor-style
figure (about 73 GiB against about 88 GiB when audited). The host figure moves by a few GiB with other applications (73 to 77 GiB seen). The class estimates were the part not backed by measurement.

### Measured peaks (`disk-admission.py measurements`, process-tree RSS, solo runs, pressure 1 throughout)

| Class | Runs | Measured max (= p95) | Previous estimate | New estimate | Margin over measured |
|---|---|---|---|---|---|
| `build-crate` | 15 | 4.39 GiB | 6 GiB (2 + 1 x 4) | unchanged, 6 GiB | 1.37x |
| `build-workspace` | 18 | 4.90 GiB | 16 GiB (4 + 1.5 x 8) | 8 GiB (2 + 0.75 x 8) | 1.63x |
| `container-suite` | 17 | 1.98 GiB | 12 GiB | 4 GiB | 2.02x |
| `build-cold-isolated` | 2 | 4.51 GiB | 16 GiB | unchanged (fewer than `MIN_SOLO_RUNS` = 3 qualifying runs) | n/a |

Peaks are lower bounds (sampled about every 60 s), which is why every changed value keeps a margin of at least 1.6x (`build-crate` was not
changed and keeps its existing 1.37x). `container-suite` gets
the widest margin because its RSS excludes the Docker VM; the VM is resident memory already inside `host_used`, so it is not charged a
second time, but its growth during a build is not in the RSS peak. **That growth is an accepted risk of the 4 GiB value**: the 2x margin
and the revert trigger below are the only cover, so the overlap trial must also compare `host_used` before and during every
`container-suite` job, and a rise above 3 GiB reverts this row. No concurrent run has been measured for any class
(`concurrent=0`), so these values are solo evidence and the trial must confirm them under overlap.

### Effect, same inputs as the refused decision

With about 77 GiB `host_used` and a limit of 89.6 GiB: `build-crate` (6 GiB) next to a running `container-suite` projects to about
77 + 2 (residual of its 4 GiB charge over about 2 GiB RSS) + 6 = 85 GiB, inside the limit; two `build-workspace` jobs project to about
88.1 GiB, inside the limit by about 1.5 GiB. The second is deliberately tight: it admits only while the host is as quiet as it was, and
refuses otherwise.

### Safeguards and rollback

Unchanged: the 30% headroom, strict FIFO, the exclusion keys, the disk floor and the band logic. The constants stay in one table
(`WORKLOAD_CLASSES`). **Revert trigger:** any overlap sample with pressure above 1, or swap growth beyond the trial threshold, reverts
the two changed rows. Rollback is reverting this change.

### Trial report: overlap share and minimum samples (found by the first overlap, 2026-11-12)

The first two overlapped jobs produced `FAIL` with a "102x slowdown". It was a measurement artifact, not contention: q000419 was a 58-minute
`container-suite` job (about 315 samples, one at `concurrent` 2) compared against a baseline of short solo runs, and one concurrent sample
made the whole job count as overlapped. Two rules fix the report. Independent review found the first version of the change could turn a
FAIL into a PASS (a pressure sample inside a briefly overlapped job went unseen, and partly overlapped jobs joined the solo baseline), so the
final rules keep every concurrent sample of every job in the pressure check and keep any job that ever overlapped out of the solo baseline:

- A job counts as overlapped only when at least half of its sampled life (or, without samples, of its time) ran with another job
  (`overlap_share` 0.5).
- The share is counted in samples, not time, so uneven sampling intervals skew it; the 0.5 threshold is deliberately coarse.
- A comparison or share judged on a handful of samples is `insufficient`, not `FAIL`: slowdown and queue-to-completion need
  `jobs_per_class` (5) solo and overlapped runs in the class, and the fits share needs `min_verdicts` (10) distinct verdicts.

A later audit of the lane-3 verdicts (window to 2026-11-12 12:16 UTC, class estimates 8 / 6 / 4 / 16 GiB deployed and used by every entry enqueued
after 08:51 UTC) found the same polling weight again: the situation key included the reason text, whose "projected N GiB" changes on every poll,
so one entry waiting behind two running jobs produced a new "situation" per poll. Of 27 counted verdicts, 12 came from `la-cargo-25106` and 10 from
`la-cargo-51643`; the distinct entries were 6. Memory refused 21 of 27 (projected 93.1 to 99.8 GiB against the 89.6 GiB limit, an overage of 3.5 to
10.2 GiB, median 7.0), cpu refused 11 of 27 (12 of 16 slots in use, the third `build-workspace` asks for 8), and 10 were both. The key now uses the
reason kinds, which leaves 9 distinct verdicts on that window (4 of them fits, 0.444), one short of `min_verdicts` (10), so the share reads `insufficient`, not FAIL. A refusal that worsens between polls is still one verdict. This changes how verdicts are counted, not the share, the minimum, the 30% headroom or any admission check.

On the same window the corrected report reads `INSUFFICIENT`. The pass thresholds are unchanged, and the run-time comparison is still
within a class, so a mixed-length class remains a known limit that a larger trial averages out.

### What this does not do

It does not enable a third lane and does not change a trial criterion. #229 stays unmerged until a trial report passes on real data.

## Revision 5: a class-aware third lane, trialled in shadow (SPE-160)

### Why

The lane-3 trial window 2026-11-11T23:27:03Z to 2026-11-13T00:48:36Z (25.4 h, 142 jobs) asked a flat question: would any third job fit. The
refusals were almost all `build-workspace` (8 GiB, 8 slots): memory over the 89.6 GiB limit by 3.5 to 10.2 GiB, or 12 of 16 cpu slots already
held. A light job holds no memory or slots, and a `build-crate` cut to its class `min_jobs` (2) needs 4 GiB and 2 slots instead of 6 GiB and 4.
The owner asked for that narrower policy to be evaluated on real queued work before anything is enabled.

### Policy under trial (shadow only)

A third lane could admit only a request of class `light`, or of class `build-crate` that has not been raised above its class default, charged
and granted at `min_jobs`. Every other class stays on two lanes. Memory, cpu slots, the byte floor, exclusive keys, the band and the 30% headroom are
checked exactly as before; the policy removes no check, it changes only what the third job is charged. A request whose estimate was raised above
the class default is not cut, because an estimate may be raised and never lowered.

`budget_decision` records `class_aware_eligible`, `class_aware_jobs` and `fits_if_class_aware_3` beside `fits_if_cap_were_3`, and the receipts carry
them. `queue trial-report --policy class-aware` replaces the flat fits criterion with `fits_if_class_aware_3_share`: at least 0.5 of the distinct
verdicts of an eligible request made with exactly two jobs running, at least 10 of them. Only receipts that carry the new field count, so
receipts made before it existed are not reused, and verdicts of other classes are set aside and reported. Every other criterion, threshold and the default policy are unchanged.

### What this does not do

It does not touch `heavy_lane_cap`, `HEAVY_LANES`, `THIRD_LANE_ENABLED`, the memory gate's lane reading, a trial threshold or the headroom.
Enabling is a later, separately reviewed change that must also (a) grant `min_jobs` through `granted_jobs` and charge the reservation at the reduced
estimate, otherwise the next verdict overcharges the lane, and (b) pass `trial-report --policy class-aware` and the gate. #229 and #227 stay open.

### Overlap hours, reconciled

The same window and the same finished jobs give three figures for time with exactly two jobs running:

| Measure | Value |
|---|---|
| Gate: each job ends at its last measurement sample (lower bound) | 28 s (0.008 h; the report rounds it to 0.01) |
| Samples with `concurrent` = 2: 41 samples at the 10 s median gap | 6.8 min (3.4 min counting each moment once) |
| Release time as the end (upper bound; a release is recorded when a queue-aware command next runs) | 9.1 min (0.152 h) |

The 10 to 20 minute estimate sits above even the upper bound. At the upper-bound rate, 5 h of overlap takes about 35 days of the same traffic, and
far longer at the gate's own measure. The criterion is unchanged here; whether to keep it is an owner decision.

### Evidence on the historic window (not counted by the new policy)

Replaying the light and `build-crate` entries of that window at `min_jobs`: five of eight entries fit throughout. `aasm6463-clippy` (q000544) stayed 0.2 to
2.7 GiB over the limit, `aasm6463-push` (q000545) up to 0.6 GiB and `orgF4run` (q000483) up to 1.0 GiB, so memory still refuses a reduced crate when the host is
that full, and the eligible share is not guaranteed to reach 0.5.

### Known limit of `min_free_bytes`

16 of the 60 overlap samples are `reserve` lines of 16 jobs started without a queue entry; the line carries no byte figure, so the margin cannot be
computed and the criterion reads `insufficient`, not FAIL. The 44 evaluable samples have a minimum margin of 177,979,600,896 bytes against 171,798,691,840 needed.

## Revision 6: overlap-time criterion replaced (SPE-160, owner-approved 2026-11-14)

### Why
Revision 3 required at least 5 h during which exactly two jobs ran. Measured on the real queue, exactly-two time accrues at 28 s to 9.1 min over the
observed windows (table above), so 5 h is about 35 days of the same traffic at the upper-bound rate and far longer at the gate's own measure; the fresh
window since 2026-11-14T02:45:00Z reached 8 jobs and no overlap in 7.8 h. The owner approved replacing it (instruction of 2026-11-14).

### Change
`TRIAL_CRITERIA['overlap_hours']` 5.0 becomes 0.25 (at least 15 minutes with exactly two jobs running), and a new criterion `overlap_samples` requires at
least 20 evaluable overlap samples (a sample with `concurrent` of at least 2 whose free bytes and live jobs' reserved bytes are all known). Unchanged and still
required: at least 20 overlapped jobs across at least 2 classes with 5 each (`overlapped_jobs`, `overlapped_classes`), median queue-to-completion at most 0.80 of
solo, worst slowdown at most 1.6, no pressure sample above 1 during an overlap, swap growth at most 2 GiB, `min_free_bytes` of at least floor plus 60 GiB for
free minus reserved over every overlap sample, and the fits share of at least 0.5 over at least 10 counted verdicts. Memory (30% headroom), CPU and disk
admission are untouched. Lane 3 stays off until a trial under these criteria reads PASS and the separately reviewed enabling change (#229) merges.

## Consequences

- Text that says "one heavy lane at a time" as a permanent rule is replaced with "up to two heavy lanes (the second only when the resource
  budget passes; ADR 0017 revision 2)" in this repository. The memory gate's reason now reads
  `heavy lanes full (N of cap)`.
- User-level copies (`~/.claude/CLAUDE.md`, installed skills) still carry the old wording until an owner-run deploy.
- Cap 2 is one constant (`HEAVY_LANES`) behind the enforcing code path of revision 2, with the invariants above unchanged; the flip is
  the last, separately reviewable commit and the rollback is its revert.

## Revision 8: four heavy lanes, code shipped off (SPE-176)

The code for a fourth heavy lane is merged **disabled**: `FOURTH_LANE_ENABLED = False` in `scripts/disk-admission.py`. With it off every
decision is today's three-lane behaviour. There is no runtime flag file, environment switch or kill file (revision 2: a file an agent can
write is a forgeable cap). Enabling is a separate one-line pull request that flips the constant; **rollback is reverting that pull request**.
Nothing running is ever signalled by either change.

What the mode does when it is on (it also needs `THIRD_LANE_ENABLED`, and only the wide tier gains the lane):

- `heavy_lane_cap` adds one wide-tier lane, never above `FOUR_LANE_CEILING` (4). `LANE_CEILING` stays 3 for the three-lane mode.
- Lane 4 needs measured capacity on top of every lane-2+ rule (2 s host sample, band GREEN, memory exit limits, exclusion keys, 100 GiB
  floor): free space minus all reservations minus this request at or above 200 GiB (`FOURTH_LANE_MARGIN`, still the wide tier after four
  reservations), no unmanaged process tree, no holder past its time limit or unresolved. Refusals read `budget: lane 4 needs ...` and name
  each unmet condition. They are evaluated in `reserve` (a same-process refresh is exempt), `advance` before the memory probe, and `claim`.
  The advance and reserve refusals never reach the memory gate, so they cannot arm its latch. The margin applies to lane 4 only.
- Old-caller isolation: `queue enqueue` writes an extra entry field `lane_protocol: 4`. It is not in the grant object (still exactly
  `{at, expires}`), not in the fingerprint, and `RUNNER_PROTOCOL` is unchanged. A missing or malformed value means unstamped and is never
  a schema failure. Lanes 3 and 4 go only to stamped entries; an unstamped head blocks the queue (`budget: lane N needs a stamped runner
  (head qX)`), because first in, first out beats utilisation.
- The shadow budget reports `fits_if_cap_were_4` beside `fits_if_cap_were_3`, which stays a three-lane figure.

Prerequisites before the enabling pull request: every active checkout is at or after this change (the revision 3 prerequisite that no
older runner is in use; the stamp makes a straggler wait rather than overrun), measured headroom for four concurrent jobs (a trial
report at three lanes with free space comfortably above 200 GiB after reservations), and no unmanaged trees in the report window.

## Revision 9: bounded backfill past an exclusion-key-blocked head, code shipped off (SPE-176)

Revision 2's strict first-in-first-out rule is amended for one case. On 2026-11-20 the head (q000830, shared Cargo target) waited behind
q000828 on the same target while free lanes, disk, memory and CPU would have run an unrelated docker job: the head was blocked only by an
exclusion key, which no amount of waiting by later work could change. The code is merged **disabled**: `BACKFILL_ENABLED = False`,
`BACKFILL_MAX = 1` in `scripts/disk-admission.py`, with no flag file or environment switch (revision 8's reasoning). Enabling is a separate
one-line pull request; **rollback is reverting it**. While off, `queue advance` writes rate-limited `backfill-shadow` receipts saying what
it would have granted and grants nothing extra.

Decision (only `_queue_advance` changes; claim (amended by revision 9a), the grant object `{at, expires}`, fingerprints, `RUNNER_PROTOCOL` 2 and `LANE_PROTOCOL`
are unchanged):

- **Pivot.** The oldest waiting entry, in a pass that granted nothing in order. It qualifies only when a lane is free, the floor holds,
  the budget is ok in band GREEN within the cap and its single refusal is the exclusion-key overlap (`budget_decision` now also returns a
  structured `excl_clash`; reason strings unchanged). Every clashing holder must be the live reservation of a CLAIMED queue entry, not
  past its time limit and not unresolved. An orphan, an unclaimed grant or a reservation made outside the queue has no known release
  path and disqualifies (fail closed).
- **Candidate.** The earliest later entry that shares no exclusion key with the pivot or with any entry skipped before it (so same-key
  order is never violated), whose declared waiter is proven alive (waiter-less hand-offs are never backfilled), and that passes every
  existing check: cap, floor, budget (its exclusion keys against all live and granted holders) and the lane-site refusal.
- **Head protection.** From declared reservations only: free minus every current reservation (the blocker included, its release not
  credited early) minus candidate and head at or above 100 GiB; one lane left for the head once the blockers leave; the head's budget,
  with the blockers removed and the candidate charged its full declared size on the same host sample, gives no refusal, band GREEN and
  fits the cap. The blocker's measured memory stays in the sample, so the check errs towards refusing.
- **Bound.** At most `BACKFILL_MAX` GRANTED or CLAIMED entries with a later FIFO position (seq, or a re-queue's inherited `order`, 9a) than the oldest waiting entry, counted from entry
  states under the lock, so concurrent pollers cannot exceed it; the probe pass returns `grant_pending` and the final pass re-derives
  everything after the memory gate. Every pass starts at the oldest entry, so once the blocker releases the head is considered first.
- **Global refusals first.** Tier without lanes, latch, unreadable state, the head's floor and the memory gate refuse before candidate
  mode. A claim still re-checks memory, disk, lanes and the budget at claim time.
- **Evidence.** A backfill writes a `backfill` receipt (blocked id, blocker id and label, exclusion key, reason `head-excl-only`, disk,
  lane, memory and CPU figures, in-flight count and cap) before the unchanged `granted` receipt. Scanned candidates write no
  `shadow-budget` receipt. The stall monitor needs no change: a backfilled grant is an ordinary stamped grant, and one left unclaimed
  falls under the existing failed-continuation timer.

### Revision 9a: hardening before enablement (still OFF)

An independent review of the first cut set preconditions for ever enabling it. All of them are now in the code; `BACKFILL_ENABLED`
stays `False` and the four-lane code is untouched.

- **Exclusion keys are compared by identity.** New `cargo-target:` keys are resolved in cargo's own order (`--target-dir` in the job's
  argv before any `--`, then `CARGO_TARGET_DIR`, then `CARGO_BUILD_TARGET_DIR`, then `build.target-dir` from the nearest
  `.cargo/config` or `.cargo/config.toml` walking up from the working directory, then `$CARGO_HOME`'s, default `~/.cargo`, else
  `./target`). A relative config value resolves against the directory holding that `.cargo`. The result is passed through `realpath`.
  At decision time every key, stored or new, is turned into identity tokens by `excl_identity`. The tokens are:
  - the raw key string;
  - its realpath, NFC-normalised and case-folded on macOS;
  - `(st_dev, st_ino)`, when the directory exists.

  Two keys clash when they share any token. The comparison therefore only adds clashes to plain string equality, never removes one.
  It also stays stable when cargo creates the target directory, or `cargo clean` removes it, between the two stats of one decision:
  the realpath token matches either way. An earlier single-form identity could miss exactly that case (review M1). A folding error
  can only make two keys equal, which is the fail-safe direction. Stored keys
  are never rewritten, the fingerprint never contained them, and claim never compares them, so queued entries keep working and are
  protected by the alias rule too. This applies to every admission, not only backfill, and it changes clashes in both directions.
  The identity comparison only adds clashes: two spellings of one target directory now clash where they did not before. The
  corrected resolution order can remove clashes as well as add them:
  - Removed: a job using `--target-dir`, a repository `.cargo/config.toml`, `CARGO_BUILD_TARGET_DIR` or `CARGO_HOME` used to be
    keyed on the home config's target. It now gets its real, different directory and no longer clashes with jobs that really use
    the home target.
  - Added: a symlinked `~/.cargo/config.toml` is now followed, as cargo follows it; it used to be ignored, so `./target` was used.

  Entries queued before this revision keep their old-rule keys until they drain.
- **Head protection models tier loss and the latch.** The lane check uses the cap of the tier that the free space falls to after every
  reservation and the candidate are counted: `heavy_lane_cap(tier(free - reserved - candidate), next_latch(...))`. That cap is also
  bounded by the current tier's cap with the disk latch. A candidate that would leave the head without a lane is refused.
  No existing helper projects the SPE-117 memory latch (pressure level, swap I/O, compressor) from declared bytes, so no threshold was
  invented. The memory projection is the head's budget with the blockers removed (their load credit included) and the candidate charged
  its full declared memory: it must be band GREEN and stay under the GREEN memory limit. The receipt's `math` carries `tier_after`,
  `lanes_after`, `cap` and `band_after`.
- **Claim re-checks head protection for backfilled grants.** A GRANTED entry is a backfilled grant when an earlier waiting entry is still
  unlapsed. This is the same durable rule as the in-flight count, so a rotated receipt log cannot hide it. Claim then repeats the check
  against the oldest waiting entry. That entry must be admitted outright, or refused only by the exclusion keys of claimed running
  jobs, and `_protects_head` must hold with this grant charged.
  - If the check fails, the grant is withdrawn: the entry becomes `EXPIRED`, its marker is dropped, and a `backfill-revoked` receipt
    records the kind and the blocked id. The claim is refused with `backfill-revoked: ...`, so the owner re-enqueues.
  - Without a host sample nothing can be shown either way. The claim is refused with `backfill-unverifiable: ...` and the grant is
    kept, bounded by its window.
  - Ordinary grants never reach this branch.
- **Shorter window.** A backfilled grant expires after `BACKFILL_GRANT_S` = 600 s, against 1200 s for a hand-off and up to 4 h for a
  grant with a waiter. Only `expires` changes. The grant object stays `{at, expires}` and the runner stamp stays in the receipt. On a
  lapse the existing EXPIRED path applies and the in-flight count frees immediately. Monitor and recovery need no change:
  `grant_window_s` reads the entry's own `at`/`expires`, a backfilled entry always has a waiter, and the recovery notice of 300 s is
  shorter than the window.
- **Smaller fixes.**
  - `backfill` and `backfill-shadow` receipts list every blocker in `blockers`. `blocker_id`, `blocker_label` and `excl_key` keep the
    first blocker for older readers.
  - With `BACKFILL_MAX > 1` in OFF mode, each shadow candidate is judged beside the earlier ones, as the enabled pass would judge it.
  - Waiter `ps` answers are cached for one pass.
  - `admission-monitor.py callers` prints `backfill=absent|off|off-hardened|on|on-hardened` per checkout.
  - Deliberately unchanged: the OFF-mode shadow does not run the SPE-117 memory-admission check, because that check writes the shared
    latch state and a disabled feature must not change live admission. Its receipt records `memory_gate: not-asked`, and the band and
    memory projection above still apply.
- **Known limitations, accepted and not fixed here.**
  - L1, the argv parse. `--target-dir` is read only after the first token named `cargo` and before the first `--`. A cargo alias
    (`[alias]` in a config file) that expands to `--target-dir`, or one that ends in `--`, is not followed. Such a job is keyed by the
    environment or config target instead. Cargo's `--config` and `-C` flags are not modelled either.
  - L3, stats under the lock. `excl_identity` calls `realpath` and `os.stat` on each key path, inside the admission lock and once
    per holder per decision. A hung network mount under a target path would stall a queue pass. Cargo target directories are local
    in this environment, so no per-call timeout was added.

- **Wrappers re-queue a lost backfilled grant at its original position.** Before this, `heavy-run` and `la-cargo` exited 77 when
  their entry turned `EXPIRED`, so a revoked or lapsed backfilled grant cost the owning session both its job and its place.
  - **Trigger.** The wrapper's own entry turns `EXPIRED`. It then calls `queue enqueue --again --requeue-of <id>` with the same
    declaration, job, ticket, worktree, session and `--waiter-pid`, so the fingerprint matches. The wait budget passed is what is left
    of the original deadline.
  - **Decision.** The runner alone decides, under the lock. It accepts only when every one of these holds:
    - the old entry is `EXPIRED`;
    - it has the same fingerprint, session and waiter (pid and start token);
    - it has not already been replaced;
    - the chain is below `BACKFILL_REQUEUE_MAX` = 3;
    - its receipts, the live log and its one rotated backup, show it lost a backfilled grant: a `backfill` receipt followed by
      `backfill-revoked`, or by `expired` with `was: GRANTED`, and never `claimed`.

    Anything else, including an ordinary expiry, missing receipts and a waiter-less hand-off, is refused. The wrapper then prints the
    unchanged `queue entry <id> is EXPIRED; refusing.` and exits 77. An older runner without `--requeue-of` rejects the flag and gives
    the same result: the job loses its position rather than inventing one. A refusal writes nothing (no entry, counter or receipt).
    A repeated request returns only the old entry's own live replacement. Any other live entry of the same job is refused, not
    returned, so a wrapper never adopts an entry another wrapper waits on. The wrappers also accept a reply only when its
    `requeue_of` names the old id.
  - **FIFO invariant.** The replacement gets a fresh id and seq; ids are never reused. It inherits the old entry's position as
    `order`. Every ordering decision uses `(order or seq, seq)`: the queue listing, the advance scan, the in-flight count,
    `_overtaken_head` and the recovery verifier's head. So the replacement waits behind every entry queued before the original and
    ahead of every entry queued after it.
  - **Grants made while the replacement did not exist.** An in-order grant made between the revoke and the re-queue did not overtake
    the replacement. Such a grant is neither counted as in flight nor re-checked as a backfill. Only replacements get this exemption;
    for every other entry an earlier position already means an earlier creation.
  - **Wrapper output and bound.** The wrapper prints `backfill grant revoked; re-queued as qNNNNNN` for a revoke, or `backfill grant
    lapsed unclaimed; re-queued as qNNNNNN` for a lapse. It moves its recovery registration
    and its final cancel to the new id, and keeps waiting. After `REQUEUE_MAX` = 3 re-queues it exits 77 with a message naming the
    limit.
- **Only an entry whose waiter can re-queue is backfilled.** The re-queue logic lives in the wrapper process, which loads it once at
  start. On 2026-11-20, waiters started before it were still queued: q000839, q000840 and q000841, behind a 5 h job. If a backfilled
  grant of such an entry were revoked, its wrapper would exit 77 and the job would lose its place. Asking product sessions to cancel
  and re-enqueue is not acceptable, so the scheduler gates on a declared capability instead.
  - **The declaration.** New `heavy-run` and `la-cargo` pass `queue enqueue --requeue-capable`. The entry stores the additive field
    `requeue_capable: true`. The entry reader accepts only a literal `true`. The field is absent on older entries, is not part of the
    fingerprint, and does not touch the grant object.
  - **The gate.** `_backfill_candidate` evaluates a candidate as before. If the candidate would qualify but lacks the field, it is
    never backfilled, whether backfill is ON or OFF.
    - It is skipped like any refused candidate. Its exclusion keys join the skipped set, so later same-key entries still never
      overtake it.
    - A `backfill-shadow` receipt with `skipped: no-requeue-capability` records the skip. That receipt is written at most once per
      (pivot, candidate) per 10 minutes.
    - In OFF mode the skipped entry is not counted as a shadow grant.
  - **Inheritance.** A replacement made by `--requeue-of` inherits `requeue_capable` from the entry it replaces.
  - **First enqueue only.** A `--requeue-of` call omits the flag, because the replacement inherits the field. A re-queue therefore
    still works if the checkout moved back to an older runner during a long wait.
  - **Which runner gets the flag.** A wrapper passes the flag only when its runner file contains the `'--requeue-capable'` option
    string. The check reads the file as text and never runs it. `heavy-run` uses its own checkout's runner, which always contains it.
    `la-cargo` calls whatever `LA_CARGO_RUNNER` or the main-view checkout provides, so an older runner never receives an unknown flag.
    The job then runs unbackfilled, exactly as before.
  - **Existing waiters.** Live waiters from before this change keep their entries, unchanged and in order. They are simply never
    backfilled.
- **Timing facts the wrappers rely on.**
  - Both wrappers poll every `POLL_S` = 15 s. One iteration is the sleep, plus advance and status (each capped at 120 s), plus at
    most one claim. A refused claim is bounded by the runner's memory gate (120 s) and its two 5 s lock waits. That is about 390 s
    worst case per poll iteration, within the 600 s `BACKFILL_GRANT_S`. A grant that still lapses unclaimed, for example because
    its claims keep being refused, is re-queued at its position anyway.
  - The claim call has no wrapper timeout and cannot have one: a successful claim execs the job itself.
  - A revoke happens only in claim, before `write_reservation` and before the job is exec'd. Advance expires only `GRANTED`, `QUEUED`
    or `ELIGIBLE` entries. A `CLAIMED` backfilled job is therefore never revoked or expired by the short window, so a running job
    cannot be stranded.

Recorded live shadow evidence (read-only, from the owner's `queue/receipts.jsonl`, 2026-11-20): four `backfill-shadow` receipts for
q000836 (`p2556f`, a docker job) at 11:05:56Z, 11:16:03Z, 11:26:08Z and 11:36:11Z.
- The head q000835 was blocked only by q000834 (`p6273r2`) on `cargo-target:/Users/bryant/.cargo/shared-target`, reason
  `head-excl-only`.
- The head's projected `disk_left` was 106.8 to 107.3 GiB (about 115 GB) against the 100 GiB floor (about 107 GB).
- These receipts show the intended decision on the live shape: an unrelated docker job behind a head held only by the shared-target key.
  The disk margin was thin.

Preconditions still open before the enabling pull request:

1. More shadow evidence. The window above is one shape over about 30 minutes. Before the flip, review the live `backfill-shadow`
   receipts again over a representative window that covers more than one queue shape.
   - Filter out every receipt that has `skipped` set. A `skipped: no-requeue-capability` receipt is written in ON and OFF mode
     alike, and records a candidate that was not backfilled.
   - Only receipts without `skipped` show what backfill would have granted.
2. The same revision on every poller copy. `admission-monitor.py callers` must show `backfill=off-hardened` for every checkout
   whose runner polls or claims from the queue before the flip. Each copy reads its own constant, so a stale copy never backfills
   on its own. But a pre-hardening or pre-backfill copy that claims a backfilled grant skips the claim-time re-check. A
   pre-backfill copy (`absent`) still counts a backfilled grant as an occupied lane.
   - This applies to scheduler copies only, meaning every runner that advances or claims: it must be the canonical checkout at this
     revision. A runner without `BACKFILL_REQUEUE_MAX` orders entries by seq. It can then read a replacement that was granted in order
     as a backfilled grant and re-check it at claim.
   - Wrapper processes no longer have to match. The per-entry capability below replaces that requirement.
3. Done in this revision:
   - consumers re-queue on revoke or unclaimed lapse (above);
   - only entries whose waiter declared the capability are backfilled (below).
4. The enabling pull request itself, one line, reviewed on its own. Reverting it is the rollback.

## Revision 10: bounded backfill enabled (SPE-176)

`BACKFILL_ENABLED` is now `True` in `scripts/disk-admission.py`, by the one-line pull request revisions 9 and 9a reserved for it. Bounds are
unchanged: `BACKFILL_MAX = 1`, `BACKFILL_GRANT_S = 600`, `BACKFILL_REQUEUE_MAX = 3`, runner protocol 2. Only entries whose waiter declared
`requeue_capable: true` are backfilled; wrappers enqueued before the capability gate never are. `FOURTH_LANE_ENABLED` stays `False` and
`LANE_CEILING` is unchanged. Rollback is reverting the enabling PR; there is still no flag file or environment switch.

Evidence at enablement (2026-11-21): the first non-skipped capable shadow receipt (00:01:33Z) named candidate q000865 (docker,
requeue-capable) behind head q000863, blocked only on the shared Cargo target held by claimed q000862, with band after GREEN, 118.7 GB free
over a 107.4 GB floor, head projection under its limit and 2 of 2 lanes after; the 22 earlier receipts were all
`skipped=no-requeue-capability`. Shadow receipts are not live backfill evidence. Two live transitions remain to be verified after merge,
separately from the controlled tests: a compatible later job runs while the head waits, and the head starts once eligible.

### Revision 10a: backfill decision log (SPE-176)

While ON, advance wrote no receipt for a candidate it refused, so a head blocked by an exclusion key with a capable job queued behind it
could not be explained from history. A controlled replay on a copy of the live state (2026-11-21 01:16Z) showed the refusal was the head
protection disk check: 180.0 GiB free minus 32 GiB reserved by the running docker job, the 23.3 GiB candidate and the 32 GiB head left
92.7 GiB, under the 100 GiB floor. Every other check passed. That is a correct refusal, only invisible.

One `backfill-decision` receipt now records, per (head, candidate), the outcome (`granted` or `refused`) and one reason from the closed
set `BACKFILL_DECISION_REASONS`, one value per refusal site. It is written only while `BACKFILL_ENABLED`, and again only when the
outcome, reason or blocker set changed or `BACKFILL_SHADOW_WINDOW_S` (10 minutes) passed. It is logging only: no admission decision,
lock or ordering depends on it, and any failure inside the logger is swallowed. A candidate refused for `no-requeue-capability` still gets its `backfill-shadow` receipt as well, and a
grant still gets its `backfill` receipt. `in-flight-cap` names the first entry behind the head, the one backfill would have tried first.

## Revision 11: lane-3 disk margin (SPE-176)

Founder instruction (2026-11-21): allow up to three concurrent heavy workloads when the actual job mix fits, preserving the 100 GiB disk
floor, an explicit disk margin, the CPU and memory limits, the exclusion keys and head-job protection, counting each reservation exactly
once, with lane four off.

Current state: a third lane (the wide tier only, `heavy_lane_cap` unchanged) is admitted only when `free - reserved - request >= HEAVY_FLOOR +
THIRD_LANE_MARGIN`, that is 100 GiB + 60 GiB = 160 GiB left once every reservation and the request are counted. `THIRD_LANE_MARGIN` is the
free-disk margin the revision 3 and 6 trial criteria already require of an overlap (`TRIAL_CRITERIA['free_margin_bytes']`). The rule is one pure
helper, `_third_lane_refusal`, called from `_lane_refusal` (so `reserve`, `queue advance`, `queue claim`, the backfill candidate, pivot
qualification and the claim-time protection re-check all apply it; a same-process refresh of a held lane stays exempt) and from
`_protects_head` for the lane the head takes once its blockers release, so a candidate cannot be judged head-protective and the head then be
refused at lane 3. A margin-only head refusal is logged in the revision 10a decision log as `head-unprotected-lane3-margin` (decisions unchanged). The refusal text is `budget: lane 3 needs N GiB free after all reservations and this request, 160 GiB required`. Lanes 1 and
2, the CPU and memory budget, band gates, exclusion keys, `BACKFILL_MAX`, `THIRD_LANE_ENABLED`, `FOURTH_LANE_ENABLED = False` and `LANE_CEILING` are
unchanged.

Effect: this tightens the wide-tier pilot of revision 7, which until now needed only the floor. Below 200 GiB free (the stable tier, 100 to under 200 GiB; the
recent measured 160 to 184 GiB is an observation within it) there is no third lane before or after. A third lane needs a wide-tier host (200 GiB or more free) with room for the whole job mix, at least about 260 GiB
free for a 40 + 35 + 25 GiB mix (100 GiB reserved plus the 160 GiB left; the 200 GiB tier threshold also applies), or isolated Cargo targets that shrink the reservations. 60 GiB is a proposed value the founder can change.

Reservation accounting, verified by reading: `queue advance` counts live, granted and orphaned reservations once each; `queue claim` counts live and
orphans and excludes every other unclaimed grant (the claimant's own grant is not double counted; other grants were counted when they were
granted, so the claim-time margin is the more lenient view); the protection re-check adds the other grants and excludes the claimant, which
`_protects_head` then charges once as the candidate. No double count was found. Lane 4 has the same head-protection gap and is left unchanged
while it is off; it needs the same hook before it is ever enabled.

Rollback is reverting the pull request. `scripts/admission-monitor.py` reads `HEAVY_LANES` by regular expression and does not know the margin.

## Revision 12: third lane in the stable tier (SPE-176)

Decision (founder, 2026-11-21): allow up to three concurrent heavy workloads when the actual job mix fits, keeping the 100 GiB disk floor,
an explicit disk margin, the CPU and memory limits, exclusion keys and head-job protection; lane four stays OFF and four lanes remain the
original goal.

Change: `THIRD_LANE_TIERS = ('stable', 'wide')` and `heavy_lane_cap` adds the third lane in each of those tiers while `THIRD_LANE_ENABLED`;
the fourth lane is still wide-only and still needs `FOURTH_LANE_ENABLED` (False). `HEAVY_LANES` is untouched, so `THIRD_LANE_ENABLED`
remains the one-line kill switch: `False` restores two lanes in every tier. `LANE_CEILING` (3), `FOUR_LANE_CEILING`, `BACKFILL_MAX`, the CPU, memory
and band gates, exclusion keys and `THIRD_LANE_MARGIN` (revision 11) are unchanged. `scripts/admission-monitor.py` `callers` now reports the
effective stable cap instead of the table value.

Effect, stated plainly: there is no extra concurrency at today's measured 160 to 184 GiB free and queue shape. The stable tier is below
200 GiB free, and lane 3 still needs `free - reserved - request >= 160 GiB`, so it opens there only while every reservation plus the request
totals at most `free - 160 GiB`: 30 GiB at 190 GiB free, and just under 40 GiB only at the very top of the tier (199.99 GiB free). For example
three jobs of about 5 to 10 GiB each (30 GiB in total) at 190 GiB free. With 32 to 55 GiB held and 25 to 40 GiB requested the
margin leaves at most 127 GiB and refuses. More free space (wide tier) or smaller reservations (isolated Cargo targets, smaller declared sizes) is what
opens a third lane; the cap alone never does.

Reservation accounting and head protection, verified by reading: the stable-tier cap of 3 changes the `heavy_lane_cap(tier(free - reserved -
candidate), latch)` projection in `_protects_head` so a wide-to-stable tier drop no longer removes the head's lane; what protects the head
there is its own lane-3 margin (`_third_lane_refusal` for lane `in_use + 2 - blockers`, charging every current reservation, the candidate and
the head once), and the lane number at the pivot, the backfill candidate (`_lane_refusal`, `in_use + 1`), `_excl_only_blockers` and the claim-time
re-check are the same expressions at three lanes. No off-by-one, head starvation or double count was found. The two existing backfill tests
whose tier drop relied on a two-lane stable tier keep their shape under `THIRD_LANE_TIERS = ('wide',)`, and a stable-tier twin pins the margin
as the protection. `scripts/memory-admission.py` takes the maximum over tiers (3 before and after) and needs no change.

Lane 4: still OFF. Its head-protection gap noted in revision 11 is unchanged; a follow-up must add the lane-4 hook to `_protects_head` before
`FOURTH_LANE_ENABLED` is ever flipped. A stable-tier fourth lane is unreachable by construction (the tier rule is wide-only; the ceiling and
`lane-cap` refuse it).

Rollback: set `THIRD_LANE_ENABLED = False` (or revert the pull request); no runtime switch exists, deliberately.

## Revision 13: backfill grant hysteresis (SPE-176)

Evidence (live, 2026-11-21): the first live backfill grant (q000879, behind head q000875 blocked on the shared cargo-target key held by
q000873) was granted at 02:37:10Z with head-protection headroom `disk_left` 107,526,347,776 B against the 107,374,182,400 B floor, a margin of
about 152 MB (free 191,886,086,144 B). The claim-time recheck revoked it 15 s later (`backfill-revoked kind=head-unprotected`, then
`claim-refused`) because free space had drifted down by a few hundred MB. The protection logic was correct and stays conservative (the
blocker's reservation is not credited, since its artifacts persist); only the grant-time margin had no hysteresis. A grant on a sliver of margin
is wasted: the waiter must re-queue (`BACKFILL_REQUEUE_MAX` = 3), the receipts fill with noise, and the same jitter flips the logged reason
between `head-unprotected-disk` and `head-unprotected-budget`.

Change: `BACKFILL_HYSTERESIS = 4 GiB`. `_protects_head` takes a `hysteresis` argument (default 0). `_backfill_candidate`, the only grant-time
caller, passes `BACKFILL_HYSTERESIS`, so a new backfill grant needs `disk_left >= HEAVY_FLOOR + BACKFILL_HYSTERESIS`. `_backfill_protection_lost` (the
claim-time recheck) keeps the default 0, the plain floor, so ordinary jitter between grant and claim cannot revoke a grant that was made with
the margin, while a drift larger than the margin still revokes it (protection is not weakened). One function serves both paths; the flag is the
only difference, so there is no duplicated logic.

Value: the observed jitter is a few hundred MB within seconds. 4 GiB is roughly ten times that, and small against the 25 to 40 GiB declared
jobs. A margin that is a multiple of the jitter makes the grant/revoke flip unlikely; it was chosen by that reasoning, not fitted to one sample.

Decision log: a grant-time refusal caused only by the margin (every other part of `_protects_head` passes) is logged `head-unprotected-hysteresis`,
a new value of the closed `BACKFILL_DECISION_REASONS`. `_head_unprotected_part` reports it after the disk, lane, lane-3 and budget causes, so it
never masks a different refusal. The `math` in receipts gains `hysteresis` and `hysteresis_refused`.

Only tightens: no grant is made that revision 12 refused, no check is loosened, the lane-3 margin (`_third_lane_refusal`) is as merged, and
non-backfill admissions never pass through this path.

Effect, stated plainly: backfill still needs about three jobs' worth of headroom beyond the floor (blocker, head and candidate declared
reservations plus the floor), so it will not fire more often at today's roughly 180 to 192 GiB free; it fires slightly less often. The lever
for more concurrency is more free disk or smaller declared reservations, not this constant.

Debug aid: `ADMISSION_DEBUG` (merged #295) only reports, once per exception type, a swallowed failure of the decision-log write. The new reason goes
through the same `_log_backfill_decision`; no admission decision reads it, and nothing about it changes with the variable set or unset.

Rollback: set `BACKFILL_HYSTERESIS = 0` (or revert the pull request).

## Revision 16: adaptive heavy-work memory admission, shadow first (SPE-177 follow-up)

Status: **proposed; owner approval required (thresholds); shipped in shadow, `ADMISSION_ENFORCE = "old"`, so no admission decision changes.**

### Context

The memory gate's constants were calibrated on a 128 GiB workstation. On the 16 GiB, 12-core laptop, idle shows pressure 1-2, swap I/O 57-223 MiB/s and
load/core 0.2-0.35, so 82% of 587 recorded heavy checks refused, 479 at pressure 1. Controlled runs (docs/RESOURCE-ADMISSION.md, "Adaptive heavy-work admission") showed
timeouts only at the default worker count (load 135 on 12 cores, sustained L4), not at 1, 2 or 4 workers; swap I/O and swap used were high in good and bad runs alike.

### Decision

1. Add four modes (normal, constrained, high-pressure, critical) computed from pressure (level 4 only when sustained: >= 3 consecutive samples or >= 15 s), load per core
   (guard: > 3x cores while pressure >= 2), compressor ratio, and swap I/O as an informational mode input. Swap I/O alone never refuses; smoothed swap-used growth is reported only.
2. Constrained and high-pressure admit one heavy task at a time (high-pressure only a declared-critical one) and emit a `concurrency_hint`. Modes exit one at a time after
   3 good checks at least 30 s apart.
3. Invariants unchanged and outside every mode: 100 GiB free-disk floor, swap-cannot-grow refusal, unreadable input fails closed, `HEAVY_LANES`/`LANE_CEILING`, the disk gate,
   one-hour task limit, repeated-failure limits, no signalling or killing.
4. Shadow first: the adaptive verdict is computed and logged on every heavy check beside the old one; the old rules decide. Enforcement is an owner act (constant, or the owner's own
   `CAE_MEMORY_ADMISSION_ENFORCE=adaptive`), after about a week of shadow data.

### Consequences and rollback

- Until enforced: an additional state sidecar and a log file only; a failed log write never changes a verdict.
- When enforced: ambient swap I/O stops refusing; high load or sustained pressure still does. Rollback is unsetting the variable or reverting the commit that flips the constant;
  the layer itself reverts cleanly because the old path is untouched.
- Open: peak RSS of child processes, Playwright chromium, vitest at 6/8 workers and build + vitest combined were not measured; "no concurrent playwright + build" is a rule, not a measurement.
  Revision numbering assumes 16 is next; renumber on merge if another revision lands first.

## Revision 17: allowlisted `maintenance` workload class (SPE-217)

Status: **founder-approved design (HORO-2679); shipped enabled for exactly one allowlist entry that expires 2026-12-12.**

### Context

Free disk was 109 GiB. A `build-crate` entry needs the 100 GiB floor plus its 10 GiB, so every queued build was about 1 GiB short and, because the queue is
strict FIFO, the whole queue was frozen. The founder-approved one-shot reclaim of `~/.cargo/shared-target/debug/incremental` (87 GiB) must run while no job can use
that target, but as an ordinary entry it would sit at the queue tail behind the floor-blocked builds it exists to unblock.

### Decision

A new class `maintenance` (declares `--bytes 1`, so every `bytes > 0` check and older checkouts reading the entry stay valid) is granted ahead of the floor, with these limits:

- **Only frees space.** It is usable only for an entry of `MAINTENANCE_ALLOWLIST`: the exact argv (`/usr/bin/python3 -I <script in this checkout's scripts/maintenance/>`),
  the script's pinned sha256, a `not_after` deadline and `max_ttl_s` (1 h). Argv, hash and deadline are checked at enqueue, at the claim before the memory gate and again
  under the lock after it. The exclusion key is fixed by the entry (`cargo-target:` plus the realpath of the account home's `.cargo/shared-target`), never derived from the
  working directory, the environment or Cargo configuration.
- **No lane, no floor.** It takes no heavy lane (so it is not counted against the tier cap) and is exempt from the 100 GiB byte floor, the lane refusal and head
  protection. It still needs the disk latch clear (the light tier rules), a passing memory gate, the owner uid, and the label and fingerprint checks. Its 512 MiB estimate and
  one byte are still charged to the budget and the reserved bytes of every other decision.
- **Granted only when nothing can use the key.** The oldest waiting maintenance entry is granted when no live reservation, GRANTED entry or CLAIMED entry (orphans included)
  shares its key, a reservation or entry with no declared class counts as a clash (its use of the target is unknown), and no other maintenance entry is GRANTED or CLAIMED.
  The claim repeats the check and refuses `maintenance-busy`; an ordinary claim on the same key is refused `maintenance-hold` while a maintenance entry is GRANTED or CLAIMED.
- **Bounded drain exception to FIFO.** While a maintenance entry waits (its wait is capped at 2 h, `MAINTENANCE_WAIT_S`) or runs, ordinary entries that share its key are held
  back with reason `maintenance-drain`: each is skipped (never a pivot) and no later entry on that key overtakes it, while entries on other keys keep being granted in
  strict FIFO order, a free lane permitting. The floor, lane caps, `BACKFILL_MAX`, the grant
  hysteresis and loss cap, the memory gate and the step classifier are unchanged; `classify-step` can never yield the class, and a direct `run` or `reserve` refuses it.
- **Governance.** Each new allowlist entry is a separate reviewed pull request with owner authorization. Rollback is reverting the pull request; the entry also lapses by itself at `not_after`.

### Residual risks

- A Cargo process started outside the queue (a direct `cargo` in a terminal) is invisible to the scheduler. The reclaim script therefore refuses when any open path exists under
  the incremental cache's real consumers (lsof): any open path under `debug/incremental` (the deletion target), any `.cargo-lock` under the target (a build is running) and any
  open path under `debug/.fingerprint` or `debug/build` (a build in progress); it also refuses a symlink, a foreign owner, any path that is not exactly the real directory and any
  failure of the lsof check. Other open paths, such as the proc-macro dylibs a language server maps from `debug/deps`, do not read the incremental directory and are unaffected
  by deleting it, so they do not block; the script also holds an exclusive non-blocking flock on `debug/.cargo-lock` (opened without creating it) from before the lsof check until the evidence is written, which closes the window in which a build could start between the check and the deletion; the evidence JSON summarizes them as counts per two-level subdirectory plus process names (never paths or command lines).
  The first two live attempts (2026-12-08) were refused because the guard counted every open path under the whole target, 214 of them mmapped dylibs in `debug/deps`.
- The same user can edit their own checkout. The hash pin makes a changed script fail closed in this runner; it does not defend against a user who also edits the runner.
- The drain holds same-key builds for up to 2 h if the maintenance entry waits behind a long-running holder.

### Addendum (2026-12-10): second one-shot entry, `reclaim-shared-deps` (SPE-217, HORO-2679 comment 32228)

The founder approved ("Option A") one bounded reclaim of dependency artifacts in `~/.cargo/shared-target/debug/deps` through this same class. It is **a one-shot, not a recurring
deletion policy**: the entry expires 2026-12-12T00:00:00Z, and a further reclaim needs its own reviewed entry and authorization. Limits, all hard-coded in
`scripts/maintenance/reclaim-shared-deps.py` (the allowlisted argv carries no arguments): at most 60 GiB in total; only rlib/rmeta/o/rcgu.o files of groups whose own `.d`
was read in full and records no source root (`cargo-deps-reclaim.py classify --verdict no-recorded-root`; a missing or unreadable `.d` keeps the group); never executables,
shared libraries, `.d` files or release artifacts; only files unmodified for 72 h; never a target whose path names `private-target-H-bdcca94a7`; the 100 GiB floor is unchanged.
The allowlist pins this script only, so the script embeds the sha256 of the `cargo-deps-reclaim.py` it loads (hashed once, and those same bytes are executed). Unlike the
incremental script, a missing `debug/.cargo-lock` refuses (the deletion step requires a lock to prove no build runs), and any open path under `debug/deps` refuses except a proc-macro `.dylib`/`.so` or a `.d` file (never deleted by this job; the first live dry run, 2026-12-10, was refused over 106 of them mapped by `rust-analyzer-proc-macro-srv`, so the first version of the guard was over-broad). Open `.rlib`, `.rmeta`, `.o`, any unknown kind, an executable, `.cargo-lock`, `debug/.fingerprint`, `debug/build` and `debug/incremental` still refuse. The check
runs before classification and again before the deletion. The 60 GiB is one cumulative authorization, still a bounded one-shot total and not a recurring policy or an additional 60 GiB. The first run (consumed by a private O_EXCL marker, which stays in place and honored, never edited) used it up to a conservative 36.6 GiB (estimate 34.125 GiB, measured free-space move 33.9 GiB); the founder corrected the one-shot rule to remaining-budget accounting (23.4 GiB left, not 25.9). A durable ledger `deps-budget-horo2679-32228-option-a.json` (total 60 GiB, append-only charges) is created on first use from that marker, which must exist and be readable or the run refuses. Under an flock, an execute run records a `reserved` charge of min(plan, remaining) before the first unlink (atomic rename, fsync of file and directory), caps the deletion to it, and afterwards finalizes it to max(estimate, measured free-space delta), never below the bytes removed. A charge left `reserved` by a crash, timeout or SIGKILL counts in full, so no interruption resets or exceeds the authorization. Losing the ledger fails closed: it is reseeded from the marker only when the lock file is empty and no other `deps-evidence-*.json` shows a real run that may have deleted (DONE, INTERRUPTED, or FAILED after the deletion step began; a dry run or an early refusal does not count) and every evidence file is readable; otherwise the run refuses and an owner must reconstruct the ledger. The recorded spend may legitimately exceed 60 GiB slightly when the free-space measurement is inflated (an overcharge fails closed; the deletion itself is capped by the estimate). A run refuses when under 1 GiB remains; a plan under 1 GiB refuses before anything is reserved (the evidence records the plan size). A library artifact (`libfoo-H.rlib`/`.rmeta`) is paired with rustc's lib-stripped dep-info `foo-H.d`; a missing or unreadable `.d` keeps the file. Every run writes
`deps-evidence-*.json`.

## Revision 18: `python-gate` workload class and pytest/mypy classification (SPE-216)

Status: **shipped in shadow-validation: the class takes effect for whole-suite pytest now, with a falsifiable review after five exclusive runs.**

### Context

`classify-step.py` sent every pytest and mypy, including a one-file run and a pinned `uvx` run, to `build-crate` (6 GiB memory, 4 CPU, 10 GiB disk, Cargo-target key).
The Engineering Supervisor (ES) measured what these steps use and the local-CI recorder (`owner-merge-local-ci.py record` with the ES trust file) was classless, so it
was charged the whole host budget: its checks are `/usr/bin/python3 -c` wrappers, which the classifier cannot read.

### Evidence (ES measurement, n = 1 run per row, host load average 14 to 26, one M3 Max; not repeated)

| Step | Wall | Peak memory | Peak CPU | Tmp |
|---|---|---|---|---|
| full suite, 9429 tests | 681 s | 473 MB RSS (7 processes) | 1.09 cores (0.44 average) | 1.0 GB |
| focused pytest (cards) | 20 s | 113 MB | | |
| mypy | 2.7 s | 228 MB | | |
| telegram/native batch | | 136 MB | | |

n is one per row and the host was loaded, so the figures are neither a distribution nor a worst case. They are used only with a wide margin and are re-checked (below).

### Decision

1. New class `python-gate`: memory 1 GiB + 0.5 GiB x 2 jobs = 2 GiB (2147 MB / 473 MB = 4.5x the peak RSS), jobs 2 (min 1; 1.8x the 1.09-core peak, 4.5x the average), default disk 4 GiB (4295 MB / 1.0 GB = 4.3x the tmp), exclusion key none. It is a normal heavy class: it takes a lane, the 100 GiB floor plus its 4 GiB, and the resource budget. The existing `light` mechanism (no lane at all) was rejected for a full suite because 681 s and 9429 tests are not "short" and the evidence is a single loaded run; light is reserved for the focused and type-check shapes whose measured cost is 20 s or less. It is not in `THIRD_LANE_CLASSES` (a third lane keeps admitting only `light` and `build-crate`, so this class adds no lane-3 or lane-4 concurrency) and not in `GRANT_ENV` (nothing to cap).
2. `classify-step.py` (argv shape only, exact allow-lists, no shell parsing): whole-suite pytest (no positional or a directory) is `python-gate`; pytest whose positionals are all explicit `.py` files or node ids, and mypy on plain paths, are light; every other flag or word keeps the previous `build-crate`, including `-p` plugins, `--`, `-c`, `-o`, `--rootdir`, `--pyargs`, `-n`, `--cov`, `..` paths and `uv run`. An env assignment before pytest or mypy also keeps `build-crate` (it can set `PYTEST_ADDOPTS`). Chains inside `bash -c` still take the heaviest segment.
3. Recorder: a trust-file check may carry `"class"` (`python-gate`, `build-crate`, `build-workspace`, `container-suite`). `classify-step.py` raises, never lowers, a check's own classification to it, and uses it for a check it cannot read; an invalid value refuses the step. `load_local_first` validates the field, stores it beside the checks, and keeps it out of `local_first_recipe_sha256`, so the evidence and every integrity check are unchanged.

### Validation plan and rollback

After at least five exclusive `python-gate` runs, `disk-admission.py measurements` and the SPE-216 `footprint` lines must show, per host, peak memory below 2 GiB, born bytes below 4 GiB and at most 2 cores; anything else is a defect to fix by raising the class, not by tuning a caller. Rollback is reverting the PR: pytest and mypy then return to `build-crate`, and a trust-file `class` entry stops being read (a gate that no longer knows the field refuses the file, so the owner removes the field first).

### Addendum (2026-12-10): standing disk-lifecycle policy for the incremental class (SPE-217, founder-approved)

The `reclaim-shared-incremental` entry is converted from a one-shot to a **standing entry for exactly one class**: `~/.cargo/shared-target/debug/incremental`, a regenerable
build cache. Its bounded re-review date is `not_after` 2027-03-10T00:00:00Z (90 days); it lapses then unless a reviewed PR renews it. `scripts/disk-lifecycle.py tick` (a launchd agent every 15 min, installed by the
owner) reads free space with one `df -k` (no tree walk) and, below the maintenance threshold, submits that one allowlisted job through `heavy-run --class maintenance` under
cooldowns. The inactivity check is the reclaim script's own refusal (open build lock or consumer), so the tick never kills or interrupts anything. Thresholds and cooldowns are in
`docs/RESOURCE-ADMISSION.md` ("Disk lifecycle policy"); the 100 GiB admission floor is unchanged. Nothing else is inherited from this entry: `debug/deps` stays the separately
bounded cumulative-ledger authorization (60 GiB, not recurring), and per-ticket targets, worktrees, `/private/var/folders`, other caches and Time Machine snapshots stay report-only and need their own explicit authorization. Rollback: unload the launchd agent and remove the allowlist entry.

### What this does not change

No `build-crate`, `build-workspace`, `build-cold-isolated` or `container-suite` value; the 100 GiB heavy floor, the lane caps and ceilings, the margins, backfill, the exclusion-key logic and the hysteresis; the owner-merge evidence format and hash. A pinned `uvx` run carrying any `--with` stays `build-crate` (never light, never `python-gate`): an extra package without a host wheel builds from source, possibly Rust, and light skips admission entirely; only `uvx --from pytest==X pytest <files>` with no `--with` is light. Residual risk, accepted for the lane-taking `python-gate` step only: argv cannot show a pytest suite or `conftest.py` that runs cargo, so such a repo must declare its own class; the trust file is read by `classify-step.py` without the gate's ownership checks, as before.

## Revision 19: backfill grant memory margin (HORO-2959)

Evidence (live, 2026-12-12 09:00 to 09:19Z, receipts of `~/.cache/coding-agent-environment/admission/queue`): eight entries (q001902 to q001909) were
backfilled behind head q001899 with its exclusion-key blocker q001898 still running. Each `backfill` receipt shows the head's projected memory
at 96,181-96,208 MB against a limit of 96,207,267,430 B: 5 to 100 MB of margin, band GREEN. Each grant was revoked 13 to 25 s later at claim time
(`backfill-revoked kind=head-unprotected`, then `claim-refused`) when the host memory sample moved by a few MB. The wrapper re-queued, was granted
again within a minute and revoked again; q001909 reached `BACKFILL_REQUEUE_MAX` (3) and its waiter exited 77, which is the Circinus exit 77
recorded under HORO-2959. Across the 44 backfill grants on record, 7 of 9 with under 1 GiB of memory margin were revoked, against 5 of 35 with 1 GiB
or more (those five were revoked for other causes).

Cause: revision 13 gave the grant a disk margin (`BACKFILL_HYSTERESIS`) but the memory half of head protection (`budget_decision` on the head with
the candidate granted) had none, so a grant could pass on a margin smaller than the sampling noise between grant and claim.

Change: `BACKFILL_MEM_HYSTERESIS = 1 GiB`. `_protects_head` takes `mem_hysteresis` (default 0); `_backfill_candidate`, the only grant-time caller,
passes it, so a new backfill grant needs the head's projected bytes at least 1 GiB under its limit. A refusal caused only by that margin goes
through the existing `hysteresis_refused` flag and is logged `head-unprotected-hysteresis` (no new reason). `math` in receipts gains `mem_hysteresis`
and `mem_margin`. `_backfill_protection_lost` (claim time) keeps the default 0, the plain limit.

Value: 1 GiB is about 1.1% of the 89.6 GiB limit and separates the observed populations (revoked at 5 to 100 MB; claimed at 0.78 GiB and up except one
0.016 GiB claim that held by luck). It was read from the receipts, not fitted past them.

Only tightens: no grant is made that revision 18 refused, no threshold, floor, lane cap, strict FIFO or head-protection test is loosened, and
non-backfill admissions never pass this path. Effect, stated plainly: a candidate that would leave the head within 1 GiB of its memory limit now
waits in order behind the head instead of being granted and revoked, so it stops burning requeues and the head is not delayed by churn.

Rollback: set `BACKFILL_MEM_HYSTERESIS = 0` (or revert the pull request).

## Revision 20: workload-specific disk floors on a reviewed host profile (SPE-109, founder Decision N)

Context. Every heavy lane needs the single universal 100 GiB floor, whatever it writes. The CIB-30 isolated Chrome touch A/B holds one Chrome profile
(under 1 GiB) and was refused for more than 21 h at about 89 GiB free on the Intel development host (MacBookPro15,1, 16 GiB, x86_64, IOPlatformUUID
`ECD84ABF-45B6-54BE-8248-3232D49343CB`): `check --weight heavy` answers `heavy refused in tier low`, `HEAVY_LANES['low']` is 0 and every reserve, advance and
claim compares `free - reserved - requested` with `HEAVY_FLOOR`. The founder approved class-specific floors, subject to evidence, with an unknown heavy workload
still at 100 GiB.

Decision. A host may carry a reviewed floor profile (`FLOOR_PROFILES` in `scripts/disk-admission.py`, a source table changed only by reviewed PR), keyed by
the host's verified `(IOPlatformUUID from /usr/sbin/ioreg, platform machine)`. A reduced floor applies to ONE job only when all of these hold:

1. the live host identity equals a profile key exactly, and the profile validates (every floor an integer GiB with `20 <= floor < 100` and
   `floor >= 20 + 1 + class default disk GiB`; an unknown or `maintenance` class, a bool or float, or a malformed table voids the whole profile);
2. the job declared a class the profile lists and its argv PROVED that class (`floor_proof`): `python-gate` only when `classify-step.py` independently names the
   command `python-gate`; `chrome-bench-isolated` only for `node|python3 /abs/launcher ...` whose script sha256 is pinned in the profile's `launchers`. The proof is
   computed at `run`/`queue enqueue`/`queue claim`/`check` from argv, recorded on the entry and reservation as `floor_proof`, and re-computed at claim (a different
   proof refuses the claim and keeps the grant). `reserve` carries no job argv, so it never proves anything. A caller cannot assert a lighter class: a
   `chrome-bench-isolated` declaration whose argv does not prove it is refused (`invalid-request`); a `python-gate` declaration that does not prove it is charged 100 GiB;
3. the effective floor of a candidate is the largest floor among itself and every live, granted or claimed holder (orphans included), so a reduced job never eats the
   margin a full-floor lane was admitted on, and `free - reserved - requested >= effective floor` is the unchanged inequality at reserve, advance and claim;
4. the emergency tier (below 20 GiB), the latch (set below 20 GiB, released only at 50 GiB, a missing state file below 50 GiB counts as latched) and the lane
   ceilings are judged first and untouched. A reduced job in the low tier gets exactly one lane (`LOW_TIER_LANES = 1`); a second lane there is not offered because the
   resource budget's caps and floor stay at the universal figures. Backfill candidates, the lane-3 and lane-4 margins and the budget's disk reason keep 100 GiB.

Any other host (the M3 Max, an unknown host, the same UUID on another architecture, an unreadable `ioreg`) gets `None` from the profile lookup and behaves as before:
no new JSON key, the same refusal text (`floor 100 GiB`), and no `ioreg` call unless the declared class is one a profile lists. The profile is in the repository, not
an opt-in file, so a session cannot write a lower floor for itself.

Memory and swap stay as they were. `check` in `memory-admission.py` forwards `--class NAME -- COMMAND` to the disk gate and decides nothing else differently: pressure,
swap I/O, compressor, load, the heavy-process lane count and `swap_cannot_grow` (swap at least 90 % used, under 4 GiB free, and free disk under `SWAP_GROWTH_DISK_FLOOR`) are
unchanged, and `SWAP_GROWTH_DISK_FLOOR` stays 100 GiB. Reason: swap grows into the same volume whatever the job writes, the Intel host's swap cap is 7 GiB, and the
refusal fires only with swap nearly full; keeping it is the stricter reading of "must still hold unless the class floor is satisfied and swap evidence is safe", and
a class floor never relaxes it. The adaptive shadow still reports the 100 GiB figure (shadow only; `decides: old`).

Table (Intel profile; every other class, listed or not, stays 100 GiB):

| Class | Floor | Default disk (bytes request must be at least this) | Evidence | State |
|---|---|---|---|---|
| `chrome-bench-isolated` (new) | 40 GiB | 2 GiB | fresh headless profile 2.8 MiB, free-space delta in the noise (this host, 2026-12-20, n = 1); an extension-loaded profile is under 1 GiB (founder); 2 GiB is 2x that | live, needs a pinned launcher |
| `python-gate` | 25 GiB | 4 GiB | measured 1.0 GB, class 4 GiB since revision 18 (SPE-216) | live |
| documentation, link and read-only analysis | 15 GiB target | none | already `light`, never queued, admitted in the low tier; a floor under 20 GiB is below the emergency tier and is impossible | NOT a class: stays `light` (DEFERRED) |
| ordinary Node unit tests (25 GiB target) | none | none | `classify-step` names `npm|pnpm test` `build-crate` (it may be a Rust build); no measured Node peak | DEFERRED: unreachable, needs a Node shape and a measurement |
| ordinary frontend builds (50 GiB target) | none | none | no measured peak, no argv shape that separates a frontend build from a native build | DEFERRED |
| large Docker/Lima workloads (80 to 100 GiB target) | 100 GiB | 20 GiB | `container-suite` has no measured peak in `measurements` | DEFERRED, stays 100 |
| unknown or unproven heavy work | 100 GiB | as declared | fail safe | live |

Evidence limits, stated plainly. `disk-admission.py measurements` records resident memory, not disk: the only disk figures on this host are the `build-crate` end-line free
space deltas and the SPE-216 born-bytes footprint. 25 and 40 GiB are therefore judgments, bounded below by the 20 GiB emergency tier plus the class bytes plus 1 GiB (the
profile validator enforces that) and above by the 100 GiB universal floor; they are not fitted to a series of measured runs. The first reviewed re-measurement should
be five solo runs of each class with `end` lines, after which a floor is raised or lowered by a reviewed edit of the table.

Recovery and hysteresis. After any latch event (free below 20 GiB) admission resumes only at 50 GiB, so a 25 or 40 GiB floor matters only on an uninterrupted descent
or after the latch has released. Below the floor the refusal is `heavy refused in tier low` (no latch) or the latch text; at the floor `heavy admitted in tier low under its N GiB class floor`.

Effect, same inputs as the refused decision. At 89 GiB free, no state of its own: `chrome-bench-isolated` with a pinned launcher is admitted (lane 1 of 1); `cargo`, `build-crate`,
`build-workspace`, `container-suite`, an unpinned launcher, an unproven `python-gate` and every classless job are refused exactly as before.

Residual risks. (1) A launcher is trusted by pinned hash, not by behaviour: a reviewed launcher that grows its own writes breaks the evidence; `disk-lifecycle` and the
`end`-line deltas are the detector. (2) Strict FIFO is unchanged: a 100 GiB-class head blocks a reduced entry behind it in the low tier; bounded backfill does not help
because candidates keep the universal floor (deliberately conservative). (3) A stale checkout that has not received this revision charges every record 100 GiB and
ignores `floor_proof`; it is safe but refuses what the new one admits, and a mixed fleet can disagree about one entry. (4) The memory gate's shadow adaptive rules still
cite 100 GiB; enforcing them (`policy adaptive`) would refuse a reduced job until that figure is made class-aware.

(5) `python-gate` proof is argv-shape only: a pytest whose tests invoke cargo, or write more than the 4 GiB class default, can exceed the class and the 25 GiB floor does not see it; a repo whose tests build Rust must declare `build-crate`. (6) A refresh of a reduced reservation without a declaration keeps its floor proof only when the reservation file carries this process's own pid and start token; a leftover file of an exited holder never lends its floor to a classless reuse of the label.

Rollback: set `FLOOR_PROFILES = {}` (every host returns to 100 GiB) or revert the pull request. Nothing else reads the new field; a reader that does not know `floor_proof`
ignores it and charges 100 GiB.

## Version history

| Rev | Change |
|---|---|
| 1 | Initial decision (SPE-150 PR7) |
| 2 | Two heavy lanes behind the budget, `heavy_lane_cap()`, `LANE_CEILING` 3 with `THIRD_LANE_ENABLED` off, `granted_jobs`, `queue trial-report`, rollback procedure (SPE-160) |
| 3 | Draft (SPE-172): trial evidence 2026-11-11, revised stage-3 criteria (exact-N stage gates, overlap-window disk margin, running-only deduplicated `fits_if_cap_were_3`), prerequisites, sign-off statement |
| 4 | Class memory estimates recalibrated against measured solo peaks: `build-workspace` 16 to 8 GiB, `container-suite` 12 to 4 GiB; `build-crate` and `build-cold-isolated` unchanged; 30% headroom kept (SPE-160) |
| 4a | Trial report: a job overlaps only when at least half its life did; slowdown, queue-to-completion and the fits share need minimum samples before they can FAIL (SPE-172) |
| 5 | Class-aware third lane trialled in shadow: `fits_if_class_aware_3`, `trial-report --policy class-aware`; overlap-hours reconciliation; no lane, threshold or headroom change (SPE-160) |
| 6 | Overlap-time criterion 5 h replaced by 15 min plus 20 evaluable overlap samples; all other trial criteria and admission safeguards unchanged (SPE-160, owner-approved 2026-11-14) |
| 7 | Third lane enabled as a monitored, reversible pilot on the owner's instruction (2026-11-16): `THIRD_LANE_ENABLED = True`. Disk, memory-pressure, CPU, headroom and class limits unchanged, so a third job still needs the budget to pass (a `light` or class-eligible `build-crate` request). If the pilot hits a limit, new third-lane admission stops by revert; trial evidence under the revision 6 criteria still decides whether to retain it as the default (SPE-160) |
| 8 | Four-lane code shipped OFF (`FOURTH_LANE_ENABLED = False`, `FOUR_LANE_CEILING` 4): lane-4 capacity gates, `lane_protocol` queue stamp, `fits_if_cap_were_4`; enabling is a separate reviewed PR, rollback is its revert (SPE-176) |
| 9 | Strict FIFO amended: bounded backfill past a head blocked only by an exclusion key held by a claimed running job, shipped OFF (`BACKFILL_ENABLED = False`, `BACKFILL_MAX = 1`); head protection from declared reservations, same-key order kept, `backfill` / `backfill-shadow` receipts (SPE-176) |
| 9a | Backfill hardening, still OFF: exclusion keys compared by directory identity, with new keys in cargo's own target-dir order; head protection projects tier loss and the latch; claim-time re-check revokes a backfilled grant whose protection broke; `BACKFILL_GRANT_S` 600 s; all blockers in receipts; open preconditions listed. Later amended: wrappers re-queue a revoked or unclaimed-lapsed backfilled grant at its original FIFO position (`--requeue-of`, inherited `order`, chain cap 3); live shadow evidence recorded; only entries whose waiter declared `--requeue-capable` are backfilled (SPE-176) |
| 10 | Bounded backfill enabled (`BACKFILL_ENABLED = True`; `BACKFILL_MAX = 1`, `BACKFILL_GRANT_S = 600`, `BACKFILL_REQUEUE_MAX = 3`, runner protocol 2); four-lane code unchanged (`FOURTH_LANE_ENABLED = False`); rollback is reverting the one-line PR (SPE-176) |
| 10a | `backfill-decision` receipt: candidate, head, outcome and one closed-vocabulary reason, deduplicated per 10 minutes; logging only (SPE-176) |
| 11 | Lane-3 disk margin: a third lane needs `THIRD_LANE_MARGIN` (60 GiB) beyond the heavy floor after all reservations and the request, at every lane site and in head protection; lanes 1, 2 and 4, budget, exclusion keys and caps unchanged (SPE-176) |
| 12 | Third lane in the stable tier: `THIRD_LANE_TIERS = ('stable', 'wide')`; lane 3 still needs the revision 11 margin, so no extra concurrency at 160 to 184 GiB free; lane 4 still OFF and wide-only; `THIRD_LANE_ENABLED` stays the kill switch; monitor reports the effective stable cap (SPE-176) |
| 13 | Backfill grant hysteresis: a new backfill grant needs `BACKFILL_HYSTERESIS` (4 GiB) of head-protecting disk above the floor; the claim-time recheck keeps the plain floor; new decision reason `head-unprotected-hysteresis`; only tightens (SPE-176) |
| 13a | Lane-4 head protection (the prerequisite named in revisions 11 and 12): `_protects_head` also requires the head's own lane-4 margin (`FOURTH_LANE_MARGIN`, 200 GiB after every reservation, the candidate and the head) when the head would take lane 4 once its blockers release, via `_fourth_lane_margin_refusal`; new decision reason `head-unprotected-lane4-margin`; head protection also fails for an unstamped head that would take lane 3 or 4 while four-lane mode is on (`THIRD_LANE_ENABLED` and `FOURTH_LANE_ENABLED`), reported as `head-unprotected-lanes`, because `_lane_refusal` denies those lanes to an unstamped entry (added with the revision 14 pilot); inert while `FOURTH_LANE_ENABLED` is False (SPE-176) |
| 14 | Fourth lane enabled as a monitored, reversible pilot on the owner's instruction (2026-11-23): `FOURTH_LANE_ENABLED = True`. The wide tier gains lane 4 only when the lane-4 gates pass: `FOURTH_LANE_MARGIN` (200 GiB) free after all reservations and the request, the 100 GiB heavy floor, exclusion keys, memory and CPU limits, `FOUR_LANE_CEILING` 4; stable stays at 3; `THIRD_LANE_ENABLED` stays the base switch; the head-protection prerequisite of revisions 11 and 12 is closed by revision 13a; rollback is reverting the one-line PR (SPE-176) |
| 15 | Cumulative free-space-loss cap for floor-only backfill (owner decision 2026-11-24, SPE-188): behind a head that waits for free space alone, backfilled jobs may take at most `BACKFILL_LOSS_CAP` (20 GiB) of usable space, counted from a persisted per-head baseline (`queue/backfill-baseline.json`: head id, free - reserved at the first floor-blocked pass, first-seen time); loss is measured against current free space with a candidate's declared bytes counted as kept, so cleaning jobs are unaffected and reclaimed space restores headroom; the floor, the 4 GiB hysteresis, `BACKFILL_MAX` and the exclusion-key path are unchanged; claim time applies the same cap; new decision reason `cumulative-loss-cap`; only tightens; rollback is reverting the pull request. Measured before the decision: with a 40 GiB head 5 GiB short, retained-output streams widened its shortfall to 25-36 GiB while the floor was never breached (SPE-188) |
| 16 | Adaptive heavy-work admission in shadow (`ADMISSION_ENFORCE = "old"`): modes normal/constrained/high-pressure/critical, level-4 run qualifier, load early guard, swap I/O informational only, `concurrency_hint`, one-mode-at-a-time hysteresis, `shadow.jsonl`; hard protections, lane caps and disk gate unchanged; enforcement is an owner decision; rollback unsets the variable or reverts one commit |
| 17 | Allowlisted `maintenance` workload class (SPE-217): pre-pass grant without a lane or the byte floor for an exact argv with a pinned script sha256 before `not_after`, only while no reservation, GRANTED or CLAIMED entry (classless counts) shares its fixed exclusion key; same-key ordinary entries held back with `maintenance-drain` while it waits (2 h cap) or runs, strict FIFO otherwise; floor, lane caps, backfill and the memory gate unchanged; direct `run`/`reserve` refuse it; one entry, ends 2026-12-12; rollback is reverting the pull request |
| 17a | Standing, bounded (to 2027-03-10) allowlist entry for the incremental reclaim class and the `scripts/disk-lifecycle.py` tick (thresholds 200/160/140 GiB, cooldowns, backoff); floor, lanes, other classes unchanged (SPE-217) |
| 18 | `python-gate` class (2 GiB, 2 jobs, 4 GiB, no exclusion key); whole-suite pytest to it, focused pytest and plain mypy light, every other shape unchanged; optional trust-file `class` for the local-CI recorder; no existing class value, floor or lane cap changed (SPE-216) |
| 19 | Backfill grant memory margin: a new backfill grant needs `BACKFILL_MEM_HYSTERESIS` (1 GiB) between the head's projected memory and its limit; claim-time recheck unchanged; reuses `head-unprotected-hysteresis`; only tightens (HORO-2959) |
| 20 | Workload-specific disk floors on a reviewed host profile (SPE-109, Decision N): per-class floors for `python-gate` (25 GiB) and the new `chrome-bench-isolated` (40 GiB) on the Intel development host only, taken only when argv proves the class; effective floor is the maximum over holders; one low-tier lane; emergency tier, latch, 50 GiB release, swap growth floor, memory gate, backfill, lane 3/4 margins unchanged; any other host and any unproven job stays 100 GiB |
| 21 | Outside-queue reservations no longer disqualify bounded backfill (reverses the revision 9 rule, SPE-613, FOUNDER-20270101-POST-R1400-01 item 2): a live, in-time reservation without a queue id is a blocker of kind `outside-queue`; every other disqualification is logged as `blocker-disqualified`; among eligible candidates a worktree under `~/Bryant-Developments/AI-agent-assembly` is granted first, the rest logged `outranked`; FIFO, the head, floor (100 GiB), SPE-188 floor-only rule, lanes, keys, waiter and memory checks, `BACKFILL_MAX` 1 and the kill switch unchanged |

## Revision 21: backfill past a head held by an outside reservation; AASM pick priority (SPE-613)

Revision 9 made a reservation without a queue id (a job started with `disk-admission.py run` or `reserve` rather than through the queue)
disqualify backfill, on the reasoning that such a holder has no known release path. Observed: q002966 (`container-suite`, key
`docker`) waited about 40 minutes behind the outside reservation `rec665` on `docker`; because that holder disqualified backfill, every
independent follower waited too. The holder is in fact no less knowable than a claimed queue entry: `live_reservations` already drops a
holder whose wrapper is gone or whose pid was reused (start-token compare) and marks an uninspectable or still-running-workload one
`unresolved`. **This revision reverses revision 9's rule for exactly that case.** Authority: founder record FOUNDER-20270101-POST-R1400-01,
item 2. Only `_excl_only_blockers`, its two callers and the candidate pick change.

- **Blocker rule.** A clashing reservation with a `queue_id` behaves as before (it must match a CLAIMED entry by label and pid). One with no
  `queue_id` is a blocker (`kind: outside-queue`, id `res:<label>`) when it is not past its time limit, not `unresolved` and the clash row
  has keys. Everything else (orphan, unclaimed grant, past time limit, unresolved, stale queue id, no keys) still disqualifies, fail closed.
  The claim-time re-check uses the same helper, so a grant made beside an outside holder is not revoked as `head-not-excl-only`, and one
  whose holder then passes its time limit is.
- **Visible stalls.** `_excl_only_blockers` returns `(blockers, why)`, `why` from a closed set (`past-ttl`, `unresolved`, `orphan`,
  `unclaimed-grant`, `queue-id-mismatch`, `no-keys`, `holder-unknown`). A head disqualified that way writes one `backfill-decision`
  `blocker-disqualified` receipt with `blocker_why`, against the head, deduplicated per 10 minutes like the others. Receipt `blockers` carry
  `kind`, `pid` and `expires`; `backfill` and `backfill-decision` carry `priority`.
- **Priority among eligible candidates only.** The scan is the same FIFO scan, and a refused or qualifying entry still adds its keys to the
  skipped set, so a later entry never overtakes an earlier one on a shared key. Of the entries that qualify, the pass grants the lowest rank,
  then the oldest: rank 0 is an entry whose real worktree path is under `account_home()/Bryant-Developments/AI-agent-assembly` (compared on
  path components, constant `PRIORITY_WORKTREE_ROOT`, no flag file), rank 1 everything else. A qualifier that lost is logged `outranked`.
  Priority never reorders the head or an in-order grant and never skips the floor, lane, budget, key, waiter, head-protection or memory-gate
  check: it only chooses between candidates that already passed them. With `BACKFILL_MAX` above 1 the scan repeats beside each grant.
- **Backfill never extends the head's wait, with no aging timer.** The head still waits for the outside holder's whole life (a holder that
  keeps refreshing its TTL keeps the head waiting, exactly as before this revision); what is bounded is the delay backfill adds. A 'stop
  backfilling after N seconds' rule cannot help a head that waits on a key (only the holder's exit releases it) and would recreate the stall,
  so the bound is structural: an overtaker never shares the head's key;
  `_protects_head` keeps the head's lane, 100 GiB floor plus 4 GiB margin and memory; at most `BACKFILL_MAX` (1) overtakers are in flight,
  counted from entry states under the lock; the claim-time re-check revokes a grant whose protection lapsed; every pass starts from the
  oldest entry; and `_reserve` refuses `queue-ahead` while an entry waits, so an outside job cannot take the key ahead of a waiting head.
  When the holder exits, the head is granted first.
- **Unchanged.** The 100 GiB floor, the SPE-188 floor-only rule (a floor-refused head beside an outside holder has a second refusal and gets
  no backfill) and its loss cap, lanes and tiers, the memory gate, `BACKFILL_ENABLED` as the kill switch, `BACKFILL_MAX` 1, `BACKFILL_GRANT_S`.
- **Rollback.** Revert the pull request; revision 9's rule returns and the decision vocabulary loses the two new reasons.
