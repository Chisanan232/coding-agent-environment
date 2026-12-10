#!/usr/bin/env python3
"""Recurring disk-pressure policy for the one authorized class of regenerable build cache (SPE-217, ADR 0017 revision 19).

`tick` reads free space once (`df -k`, no tree walk), appends a sample, and below the maintenance threshold submits at most one
allowlisted reclaim of ~/.cargo/shared-target/debug/incremental through scripts/heavy-run (class `maintenance`), under cooldowns.
The reclaim script itself refuses while a build or any consumer is open; this tool never kills, interrupts or deletes anything.
Anything broader than that one class is report-only and needs its own explicit authorization (docs/RESOURCE-ADMISSION.md).

Test hooks (CAE_LIFECYCLE_TEST_ROOT, _DF_KB, _NOW, _HEAVY_RUN) are honored only when the interpreter is NOT isolated; the launchd agent
runs `python3 -I`, so it never honors them, whatever the environment says."""
import argparse, fcntl, json, os, pwd, subprocess, sys, tempfile, time
from pathlib import Path

GIB = 1024 ** 3
HEADROOM_TARGET = 200 * GIB      # at or above: ok
MAINTENANCE_AT = 160 * GIB       # below: early maintenance
PRIORITY_AT = 140 * GIB          # below: priority reclamation (the 100 GiB admission floor is unchanged and lower)
COOLDOWN_S = {'maintenance': 12 * 3600, 'priority': 3 * 3600}
REFUSED_RETRY_S = 3600
BACKOFF_S = 24 * 3600
SMALL_RECLAIM_KB = 2 * 1024 * 1024   # a DONE attempt that frees less than 2 GiB counts as small; two in a row trigger the backoff
ACTION_TIMEOUT_S = 5400              # heavy-run's own wait is capped below; the reclaim job holds at most 1 h
MAX_WAIT_S = 900
SAMPLE_MAX_BYTES = 512 * 1024
HISTORY_KEEP = 10
INTERVAL_S = 900
LABEL = 'com.coding-agent-environment.disk-lifecycle'
HEAVY_LABEL = 'ncc-lifecycle-incremental'
DF = '/bin/df'
VOLUME = '/System/Volumes/Data'


class StateCorrupt(Exception):
    pass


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
    hooks = {k: environ.get('CAE_LIFECYCLE_TEST_' + k) for k in ('DF_KB', 'NOW', 'HEAVY_RUN')} if testing else {}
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


def read_state(state_dir):
    """The state dict ({} when absent). Raises StateCorrupt on anything unreadable or malformed: the caller must then take no action."""
    path = os.path.join(state_dir, 'state.json')
    try:
        with open(path) as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise StateCorrupt(type(exc).__name__)
    attempts = data.get('attempts') if isinstance(data, dict) else None
    if not isinstance(attempts, list) or not all(isinstance(a, dict) and isinstance(a.get('ts'), (int, float)) and isinstance(a.get('result'), str)
                                                 for a in attempts):
        raise StateCorrupt('malformed')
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


def next_eligible(state, tier, now):
    """(epoch seconds after which an attempt is allowed, reason)."""
    attempts = state.get('attempts', [])
    if not attempts:
        return 0.0, 'no-previous-attempt'
    last = attempts[-1]
    done = [a for a in attempts if a['result'] == 'DONE']
    if last['result'] == 'REFUSED':
        wait, why = REFUSED_RETRY_S, 'refused-retry'
    else:
        wait, why = COOLDOWN_S[tier], 'cooldown'
    if len(done) >= 2 and all(a.get('reclaimed_kb', 0) < SMALL_RECLAIM_KB for a in done[-2:]):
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
            return {'result': rec['result'], 'reclaimed_kb': kb if isinstance(kb, int) else 0, 'reason': str(rec.get('reason', ''))[:120]}
    return {'result': 'TIMEOUT' if code is None else 'FAILED', 'reclaimed_kb': 0, 'reason': 'no evidence' if code is not None else 'timeout'}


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
    if not dry_run:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        lock = os.open(os.path.join(state_dir, 'lock'), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(lock)
            return 0, dict(report, action='busy')
    try:
        if not dry_run:
            append_sample(state_dir, {'ts': int(now), 'free_bytes': free, 'tier': tier})
        if tier in ('ok', 'watch'):
            return 0, report
        try:
            state = read_state(state_dir)
        except StateCorrupt as exc:
            return 3, dict(report, action='state-corrupt', reason=str(exc))
        allowed_at, why = next_eligible(state, tier, now)
        if now < allowed_at:
            return 0, dict(report, action='cooldown', reason=why, next_eligible_ts=int(allowed_at))
        argv = action_argv(canonical, home, hooks)
        if dry_run:
            return 0, dict(report, action='would-run', command=argv)
        code, out = _exec(argv, ACTION_TIMEOUT_S)
        outcome = parse_outcome(code, out)
        try:
            after = free_bytes(hooks)
        except Exception:
            after = None
        attempt = dict(outcome, ts=int(now), tier=tier, free_before=free, free_after=after)
        state['attempts'] = (state.get('attempts', []) + [attempt])[-HISTORY_KEEP:]
        write_state(state_dir, state)
        return 0, dict(report, action='ran', outcome=outcome)
    finally:
        if not dry_run:
            os.close(lock)


def status(environ=None, isolated=None):
    home, state_dir, hooks = environment(environ, isolated)
    now = now_of(hooks)
    free = free_bytes(hooks)
    tier = tier_of(free)
    rec = {'free_bytes': free, 'tier': tier, 'thresholds_gib': {'target': 200, 'maintenance': 160, 'priority': 140}}
    try:
        state = read_state(state_dir)
        attempts = state.get('attempts', [])
        rec['last_attempt'] = attempts[-1] if attempts else None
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
