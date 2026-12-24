#!/usr/bin/env python3
"""Recurring disk-pressure policy for the one authorized class of regenerable build cache (SPE-217, ADR 0017 revision 17 addendum).

`tick` reads free space once (`df -k`, no tree walk), appends a sample, and below the maintenance threshold submits at most one
allowlisted reclaim of ~/.cargo/shared-target/debug/incremental through scripts/heavy-run (class `maintenance`), under cooldowns.
The reclaim script itself refuses while a build or any consumer is open; this tool never kills, interrupts or deletes anything.
Anything broader than that one class is report-only and needs its own explicit authorization (docs/RESOURCE-ADMISSION.md).

Test hooks (CAE_LIFECYCLE_TEST_ROOT, _DF_KB, _NOW, _HEAVY_RUN) are honored only when the interpreter is NOT isolated; the launchd agent
runs `python3 -I`, so it never honors them, whatever the environment says.

Non-interference (founder directive 2026-12-14): before it records an attempt or submits anything, a tick checks that the host is not busy
(1-minute load per core above MAX_LOAD_PER_CORE, or the kernel's memory-pressure level at warning or above). A busy host DEFERS the tick:
no attempt is recorded, so no cooldown starts, and the next 15-minute tick re-checks, which is the automatic resume once the host is idle.
Only near the 100 GiB heavy floor (below EMERGENCY_AT) does a busy host not defer; the reclaim script still refuses while any build holds
its lock or any consumer has a path open, and nothing here ever kills, pauses or restarts a workload."""
import argparse, fcntl, json, math, os, pwd, subprocess, sys, tempfile, time
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

GIB = 1024 ** 3
HEADROOM_TARGET = 200 * GIB      # at or above: ok
MAINTENANCE_AT = 160 * GIB       # below: early maintenance
PRIORITY_AT = 140 * GIB          # below: priority reclamation (the 100 GiB admission floor is unchanged and lower)
COOLDOWN_S = {'maintenance': 12 * 3600, 'priority': 3 * 3600}
REFUSED_RETRY_S = 3600
BACKOFF_S = 24 * 3600
REGROWTH_WINDOW_S = 3 * 3600         # the reference sample must be at most this old
REGROWTH_DROP = 15 * GIB             # free fell this much since the previous sample: builds are refilling the cache, so the yield-based backoff lapses
SMALL_RECLAIM_KB = 2 * 1024 * 1024   # a DONE attempt that frees less than 2 GiB counts as small; two in a row trigger the backoff
ACTION_TIMEOUT_S = 5400              # heavy-run's own wait is capped below; the reclaim job holds at most 1 h
MAX_WAIT_S = 900
SAMPLE_MAX_BYTES = 512 * 1024
HISTORY_KEEP = 10
INTERVAL_S = 900
LABEL = 'com.coding-agent-environment.disk-lifecycle'
HEAVY_LABEL = 'ncc-lifecycle-incremental'
MAX_LOAD_PER_CORE = 1.25              # 1-minute load average divided by logical cores; above it the host is busy and the tick defers
EMERGENCY_AT = 115 * GIB              # below this a busy host no longer defers: the 100 GiB heavy floor is close
PRESSURE_LEVEL_BUSY = 2               # kern.memorystatus_vm_pressure_level: 1 normal, 2 warning, 4 critical
SYSCTL = '/usr/sbin/sysctl'
DF = '/bin/df'
VOLUME = '/System/Volumes/Data'


FUTURE_SLACK_S = 300
REFUSED_EXIT = 77   # heavy-run: refused by the queue (for example the allowlist entry has expired)


class StateCorrupt(Exception):
    pass


def load_empty_target_guard():
    """The pure empty-target guard (scripts/lifecycle-empty-target.py), or None when it cannot be loaded: without it the tick behaves exactly as
    before. It has no I/O, so loading it executes nothing but definitions."""
    try:
        spec = spec_from_file_location('lifecycle_empty_target', Path(__file__).resolve().parent / 'lifecycle-empty-target.py')
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


def target_id(home):
    return os.path.join(home, '.cargo/shared-target/debug/incremental')


def tier_of(free_bytes):
    if free_bytes >= HEADROOM_TARGET:
        return 'ok'
    if free_bytes >= MAINTENANCE_AT:
        return 'watch'
    if free_bytes >= PRIORITY_AT:
        return 'maintenance'
    return 'priority'


def environment(environ=None, isolated=None):
    """(home, state dir, test hooks dict). The account database decides the home; test hooks apply only outside isolated mode."""
    environ = os.environ if environ is None else environ
    isolated = bool(sys.flags.isolated) if isolated is None else isolated
    root = environ.get('CAE_LIFECYCLE_TEST_ROOT')
    testing = bool(root) and not isolated and os.path.isabs(root)
    home = root if testing else pwd.getpwuid(os.getuid()).pw_dir
    hooks = {k: environ.get('CAE_LIFECYCLE_TEST_' + k) for k in ('DF_KB', 'NOW', 'HEAVY_RUN', 'LOAD', 'PRESSURE')} if testing else {}
    return home, os.path.join(home, '.cache/coding-agent-environment/lifecycle'), hooks


def now_of(hooks):
    return float(hooks['NOW']) if hooks.get('NOW') else time.time()


def _exec(argv, timeout):
    """(returncode or None on timeout, stdout capped to 64 KiB). On timeout the child gets SIGTERM, then SIGKILL after 60 s."""
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, (out or '')[:65536]
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
        return None, (out or '')[:65536]


def free_bytes(hooks):
    if hooks.get('DF_KB'):
        return int(hooks['DF_KB']) * 1024
    code, out = _exec([DF, '-k', VOLUME], 30)
    if code != 0:
        raise RuntimeError('df failed')
    return int(out.split('\n')[1].split()[3]) * 1024


def host_busy(hooks):
    """A short reason string when the host is busy with other work, else None. Read-only: one getloadavg and one sysctl, no process listing,
    no command lines. Under test hooks the readings come from the hooks only (absent means idle), so a test never depends on the host."""
    if 'DF_KB' in hooks:
        load, level = hooks.get('LOAD'), hooks.get('PRESSURE')
        cores = 1
    else:
        try:
            load, cores = os.getloadavg()[0], os.cpu_count() or 1
        except OSError:
            load, cores = None, 1
        code, out = _exec([SYSCTL, '-n', 'kern.memorystatus_vm_pressure_level'], 10)
        level = out.strip() if code == 0 else None
    try:
        if load is not None and float(load) / cores > MAX_LOAD_PER_CORE:
            return 'load %.2f per core above %.2f' % (float(load) / cores, MAX_LOAD_PER_CORE)
        if level is not None and int(level) >= PRESSURE_LEVEL_BUSY:
            return 'memory pressure level %s' % int(level)
    except ValueError:
        return None   # an unreadable reading is not evidence of work; the reclaim script's own guards still apply
    return None


def _finite(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:   # an int beyond float range is valid JSON but not a plausible reading
        return False


def read_state(state_dir, now=None):
    """The state dict ({} when absent). Raises StateCorrupt on anything unreadable, malformed, non-finite or from the future: the caller must then take no action."""
    now = time.time() if now is None else now
    path = os.path.join(state_dir, 'state.json')
    try:
        with open(path) as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise StateCorrupt(type(exc).__name__)
    attempts = data.get('attempts') if isinstance(data, dict) else None
    if not isinstance(attempts, list):
        raise StateCorrupt('malformed')
    for a in attempts:
        if not (isinstance(a, dict) and isinstance(a.get('result'), str) and _finite(a.get('ts')) and 0 < a['ts'] <= now + FUTURE_SLACK_S):
            raise StateCorrupt('malformed')
        if 'reclaimed_kb' in a:
            if not _finite(a['reclaimed_kb']):
                raise StateCorrupt('malformed')
            # A df-delta can be slightly negative (concurrent writers); an earlier version stored it as is. Not corruption: clamp.
            a['reclaimed_kb'] = max(0, a['reclaimed_kb'])
    return data


def write_state(state_dir, data):
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix='.state-')
    try:
        with os.fdopen(fd, 'w') as handle:
            json.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, os.path.join(state_dir, 'state.json'))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    dfd = os.open(state_dir, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def append_sample(state_dir, sample):
    path = os.path.join(state_dir, 'samples.jsonl')
    try:
        if os.path.getsize(path) > SAMPLE_MAX_BYTES:
            os.replace(path, path + '.1')   # one backup, replaced each rotation
    except FileNotFoundError:
        pass
    with open(path, 'a') as handle:
        handle.write(json.dumps(sample, separators=(',', ':')) + '\n')


def last_sample_free(state_dir, now=None):
    """`(free_bytes, ts)` of the newest well-formed sample on disk (before this tick appends its own), or None. The samples are df readings
    only. Never raises: a line that is not a JSON object, or has odd values, is skipped."""
    try:
        with open(os.path.join(state_dir, 'samples.jsonl'), 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 4096))
            lines = handle.read().decode('utf-8', 'replace').splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict):
            continue
        free, ts = record.get('free_bytes'), record.get('ts')
        if _finite(free) and free >= 0 and _finite(ts) and ts > 0:
            return free, ts
    return None


def next_eligible(state, tier, now, regrowing=False):
    """(epoch seconds after which an attempt is allowed, reason). `regrowing` (free space fell by REGROWTH_DROP since the previous sample)
    lifts only the yield-based backoff, never the normal cooldown."""
    attempts = state.get('attempts', [])
    if not attempts:
        return 0.0, 'no-previous-attempt'
    last = attempts[-1]
    done = [a for a in attempts if a['result'] == 'DONE']
    if last['result'] == 'REFUSED':
        wait, why = REFUSED_RETRY_S, 'refused-retry'   # a leftover PENDING attempt (crash or failed write) takes the normal cooldown below
    else:
        wait, why = COOLDOWN_S[tier], 'cooldown'
    if not regrowing and len(done) >= 2 and all(a.get('reclaimed_kb', 0) < SMALL_RECLAIM_KB for a in done[-2:]):
        wait, why = max(wait, BACKOFF_S), 'backoff'
    return last['ts'] + wait, why


def action_argv(canonical, home, hooks):
    heavy = hooks.get('HEAVY_RUN') or str(canonical / 'scripts/heavy-run')
    return [heavy, '--label', HEAVY_LABEL, '--class', 'maintenance', '--bytes', '1', '--max-wait-s', str(MAX_WAIT_S),
            '--cargo-target-dir', os.path.join(home, '.cargo/shared-target'), '--ticket', 'SPE-217', '--',
            '/usr/bin/python3', '-I', str(canonical / 'scripts/maintenance/reclaim-shared-incremental.py')]


def parse_outcome(code, out):
    """Closed vocabulary from the reclaim script's evidence JSON (its last stdout line): result, reclaimed_kb_by_df. No paths are kept."""
    for line in reversed(out.splitlines()):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get('result') in ('DONE', 'REFUSED', 'FAILED', 'INTERRUPTED'):
            kb = rec.get('reclaimed_kb_by_df')
            outcome = {'result': rec['result'], 'reclaimed_kb': max(0, kb) if isinstance(kb, int) else 0, 'reason': str(rec.get('reason', ''))[:120]}
            du, finished = rec.get('du_before_kb'), rec.get('finished')
            if type(du) is int and du >= 0:
                outcome['du_before_kb'] = du   # kept so a target measured empty is not reclaimed again for nothing (lifecycle-empty-target.py)
            if isinstance(finished, str) and len(finished) <= 32:
                outcome['finished'] = finished
            return outcome
    if code == REFUSED_EXIT:
        return {'result': 'REFUSED', 'reclaimed_kb': 0, 'reason': 'queue-refused'}   # for example the allowlist entry expired
    if code == 75:
        return {'result': 'FAILED', 'reclaimed_kb': 0, 'reason': 'not-admitted'}
    return {'result': 'TIMEOUT' if code is None else 'FAILED', 'reclaimed_kb': 0, 'reason': 'no evidence' if code is not None else 'timeout'}


def new_wake(previous, free, now, edge):
    """The wake to remember when a regrowth edge lands on a tick that cannot act (the host is busy), else None. `previous` is the
    (free_bytes, ts) reference sample the edge was measured against. Without this the next tick compares against the sample this tick just
    appended, the edge is gone, and a 24 h yield backoff then holds although the documented behaviour is to resume once the host is idle.
    An inconsistent edge (negative free space, or a fall below REGROWTH_DROP) is never remembered."""
    if not edge or previous is None or not _finite(free) or free < 0 or not _finite(previous[0]) or previous[0] - free < REGROWTH_DROP:
        return None
    return {'ts': int(now), 'peak_bytes': previous[0], 'free_bytes': free}


def wake_valid(wake, free, now):
    """True while a remembered wake still stands on its own terms: well formed, a real edge (non-negative original free space that fell at least
    REGROWTH_DROP below the peak), no older than REGROWTH_WINDOW_S (bounded freshness, not extended by repeated deferrals), not dated in the
    future, and free space is still at least REGROWTH_DROP below that peak. Recovery seen in between is a separate check (recovered_since)."""
    if not isinstance(wake, dict) or not _finite(free) or not _finite(now) or free < 0:
        return False
    ts, peak, original = wake.get('ts'), wake.get('peak_bytes'), wake.get('free_bytes')
    if not (_finite(ts) and ts > 0 and _finite(peak) and peak >= 0 and _finite(original) and original >= 0):
        return False
    if peak - original < REGROWTH_DROP:
        return False   # an impossible stored edge: it never fell far enough to be one
    return 0 <= now - ts <= REGROWTH_WINDOW_S and peak - free >= REGROWTH_DROP


def recovered_since(wake, samples):
    """True when any df sample taken after the wake's own tick shows free space back within REGROWTH_DROP of the peak it fell from. Read from the
    samples (appended on every tick, healthy ones included) so that a wake which could not be cleared on disk still cannot be replayed."""
    ts, peak = wake['ts'], wake['peak_bytes']
    return any(sample_ts > ts and peak - sample_free < REGROWTH_DROP for sample_ts, sample_free in samples)


def history_complete(wake, samples):
    """True when the readable sample history provably covers everything since the wake was stored: the sample the wake's own tick appended (same
    second, before the wake was saved) is still in it. samples.jsonl is append-only, so if that sample is readable every later one is too. A rotation
    to samples.jsonl.1, a history longer than the window read, or an unreadable file leaves it missing, and then recovery cannot be ruled out."""
    return any(sample_ts == wake['ts'] for sample_ts, _ in samples)


def read_samples_since(state_dir, since_ts):
    """[(ts, free_bytes)] of the well-formed samples at or after `since_ts` in the last 16 KiB of samples.jsonl. Never raises; an unreadable file
    gives [], which history_complete treats as incomplete."""
    try:
        with open(os.path.join(state_dir, 'samples.jsonl'), 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 16384))
            lines = handle.read().decode('utf-8', 'replace').splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(record, dict) and _finite(record.get('ts')) and _finite(record.get('free_bytes')) and record['ts'] >= since_ts:
            found.append((record['ts'], record['free_bytes']))
    return found


def wake_standing(state_dir, wake, free, now):
    """The wake counts now: valid on its own terms, the sample history since it was stored is complete, and no sample in it shows a recovery. When
    the history is incomplete (rotated, unreadable, too old to read) the wake is NOT honoured: recovery cannot be ruled out, so the conservative
    answer is the pre-wake behaviour. A fresh deferral is unaffected, because its own sample was appended in the same tick."""
    if not wake_valid(wake, free, now):
        return False
    samples = read_samples_since(state_dir, wake['ts'])
    return history_complete(wake, samples) and not recovered_since(wake, samples)


def settle_wake(state_dir, free, now):
    """Best effort, for ticks that never act (ok and watch tiers): drop a stored wake that has expired, recovered or is malformed. Correctness does
    not depend on this write succeeding, because recovery is also read from the samples."""
    try:
        state = read_state(state_dir, now)
    except (StateCorrupt, OSError):
        return
    wake = state.get('wake')
    if wake is None or wake_standing(state_dir, wake, free, now):
        return
    state.pop('wake', None)
    try:
        write_state(state_dir, state)
    except OSError:
        pass


def empty_target_skip(state, home, free, now, regrowing=False):
    """A reason string when another reclaim would be redundant (the last DONE attempt measured this very target empty, recently, and free
    space has not fallen since), else None. Never skips in the emergency range: near the heavy floor an attempt is always allowed."""
    if free < EMERGENCY_AT:
        return None
    guard = load_empty_target_guard()
    if guard is None:
        return None
    done = [a for a in state.get('attempts', []) if a.get('result') == 'DONE']
    if not done:
        return None
    last = done[-1]
    after = last.get('free_after')
    outcome = {'result': 'DONE', 'du_before_kb': last.get('du_before_kb'), 'finished': last.get('finished'),
               'free_after_kb': after // 1024 if type(after) is int else None}
    stored = last.get('target')   # the target that attempt reclaimed; an older record has none and so proves nothing
    evidence = guard.evidence_from_outcome(outcome, stored) if isinstance(stored, str) else None
    action, why = guard.decide(evidence, target_id(home), free, now, regrowing=regrowing)
    return why if action == guard.SKIP else None


WORKTREE_WARNING = 'script-in-linked-worktree: install the canonical checkout copy'


def tick(dry_run=False, environ=None, isolated=None):
    """Returns (exit code, report dict). Exit 0 normal, 3 corrupt state (no action taken), 4 free space unreadable."""
    home, state_dir, hooks = environment(environ, isolated)
    canonical = Path(__file__).resolve().parent.parent
    now = now_of(hooks)
    try:
        free = free_bytes(hooks)
    except Exception:
        return 4, {'result': 'df-failed'}
    tier = tier_of(free)
    report = {'ts': int(now), 'free_bytes': free, 'tier': tier, 'action': 'none'}
    in_worktree = (canonical / '.git').is_file()
    if in_worktree:
        report['warning'] = WORKTREE_WARNING
    if not dry_run:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        lock = os.open(os.path.join(state_dir, 'lock'), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(lock)
            return 0, dict(report, action='busy')
    previous = last_sample_free(state_dir)
    # A fall counts only against a recent reference sample: across an outage or a sampling gap it says nothing about regrowth.
    regrowing = previous is not None and 0 <= now - previous[1] <= REGROWTH_WINDOW_S and previous[0] - free >= REGROWTH_DROP
    try:
        if not dry_run:
            append_sample(state_dir, {'ts': int(now), 'free_bytes': free, 'tier': tier})
        if tier in ('ok', 'watch'):
            if not dry_run:
                settle_wake(state_dir, free, now)   # a recovery seen on a healthy tick ends the wake before any later fall can reuse it
            if in_worktree and not dry_run:
                note_warning(state_dir, now)
            return 0, report
        try:
            state = read_state(state_dir, now)
        except StateCorrupt as exc:
            return 3, dict(report, action='state-corrupt', reason=str(exc))
        edge = regrowing
        wake = state.get('wake')
        woken = wake_standing(state_dir, wake, free, now)
        if wake is not None and not woken and not dry_run:
            state.pop('wake', None)   # expired, recovered or malformed: drop it so it cannot revive on a later slow fall
            try:
                write_state(state_dir, state)
            except OSError:
                pass
        regrowing = edge or woken   # a remembered wake counts exactly like the edge that created it
        allowed_at, why = next_eligible(state, tier, now, regrowing)
        if now < allowed_at:
            return 0, dict(report, action='cooldown', reason=why, next_eligible_ts=int(allowed_at))
        skip = empty_target_skip(state, home, free, now, regrowing)
        if skip:
            return 0, dict(report, action='skip-empty', reason=skip)   # no attempt recorded; the next tick re-checks by itself
        busy = host_busy(hooks) if free >= EMERGENCY_AT else None
        if busy:
            fresh = new_wake(previous, free, now, edge) if not dry_run else None
            if fresh is not None:
                state['wake'] = fresh   # a fresh edge on a deferral is remembered, not lost
                try:
                    write_state(state_dir, state)
                except OSError as exc:
                    # Not swallowed: the edge is lost, so say so and exit 5 (nothing was run; the exit code is the existing state-write failure).
                    return 5, dict(report, action='deferred-busy', reason=busy, warning='wake-not-saved: %s' % type(exc).__name__)
            return 0, dict(report, action='deferred-busy', reason=busy)   # no attempt recorded: the next tick re-checks and resumes by itself
        argv = action_argv(canonical, home, hooks)
        if dry_run:
            return 0, dict(report, action='would-run', command=argv)
        # Record the attempt BEFORE running it: a crash, SIGKILL or failed write after the reclaim then still leaves a cooldown behind.
        pending = {'result': 'PENDING', 'reclaimed_kb': 0, 'ts': int(now), 'tier': tier, 'free_before': free}
        state['attempts'] = (state.get('attempts', []) + [pending])[-HISTORY_KEEP:]
        state.pop('wake', None)   # the wake is consumed by this attempt, whatever it finds
        if in_worktree:
            state['warning'] = WORKTREE_WARNING
        try:
            write_state(state_dir, state)
        except OSError:
            return 5, dict(report, action='state-write-failed')   # fail closed: nothing was run
        code, out = _exec(argv, ACTION_TIMEOUT_S)
        outcome = parse_outcome(code, out)
        try:
            after = free_bytes(hooks)
        except Exception:
            after = None
        state['attempts'][-1] = dict(pending, **outcome, free_after=after, target=target_id(home))
        for _ in range(2):   # the disk may be nearly full: try once more before leaving the PENDING record to stand
            try:
                write_state(state_dir, state)
                break
            except OSError:
                continue
        else:
            return 5, dict(report, action='ran', outcome=outcome, warning='state-finalize-failed; the pending record stands')
        return 0, dict(report, action='ran', outcome=outcome)
    finally:
        if not dry_run:
            os.close(lock)


def note_warning(state_dir, now):
    try:
        state = read_state(state_dir, now)
        if state.get('warning') != WORKTREE_WARNING:
            state.setdefault('attempts', [])
            state['warning'] = WORKTREE_WARNING
            write_state(state_dir, state)
    except (StateCorrupt, OSError):
        pass


def status(environ=None, isolated=None):
    home, state_dir, hooks = environment(environ, isolated)
    now = now_of(hooks)
    free = free_bytes(hooks)
    tier = tier_of(free)
    rec = {'free_bytes': free, 'tier': tier, 'thresholds_gib': {'target': 200, 'maintenance': 160, 'priority': 140}}
    if (Path(__file__).resolve().parent.parent / '.git').is_file():
        rec['warning'] = WORKTREE_WARNING
    try:
        state = read_state(state_dir, now)
        attempts = state.get('attempts', [])
        rec['last_attempt'] = attempts[-1] if attempts else None
        if attempts and attempts[-1]['result'] == 'REFUSED' and attempts[-1].get('reason') == 'queue-refused':
            rec['attention'] = 'allowlist expired/refused: the queue refused the reclaim job; renew the allowlist entry by a reviewed PR'
        if tier in ('maintenance', 'priority'):
            allowed_at, why = next_eligible(state, tier, now)
            rec['next_eligible_ts'], rec['next_eligible_reason'] = int(max(allowed_at, now)), why
        rec['state'] = 'ok'
    except StateCorrupt as exc:
        rec['state'] = 'corrupt: ' + str(exc)
    try:
        with open(os.path.join(state_dir, 'samples.jsonl')) as handle:
            rec['samples'] = sum(1 for _ in handle)
    except OSError:
        rec['samples'] = 0
    return rec


def plist(script):
    """The launchd agent as text; `script` must be the canonical checkout's copy (a feature worktree path would vanish with it)."""
    return '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>%s</string>
<key>ProgramArguments</key><array><string>/usr/bin/python3</string><string>-I</string><string>%s</string><string>tick</string></array>
<key>StartInterval</key><integer>%d</integer>
<key>RunAtLoad</key><true/>
<key>ProcessType</key><string>Background</string>
<key>Nice</key><integer>10</integer>
<key>LowPriorityIO</key><true/>
<key>ThrottleInterval</key><integer>30</integer>
<key>StandardOutPath</key><string>/dev/null</string>
<key>StandardErrorPath</key><string>/dev/null</string>
</dict></plist>
''' % (LABEL, script, INTERVAL_S)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    sub = parser.add_subparsers(dest='cmd', required=True)
    t = sub.add_parser('tick')
    t.add_argument('--json', action='store_true')
    t.add_argument('--dry-run', action='store_true', help='read free space and show what would run; write and run nothing')
    s = sub.add_parser('status')
    s.add_argument('--json', action='store_true')
    p = sub.add_parser('plist', help='print the launchd agent (installs nothing; installing is an owner-run step)')
    p.add_argument('--script', default=str(Path(__file__).resolve()), help='the canonical checkout copy of this script')
    args = parser.parse_args(argv)
    if args.cmd == 'plist':
        if (Path(args.script).resolve().parent.parent / '.git').is_file():
            print('warning: %s is inside a linked worktree; use the canonical checkout copy' % args.script, file=sys.stderr)
        sys.stdout.write(plist(args.script))
        return 0
    if args.cmd == 'status':
        rec = status()
        print(json.dumps(rec) if args.json else '\n'.join('%s: %s' % kv for kv in rec.items()))
        return 0
    code, rec = tick(dry_run=args.dry_run)
    print(json.dumps(rec) if args.json else ' '.join('%s=%s' % (k, v) for k, v in rec.items() if k != 'command'))
    return code


if __name__ == '__main__':
    sys.exit(main())
