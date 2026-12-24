#!/usr/bin/env python3
"""Per-job external-target route (opt-in, NOT installed, no grant authority, does not change any live gate). It is the SUPPORTED WRITER of the
external reservation that scripts/disk-admission.py reads and binds to the job (`hdd_route.py reserve ... ; heavy-run --external-proof ... ; hdd_route.py release`).

route(job) either returns a plan that builds into a verified external volume or REFUSES. There is no internal fallback: every failure path
returns REFUSE with a reason and leaves nothing reserved. The internal SSD is still charged by the unchanged live admission (heavy-run);
this layer adds only (1) a mount identity check, (2) an atomic external reservation (O_EXCL file, byte-counted, floor + contention cap), and
(3) the target path placement under a per-job directory. Release removes only the reservation file this job created.
"""
import json, os, sys, time
GIB = 2**30
DEFAULT = {'ext_floor_gib': 100, 'ext_cap_jobs': 2, 'residual_gib': {'build-crate': 2, 'build-workspace': 6}}

MAX_FILE_BYTES = 4096

def read_small_json(path):
    """(object, None) or (None, why): the descriptor pattern of disk-admission.read_small_json_file. O_NOFOLLOW (a symlink refuses), O_NONBLOCK (a FIFO,
    device or socket can never block the open), fstat on the OPENED descriptor for regular file, owner and size, and at most MAX_FILE_BYTES + 1 bytes
    read. Anything else, including malformed or non-object JSON, is a refusal, never a hang and never zero."""
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0))
        import stat as _stat
        info = os.fstat(fd)
        if not _stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > MAX_FILE_BYTES: return None, 'not a small regular file owned by this user'
        data = b''
        while len(data) <= MAX_FILE_BYTES:
            chunk = os.read(fd, MAX_FILE_BYTES + 1 - len(data))
            if not chunk: break
            data += chunk
        if len(data) > MAX_FILE_BYTES: return None, 'not a small regular file owned by this user'
        def no_dupes(pairs):
            if len({k for k, _ in pairs}) != len(pairs): raise ValueError('repeated key')
            return dict(pairs)
        doc = json.loads(data.decode('utf-8'), object_pairs_hook=no_dupes)
    except (OSError, ValueError, RecursionError): return None, 'unreadable or not unambiguous JSON'
    finally:
        if fd is not None: os.close(fd)
    return (doc, None) if isinstance(doc, dict) else (None, 'not a JSON object')

def decide(job, snap, held, policy=None, now=None):
    """Pure. job: {id, cls, ext_charge_gib, target_rel}; snap: {mounted, dev, expect_dev, internal_dev, free_gib, ts}; held: {'jobs': n, 'gib': x}."""
    p = dict(DEFAULT, **(policy or {})); now = time.time() if now is None else now
    if not snap or not snap.get('mounted'): return ('REFUSE', 'volume-not-mounted')
    if snap.get('dev') is None or snap.get('dev') != snap.get('expect_dev'): return ('REFUSE', 'volume-identity-mismatch')
    if snap.get('dev') == snap.get('internal_dev'): return ('REFUSE', 'target-on-internal-device')
    if abs(now - snap.get('ts', 0)) > 60: return ('REFUSE', 'snapshot-stale')
    if os.path.isabs(job['target_rel']) or '..' in job['target_rel'].split('/'): return ('REFUSE', 'target-escapes-volume')
    if held['jobs'] + 1 > p['ext_cap_jobs']: return ('QUEUE', 'external-contention-cap')
    free = snap.get('free_gib')
    if free is None: return ('REFUSE', 'free-unknown')
    if free - held['gib'] - job['ext_charge_gib'] < p['ext_floor_gib']: return ('REFUSE', 'external-floor')
    return ('ALLOW', 'ok')

def reserve(dirpath, job_id, gib, target=None, pid=None):
    os.makedirs(dirpath, exist_ok=True); path = os.path.join(dirpath, job_id + '.res')
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)  # raises if the same job id already holds one
    with os.fdopen(fd, 'w') as f: json.dump({'id': job_id, 'gib': gib, 'pid': pid if pid is not None else os.getpid(), 'ts': time.time(), 'target': target}, f)
    return path

def held(dirpath):
    j = g = 0
    try: names = os.listdir(dirpath) if os.path.isdir(dirpath) else []
    except OSError: return {'jobs': 10**6, 'gib': 10**6}
    for n in names:
        if n.endswith('.res'):
            d, why = read_small_json(os.path.join(dirpath, n))
            gib = d.get('gib') if d else None
            if why or type(gib) not in (int, float) or not gib == gib or gib in (float('inf'), float('-inf')) or gib <= 0:
                return {'jobs': 10**6, 'gib': 10**6}   # unreadable, non-regular or malformed reservation: fail closed
            j += 1; g += gib
    return {'jobs': j, 'gib': g}

def release(path):
    if path and os.path.exists(path): os.unlink(path)

class LockTimeout(Exception):
    pass

def _lock_file(resdir, timeout_s=10.0):
    """Open and exclusively flock `<resdir>/.lock`, retrying non-blocking for at most timeout_s; raises LockTimeout on contention only. The deadline
    starts BEFORE the open, the open can never block (O_NONBLOCK; a FIFO with no reader fails at once), and the opened descriptor must be a regular
    file owned by this user. Every open or fstat error propagates as OSError (unusable); it is never read as contention. Caller closes the file."""
    import fcntl, stat as _stat
    end = time.monotonic() + timeout_s
    os.makedirs(resdir, exist_ok=True)
    fd = os.open(os.path.join(resdir, '.lock'), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not _stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid(): raise OSError('lock file is not a regular file owned by this user')
    except BaseException:
        os.close(fd); raise
    lk = os.fdopen(fd, 'a')
    while True:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB); return lk
        except BlockingIOError:                       # contention only: any other OSError is not "busy" and propagates as unusable
            if time.monotonic() >= end:
                lk.close(); raise LockTimeout('reservation lock busy')
            time.sleep(0.05)
        except OSError:
            lk.close(); raise

def route(job, snap, resdir, policy=None, now=None):
    """Decide and reserve under one exclusive flock, so racing jobs are serialised and the cap and floor are exact (no timestamp ranking)."""
    try: lk = _lock_file(resdir)
    except LockTimeout: return {'verdict': 'QUEUE', 'reason': 'reservation-lock-busy', 'target': None, 'reservation': None}
    except OSError: return {'verdict': 'REFUSE', 'reason': 'reservation-lock-unusable', 'target': None, 'reservation': None}
    with lk:
        v, why = decide(job, snap, held(resdir), policy, now)
        if v != 'ALLOW': return {'verdict': v, 'reason': why, 'target': None, 'reservation': None}
        try: res = reserve(resdir, job['id'], job['ext_charge_gib'], os.path.join(snap['mountpoint'], job['target_rel']), job.get('owner_pid'))
        except FileExistsError: return {'verdict': 'REFUSE', 'reason': 'duplicate-job-id', 'target': None, 'reservation': None}
    return {'verdict': 'ALLOW', 'reason': 'ok', 'target': os.path.join(snap['mountpoint'], job['target_rel']), 'reservation': res}

def allocate(job, snap, resdir, internal_reserve, policy=None, now=None):
    """Two-device atomic allocation: external reservation first, then the internal one (internal_reserve(job) -> bool or raises).
    Any internal refusal or error rolls the external reservation back, so neither device keeps a partial hold."""
    d = route(job, snap, resdir, policy, now)
    if d['verdict'] != 'ALLOW': return d
    try: ok = internal_reserve(job)
    except Exception: ok = False
    if not ok:
        release(d['reservation']); return {'verdict': 'REFUSE', 'reason': 'internal-refused-rolled-back', 'target': None, 'reservation': None}
    return d

def free_job(d, internal_release):
    """Release both devices; the internal release runs even when the external file is already gone."""
    try: internal_release()
    finally: release(d.get('reservation'))


def reap(dirpath, alive=None):
    """Remove only reservation files whose recorded pid is gone, under the same lock as route() and re-reading each file right before it is removed.
    A file that is unreadable or not an object is left alone (fail closed); one bad file does not stop the sweep. Returns the removed ids."""
    alive = alive or (lambda pid: _alive(pid))
    gone = []
    if not os.path.isdir(dirpath): return gone
    lk = _lock_file(dirpath)
    with lk:
        for n in sorted(os.listdir(dirpath)):
            if not n.endswith('.res'): continue
            p = os.path.join(dirpath, n)
            try:
                d, why = read_small_json(p)
                if why or d.get('id') is None or alive(d.get('pid')): continue
                again, why2 = read_small_json(p)          # re-read just before removing: the same dead owner, not a fresh reservation
                if why2 or again != d: continue
                os.unlink(p); gone.append(d['id'])
            except Exception: continue
    return gone

def _alive(pid):
    if type(pid) is not int or pid <= 0: return True  # unknown owner: keep the reservation
    try: os.kill(pid, 0)
    except ProcessLookupError: return False
    except PermissionError: return True
    return True


def _load_da():
    import importlib.util
    spec = importlib.util.spec_from_file_location('disk_admission', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'disk-admission.py'))
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module); return module

def _enrolment(da, path):
    doc, why = da.read_small_json_file(path)
    if why: return None, 'enrolment ' + why
    mount, res, uuid = doc.get('mount'), doc.get('reservations'), doc.get('uuid')
    if not (isinstance(mount, str) and isinstance(res, str) and isinstance(uuid, str) and os.path.isabs(mount) and os.path.isabs(res)): return None, 'enrolment is incomplete'
    mount, res = os.path.realpath(mount), os.path.realpath(res)
    if not (res.startswith(mount.rstrip('/') + '/')): return None, 'enrolment reservation directory is not inside the volume'
    return dict(mount=mount, resdir=res, uuid=uuid), None

def main(argv=None, da=None, out=None):
    """CLI: reserve | release | reap. Prints one JSON line. Exit 0 ALLOW/ok, 3 QUEUE (cap reached, retry later), 2 REFUSE."""
    import argparse
    out = out or sys.stdout
    ap = argparse.ArgumentParser(prog='hdd_route.py', allow_abbrev=False); sub = ap.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('reserve', allow_abbrev=False)
    r.add_argument('--enrolment', required=True); r.add_argument('--label', required=True); r.add_argument('--target', required=True)
    r.add_argument('--gib', type=float, required=True); r.add_argument('--owner-pid', type=int, required=True); r.add_argument('--proof-out', required=True)
    d = sub.add_parser('release', allow_abbrev=False); d.add_argument('--enrolment', required=True); d.add_argument('--label', required=True); d.add_argument('--owner-pid', type=int, required=True)
    q = sub.add_parser('reap', allow_abbrev=False); q.add_argument('--enrolment', required=True)
    f = sub.add_parser('refresh', allow_abbrev=False)
    f.add_argument('--enrolment', required=True); f.add_argument('--label', required=True); f.add_argument('--target', required=True)
    f.add_argument('--owner-pid', type=int, required=True); f.add_argument('--proof-out', required=True)
    args = ap.parse_args(argv); da = da or _load_da()
    def say(code, **kw): out.write(json.dumps(kw, sort_keys=True) + '\n'); return code
    enrol, why = _enrolment(da, args.enrolment)
    if why: return say(2, verdict='REFUSE', reason=why)
    if args.cmd == 'reap':
        try: return say(0, verdict='OK', reaped=reap(enrol['resdir']))
        except LockTimeout: return say(3, verdict='QUEUE', reason='reservation-lock-busy')
        except OSError: return say(2, verdict='REFUSE', reason='reservation-lock-unusable')
    if not da.LABEL_RE.fullmatch(args.label): return say(2, verdict='REFUSE', reason='invalid-label')
    if args.cmd == 'release':
        path = os.path.join(enrol['resdir'], args.label + '.res'); doc, w = da.read_small_json_file(path)
        if w or doc.get('id') != args.label: return say(2, verdict='REFUSE', reason='no-own-reservation')
        if doc.get('pid') != args.owner_pid and _alive(doc.get('pid')): return say(2, verdict='REFUSE', reason='not-the-owner')   # only the owner, or anyone once the owner is gone
        try: lk = _lock_file(enrol['resdir'])
        except LockTimeout: return say(3, verdict='QUEUE', reason='reservation-lock-busy')
        except OSError: return say(2, verdict='REFUSE', reason='reservation-lock-unusable')
        with lk:
            doc, w = da.read_small_json_file(path)      # re-read under the lock: the hold may have been reaped and re-reserved since the first read
            if w or doc.get('id') != args.label: return say(2, verdict='REFUSE', reason='no-own-reservation')
            if doc.get('pid') != args.owner_pid and _alive(doc.get('pid')): return say(2, verdict='REFUSE', reason='not-the-owner')
            release(path)
        return say(0, verdict='OK', released=args.label)
    if args.cmd == 'refresh':
        # A new proof (new timestamp) for the caller's OWN live reservation only, so a job that waited in the queue still verifies at declare.
        path = os.path.join(enrol['resdir'], args.label + '.res'); doc, w = da.read_small_json_file(path)
        if w or doc.get('id') != args.label or doc.get('pid') != args.owner_pid or doc.get('target') != args.target or not _alive(args.owner_pid):
            return say(2, verdict='REFUSE', reason='no-own-reservation')
        cur = da.external_uuid_of(enrol['mount'])
        if cur is None or cur.lower() != enrol['uuid'].lower(): return say(2, verdict='REFUSE', reason='volume-not-mounted-or-changed')
        try:
            fd = os.open(args.proof_out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'w') as f2: json.dump({'target': args.target, 'uuid': enrol['uuid'], 'ts': time.time()}, f2)
        except OSError: return say(2, verdict='REFUSE', reason='proof-not-written')
        return say(0, verdict='OK', reason='refreshed', proof=args.proof_out)
    # reserve
    if not (args.gib == args.gib and 0 < args.gib < 10**6) or args.owner_pid <= 0 or not _alive(args.owner_pid): return say(2, verdict='REFUSE', reason='invalid-gib-or-owner')
    target = args.target
    if not os.path.isabs(target) or os.path.realpath(target) != target: return say(2, verdict='REFUSE', reason='target-not-canonical')
    cur = da.external_uuid_of(enrol['mount'])
    if cur is None or cur.lower() != enrol['uuid'].lower(): return say(2, verdict='REFUSE', reason='volume-not-mounted-or-changed')
    free = da.external_capacity_of(target)
    snap = dict(mounted=True, dev=da.external_dev_of(target), expect_dev=da.external_dev_of(enrol['mount']), internal_dev=da.external_dev_of('/System/Volumes/Data'),
                free_gib=None if free is None else free / GIB, ts=time.time(), mountpoint=enrol['mount'])
    job = dict(id=args.label, cls='external', ext_charge_gib=args.gib, target_rel=os.path.relpath(target, enrol['mount']), owner_pid=args.owner_pid)
    res = route(job, snap, enrol['resdir'])
    if res['verdict'] != 'ALLOW' or res['target'] != target: 
        if res['verdict'] == 'ALLOW': release(res['reservation'])
        return say(3 if res['verdict'] == 'QUEUE' else 2, verdict=res['verdict'] if res['target'] in (None, target) else 'REFUSE', reason=res['reason'] if res['target'] in (None, target) else 'target-mismatch')
    try:
        fd = os.open(args.proof_out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as f: json.dump({'target': target, 'uuid': enrol['uuid'], 'ts': time.time()}, f)
    except OSError:
        release(res['reservation']); return say(2, verdict='REFUSE', reason='proof-not-written')
    return say(0, verdict='ALLOW', reason='ok', target=target, reservation=res['reservation'], proof=args.proof_out)

if __name__ == '__main__':
    sys.exit(main())
