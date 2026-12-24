#!/usr/bin/env python3
"""Per-job external-target route (CANDIDATE, scratch, NOT installed, no grant authority, does not change any live gate).

route(job) either returns a plan that builds into a verified external volume or REFUSES. There is no internal fallback: every failure path
returns REFUSE with a reason and leaves nothing reserved. The internal SSD is still charged by the unchanged live admission (heavy-run);
this layer adds only (1) a mount identity check, (2) an atomic external reservation (O_EXCL file, byte-counted, floor + contention cap), and
(3) the target path placement under a per-job directory. Release removes only the reservation file this job created.
"""
import json, os, sys, time
GIB = 2**30
DEFAULT = {'ext_floor_gib': 100, 'ext_cap_jobs': 2, 'residual_gib': {'build-crate': 2, 'build-workspace': 6}}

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

def reserve(dirpath, job_id, gib, target=None):
    os.makedirs(dirpath, exist_ok=True); path = os.path.join(dirpath, job_id + '.res')
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)  # raises if the same job id already holds one
    with os.fdopen(fd, 'w') as f: json.dump({'id': job_id, 'gib': gib, 'pid': os.getpid(), 'ts': time.time(), 'target': target}, f)
    return path

def held(dirpath):
    j = g = 0
    for n in (os.listdir(dirpath) if os.path.isdir(dirpath) else []):
        if n.endswith('.res'):
            try:
                with open(os.path.join(dirpath, n)) as f: d = json.load(f)
            except Exception: return {'jobs': 10**6, 'gib': 10**6}  # unreadable reservation: fail closed
            j += 1; g += d['gib']
    return {'jobs': j, 'gib': g}

def release(path):
    if path and os.path.exists(path): os.unlink(path)

def route(job, snap, resdir, policy=None, now=None):
    """Decide and reserve under one exclusive flock, so racing jobs are serialised and the cap and floor are exact (no timestamp ranking)."""
    import fcntl
    os.makedirs(resdir, exist_ok=True)
    with open(os.path.join(resdir, '.lock'), 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        v, why = decide(job, snap, held(resdir), policy, now)
        if v != 'ALLOW': return {'verdict': v, 'reason': why, 'target': None, 'reservation': None}
        try: res = reserve(resdir, job['id'], job['ext_charge_gib'], os.path.join(snap['mountpoint'], job['target_rel']))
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
    """Remove only reservation files whose recorded pid is gone (an interrupted job). Unreadable files are left (fail closed). Returns removed ids."""
    alive = alive or (lambda pid: _alive(pid))
    gone = []
    for n in sorted(os.listdir(dirpath) if os.path.isdir(dirpath) else []):
        if not n.endswith('.res'): continue
        p = os.path.join(dirpath, n)
        try:
            with open(p) as f: d = json.load(f)
        except Exception: continue
        if not alive(d.get('pid')): os.unlink(p); gone.append(d.get('id'))
    return gone

def _alive(pid):
    if type(pid) is not int or pid <= 0: return True  # unknown owner: keep the reservation
    try: os.kill(pid, 0)
    except ProcessLookupError: return False
    except PermissionError: return True
    return True
