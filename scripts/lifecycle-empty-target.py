#!/usr/bin/env python3
"""Pure guard for the disk lifecycle (SPE-217): do not spend another reclaim admission on a target that was just measured empty.

q002330 and q002331 each took a maintenance admission, found ~/.cargo/shared-target/debug/incremental empty (du_before_kb 0, 0 KB
reclaimed) and left free space unchanged. The existing yield backoff needs two small DONE attempts in a row before it holds, so an empty
target costs two admissions before anything changes. This module decides, from the last reclaim evidence alone, whether one more attempt
is redundant. It has no I/O, no clock, no imports beyond `json`, `math`, `calendar` and `time` (for string parsing only). scripts/disk-lifecycle.py
calls it from `empty_target_skip` before a tick spends an admission, and for the regrowth-wake history rules (`parse_sample_lines`, `wake_history`)
at the end of this file; nothing else uses it.

Scope, deliberately narrow:
  * it can only answer 'skip' for one case: the last attempt on the SAME target measured it empty, recently, and free space has not
    fallen since. Every other input answers 'run', which means "this guard does not object": the lifecycle's own tier, cooldown, busy and
    admission rules still decide whether anything actually runs;
  * it never changes a threshold, a tier or the heavy floor, and it knows nothing about other work, so it cannot suppress it;
  * anything missing, malformed, stale, from the future or unmeasured answers 'run' (fail toward the existing behaviour).
"""
import calendar
import json
import math
import time

GIB = 1024 ** 3
# How long an "empty" measurement stays believable. A day: after that one attempt re-measures the target.
EMPTY_EVIDENCE_MAX_AGE_S = 24 * 3600
# Free space that fell by this much or more since the empty measurement means something wrote to the volume (a build may have
# repopulated the target), so the guard stands down: a fall of exactly this amount is regrowth. A smaller fall is ordinary noise.
EMPTY_REGROWTH_FREE_DROP = 2 * GIB

SKIP = 'skip'
RUN = 'run'


def _int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def evidence_from_outcome(outcome, target_id):
    """The closed-vocabulary evidence record for one reclaim result, or None when the outcome cannot support a decision.

    `outcome` is the reclaim script's evidence JSON as a dict (result, du_before_kb, free_after_kb, finished); `target_id` is the target the
    caller reclaimed. Nothing else from the outcome is kept: no paths, no process names."""
    if not isinstance(outcome, dict) or not isinstance(target_id, str) or not target_id:
        return None
    du, free_after, finished = outcome.get('du_before_kb'), outcome.get('free_after_kb'), outcome.get('finished')
    if outcome.get('result') != 'DONE' or not _int(du) or du < 0 or not _int(free_after) or free_after < 0:
        return None
    if not isinstance(finished, str):
        return None
    try:
        stamp = calendar.timegm(time.strptime(finished, '%Y-%m-%dT%H:%M:%SZ'))
    except (ValueError, OverflowError):
        return None
    return {'result': 'DONE', 'du_before_kb': du, 'free_after_kb': free_after, 'finished_ts': stamp, 'target_id': target_id}


def decide(evidence, target_id, free_now, now, max_age_s=EMPTY_EVIDENCE_MAX_AGE_S, drop=EMPTY_REGROWTH_FREE_DROP, regrowing=False):
    """(action, reason). `SKIP` only when the last reclaim of this same target found it empty, recently, and free space has not fallen since.

    evidence: dict from evidence_from_outcome (or None); target_id: the target the next attempt would reclaim; free_now: df free bytes now;
    now: epoch seconds; regrowing: the lifecycle's own regrowth signal (free space fell by REGROWTH_DROP since its previous sample, which
    already lifts the yield backoff for that one tick). A true signal is a real wake and is never skipped, even when the net change since the
    empty evidence is small (free space may have risen and fallen back in between). `RUN` means only that this guard has no objection."""
    if regrowing:
        return RUN, 'regrowing'   # any truthy value: the one tick that lifts the backoff must not be spent on a skip
    if evidence is None:
        return RUN, 'no-evidence'
    if not isinstance(evidence, dict) or not isinstance(target_id, str) or not target_id:
        return RUN, 'malformed'
    du, free_after, finished = evidence.get('du_before_kb'), evidence.get('free_after_kb'), evidence.get('finished_ts')
    if evidence.get('result') != 'DONE':
        return RUN, 'not-done'
    if not _int(du) or du < 0:
        return RUN, 'missing-measurement'
    if not _int(free_after) or free_after < 0 or not _finite_number(finished) or finished <= 0:
        return RUN, 'malformed'
    if not isinstance(evidence.get('target_id'), str) or evidence['target_id'] != target_id:
        return RUN, 'target-changed'
    if du > 0:
        return RUN, 'not-empty'
    if not _finite_number(now) or not _finite_number(free_now) or free_now < 0 or not _finite_number(max_age_s) or not _finite_number(drop):
        return RUN, 'unmeasured'
    age = now - finished
    if age < 0:
        return RUN, 'future-measurement'   # no slack: a measurement dated after now cannot be trusted at all
    if age > max_age_s:
        return RUN, 'stale-measurement'
    if free_now <= free_after * 1024 - drop:
        return RUN, 'regrowth'   # a fall of exactly `drop` already counts; only a smaller fall (or a rise) can skip
    return SKIP, 'confirmed-empty'


# --- Regrowth-wake history (pure: sample lines in, verdict out) ----------------------------------------------------------------------
# A wake is remembered when a regrowth edge lands on a tick that cannot act. It must stop counting once free space recovered, and it must never
# count on history that cannot be read with certainty. The rules below read the append-only samples as ORDERED ROWS (file order is the only
# trustworthy order inside one second) and answer conservatively: anything unclear is HISTORY_INCOMPLETE, and the caller then does not honour
# the wake, which is exactly the behaviour before the wake existed.
HISTORY_STANDING = 'standing'
HISTORY_RECOVERED = 'recovered'
HISTORY_INCOMPLETE = 'incomplete'


def _unambiguous_object(pairs):
    """json object_pairs_hook: a repeated key (at any depth) makes the row ambiguous. json.loads would silently keep the LAST value, so a row could say
    ts=190 GiB first and 119 GiB last and be read as 119; refusing the whole row is the only reading that cannot be steered."""
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError('duplicate key')
        record[key] = value
    return record


def parse_sample_lines(lines):
    """[(ts, free_bytes) | None] in file order. A blank line is skipped; every other line that is not a well-formed, unambiguous sample (not JSON, not
    an object, a repeated key anywhere in it, a missing, boolean, non-finite or negative field, a nesting too deep to parse, or not text) becomes None
    and is NEVER dropped, so a lost or ambiguous row stays visible to wake_history instead of looking like no row at all."""
    rows = []
    for line in lines:
        if not isinstance(line, str):
            rows.append(None); continue
        text = line.strip()
        if not text:
            continue
        try:
            record = json.loads(text, object_pairs_hook=_unambiguous_object)
        except (ValueError, RecursionError):
            rows.append(None); continue
        ok = isinstance(record, dict) and _finite_number(record.get('ts')) and _finite_number(record.get('free_bytes')) and record['free_bytes'] >= 0
        rows.append((record['ts'], record['free_bytes']) if ok else None)
    return rows


def wake_history(wake, rows, drop):
    """HISTORY_STANDING, HISTORY_RECOVERED or HISTORY_INCOMPLETE for `wake` ({ts, peak_bytes, free_bytes}) against `rows` (parse_sample_lines output).

    The wake's own row is the one sample with the wake's second AND the wake's free value: a different row that merely shares the second is not it.
    No such row, or more than one (a duplicate cannot be told apart), is INCOMPLETE. Only rows AFTER the own row in file order count, whatever
    their timestamp second. After it: a row that is not a well-formed sample, or one dated before the wake (time went backwards, so the order
    cannot be trusted), is INCOMPLETE; a row within `drop` of the peak is a RECOVERY (exactly `drop` below the peak is not). RECOVERED wins over
    INCOMPLETE because a seen recovery is a fact; STANDING needs a unique own row and every later row readable, ordered and unrecovered."""
    if not isinstance(wake, dict) or not isinstance(rows, (list, tuple)) or not _finite_number(drop):
        return HISTORY_INCOMPLETE
    ts, peak, own_free = wake.get('ts'), wake.get('peak_bytes'), wake.get('free_bytes')
    if not (_finite_number(ts) and _finite_number(peak) and _finite_number(own_free)):
        return HISTORY_INCOMPLETE

    def sample(row):
        ok = isinstance(row, (tuple, list)) and len(row) == 2 and _finite_number(row[0]) and _finite_number(row[1]) and row[1] >= 0
        return (row[0], row[1]) if ok else None

    own = [i for i, row in enumerate(rows) if sample(row) == (ts, own_free)]
    if len(own) != 1:
        return HISTORY_INCOMPLETE
    recovered = incomplete = False
    for row in rows[own[0] + 1:]:
        row = sample(row)
        if row is None or row[0] < ts:
            incomplete = True
        elif peak - row[1] < drop:
            recovered = True
    return HISTORY_RECOVERED if recovered else HISTORY_INCOMPLETE if incomplete else HISTORY_STANDING
