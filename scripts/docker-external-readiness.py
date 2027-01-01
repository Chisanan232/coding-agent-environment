#!/usr/bin/env python3
"""Read-only readiness checks for moving Docker Desktop's disk image to the enrolled external volume (SPE-611).

  docker-external-readiness.py check   [--json] [--manifest-out FILE] [--enrolment F] [--settings F] [--docker-raw F]
  docker-external-readiness.py plan    [--json] [--measure] [same paths]
  docker-external-readiness.py compare [--json] --manifest BEFORE --manifest AFTER

Nothing here starts, stops, moves, prunes or configures Docker. `check` reads the enrolment, the volume identity (diskutil), the size of
Docker.raw, `docker images`/`docker volume ls` (only when the daemon already answers; a stopped Docker is NOT_RUN, never started), the
admission queue and the measurements. `--manifest-out` is the only file it writes. `plan --measure` writes and deletes one temp file
(<= 256 MiB) on the verified external volume to time it.

`docker_volume_ok()` is the guard a `docker`-keyed job asks before it starts: OK while Docker's DataFolder is NOT on the enrolled volume
(today: always, a no-op), and while it is, OK only when the volume identity still verifies, else REFUSE (the job waits, never starts, never
falls back to the internal disk). It is not wired into heavy-run by this change.

Verdicts: PASS, FAIL (fail closed, with a named reason), INCOMPLETE (a probe was NOT_RUN, e.g. Docker stopped). The copy helpers at the end
(verified_copy) exist for the tested backup/rollback drill; the CLI never calls them.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

GIB = 2**30
TARGET_FACTOR = 1.5                    # the target must hold this multiple of Docker.raw's allocated size
MEASURE_MAX = 256 * 1024 * 1024
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SETTINGS = os.path.expanduser('~/Library/Group Containers/group.com.docker/settings-store.json')
DEFAULT_DATA_FOLDER = os.path.expanduser('~/Library/Containers/com.docker.docker/Data/vms/0/data')
INTERNAL_PATH = os.path.expanduser('~')   # the internal data volume; never derived from Docker.raw, which may already be on the external one
BLOCKING_STATES = ('CLAIMED', 'GRANTED')
_LOAD = object()


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _da():
    return sys.modules.get('disk_admission_readiness') or _load('disk_admission_readiness', 'disk-admission.py')


def default_floor():
    """The admission gate's own internal floor; this script never carries a lower number."""
    return _da().HEAVY_FLOOR


def load_enrolment():
    """(enrolment dict | None, why | None) through the repo's own reader; CAE_EXTERNAL_ENROLMENT overrides the path."""
    ed = _load('external_default_readiness', 'external_default.py')
    return ed.load_enrolment(os.environ.get(ed.ENROLMENT_ENV) or ed.ENROLMENT_PATH, _da().read_small_json_file)


def _run(argv, timeout=30):
    done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return done.returncode, done.stdout


def _json_from(argv):
    try:
        code, out = _run(argv, timeout=120)
        return json.loads(out) if code == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def default_probes():
    da_path = os.path.join(HERE, 'disk-admission.py')

    def queue():
        doc = _json_from([sys.executable, da_path, 'queue', 'status', '--json'])
        return doc.get('entries') if isinstance(doc, dict) and doc.get('readable', True) else None
    return {'uuid_of': lambda mount: _da().external_uuid_of(mount), 'is_mount': os.path.ismount,
            'free': lambda path: shutil.disk_usage(path).free, 'docker': _run, 'queue': queue,
            'measurements': lambda: _json_from([sys.executable, da_path, 'measurements', '--json'])}


def _under(path, root):
    """Case-insensitive (macOS volumes usually are; matching too much only makes the guard refuse, never fail open)."""
    path, root = os.path.realpath(path).casefold(), os.path.realpath(root).casefold()
    return path == root or path.startswith(root.rstrip('/') + '/')


def allocated_bytes(path):
    return os.stat(path).st_blocks * 512


def volume_identity(enrol, probes):
    """(ok, reason). Fails closed: unmounted, not a mount point (a plain directory on the internal disk), UUID unreadable or changed."""
    mount = os.path.realpath(enrol['mount'])
    if not os.path.exists(mount):
        return False, 'unmounted: %s does not exist' % mount
    if not probes['is_mount'](mount):
        return False, 'not-a-mount: %s exists but is not a mount point (a plain directory is not the enrolled volume)' % mount
    current = probes['uuid_of'](mount)
    if not current:
        return False, 'uuid-unreadable: the volume UUID of %s could not be read' % mount
    if current.lower() != str(enrol['uuid']).lower():
        return False, 'uuid-changed: %s is a different volume than the enrolled one' % mount
    return True, 'identity verified'


def _step(status, reason='', **extra):
    return dict(extra, status=status, reason=reason)


def check_integrity(raw):
    if not os.path.isfile(raw):
        return _step('FAIL', 'Docker.raw is missing at %s' % raw)
    virtual, alloc = os.stat(raw).st_size, allocated_bytes(raw)
    facts = {'path': raw, 'virtual_bytes': virtual, 'allocated_bytes': alloc, 'sparse': alloc < virtual}
    if virtual == 0 or alloc == 0:
        return _step('FAIL', 'Docker.raw is empty (size %d, allocated %d)' % (virtual, alloc), **facts)
    return _step('PASS', 'present', **facts)


def check_capacity(enrol, raw, probes, floor, internal_path):
    """Target free >= 1.5 x allocated; internal free after a rollback copy (Docker.raw back on the internal disk) >= floor.
    While Docker.raw is still internal its space is already counted, so the rollback adds nothing to the current internal free."""
    if not os.path.isfile(raw):
        return _step('FAIL', 'no Docker.raw to size')
    alloc, mount = allocated_bytes(raw), os.path.realpath(enrol['mount'])
    try:
        target_free, internal_free = probes['free'](mount), probes['free'](internal_path)
    except OSError as exc:
        return _step('FAIL', 'free space unreadable (%s)' % exc.__class__.__name__)
    raw_internal = not _under(raw, mount)
    after = internal_free - (0 if raw_internal else alloc)
    facts = {'allocated_bytes': alloc, 'target_free_bytes': target_free, 'target_needed_bytes': int(alloc * TARGET_FACTOR),
             'internal_free_bytes': internal_free, 'internal_free_after_rollback_bytes': after, 'floor_bytes': floor}
    if target_free < alloc * TARGET_FACTOR:
        return _step('FAIL', 'target free %.1f GiB < %.1f GiB (1.5 x allocated)' % (target_free / GIB, alloc * TARGET_FACTOR / GIB), **facts)
    if after < floor:
        return _step('FAIL', 'internal free after a rollback copy %.1f GiB would breach the %d GiB floor' % (after / GIB, floor // GIB), **facts)
    return _step('PASS', 'target and internal floor ok', **facts)


def capture_manifest(docker):
    """{'status': 'PASS', 'manifest': ...} or {'status': 'NOT_RUN', ...}. `docker(argv) -> (returncode, stdout)`; never starts Docker."""
    try:
        code, images = docker(['docker', 'images', '--no-trunc', '--format', '{{.ID}}\t{{.Repository}}\t{{.Tag}}'])
        vcode, volumes = docker(['docker', 'volume', 'ls', '--format', '{{.Name}}'])
    except (OSError, subprocess.SubprocessError) as exc:
        return _step('NOT_RUN', 'docker unavailable (%s)' % exc.__class__.__name__)
    if code != 0 or vcode != 0:
        return _step('NOT_RUN', 'docker is not running; it is never started by this script')
    by_id = {}
    for line in images.splitlines():
        parts = line.split('\t')
        if len(parts) != 3 or not parts[0]:
            continue
        tags = by_id.setdefault(parts[0], [])
        if '<none>' not in (parts[1], parts[2]):
            tags.append('%s:%s' % (parts[1], parts[2]))
    manifest = {'captured': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                'images': [{'id': i, 'tags': sorted(t)} for i, t in sorted(by_id.items())],
                'volumes': sorted(v for v in volumes.splitlines() if v.strip())}
    return _step('PASS', '%d images, %d volumes' % (len(manifest['images']), len(manifest['volumes'])), manifest=manifest)


def compare_manifests(before, after):
    """What existed before and is gone after. Additions are not a loss."""
    now = {i['id']: set(i.get('tags', [])) for i in after.get('images', [])}
    missing_images = sorted(i['id'] for i in before.get('images', []) if i['id'] not in now)
    missing_tags = sorted(t for i in before.get('images', []) if i['id'] in now for t in i.get('tags', []) if t not in now[i['id']])
    missing_volumes = sorted(set(before.get('volumes', [])) - set(after.get('volumes', [])))
    lost = missing_images or missing_tags or missing_volumes
    return {'verdict': 'FAIL' if lost else 'PASS', 'missing_images': missing_images, 'missing_tags': missing_tags, 'missing_volumes': missing_volumes}


def check_quiet_window(entries):
    if entries is None:
        return _step('NOT_RUN', 'the admission queue could not be read')
    busy = [e.get('id') for e in entries if e.get('state') in BLOCKING_STATES and ('docker' in (e.get('excl_keys') or []) or e.get('class') == 'container-suite')]
    if busy:
        return _step('FAIL', 'a container-suite/docker job is %s: %s' % ('/'.join(BLOCKING_STATES), ', '.join(map(str, busy))), entries=busy)
    return _step('PASS', 'no CLAIMED/GRANTED container-suite or docker entry')


def check_saving(raw, measurements):
    out = {'one_off_internal_saving_bytes': allocated_bytes(raw) if os.path.isfile(raw) else None,
           'container_suite_p95_bytes': None, 'container_suite_max_bytes': None}
    if isinstance(measurements, dict):
        groups = (measurements.get('footprints') or {}).get('groups') or []
        docker = next((g for g in groups if g.get('class') == 'container-suite' and g.get('kind') == 'docker'), None)
        if docker:
            out.update(container_suite_p95_bytes=docker.get('p95_end_born_bytes'), container_suite_max_bytes=docker.get('max_end_born_bytes'),
                       observation=docker.get('observation'))
        out['class_estimate'] = ((measurements.get('classes') or {}).get('container-suite') or {}).get('estimate')
    measured = out['container_suite_p95_bytes'] is not None
    return _step('PASS' if measured else 'NOT_MEASURED', '' if measured else 'the per-job fall has insufficient evidence; judge by host free space', **out)


def _identity_step(enrol, probes):
    ok, why = volume_identity(enrol, probes)
    return _step('PASS' if ok else 'FAIL', why)


def _guarded(fn, status='NOT_RUN'):
    """A probe that raises is a structured `status` step (NOT_RUN by default), never a traceback."""
    try:
        return fn()
    except Exception as exc:   # noqa: BLE001 - any probe failure must be reported, not crash the report
        return _step(status, 'probe-error: %s' % exc.__class__.__name__)


def run_check(enrol, raw, probes, floor=None, internal_path=None, manifest_out=None):
    floor = default_floor() if floor is None else floor
    internal_path = internal_path or INTERNAL_PATH
    checks = {}
    if enrol is None:
        checks['identity'] = _step('FAIL', 'no-enrolment: no usable external enrolment')
        checks['capacity'] = _step('FAIL', 'no-enrolment')
    else:
        checks['identity'] = _guarded(lambda: _identity_step(enrol, probes))
        checks['capacity'] = _guarded(lambda: check_capacity(enrol, raw, probes, floor, internal_path))
    checks['integrity'] = _guarded(lambda: check_integrity(raw))
    cap = _guarded(lambda: capture_manifest(probes['docker']))
    if cap['status'] == 'PASS' and manifest_out:
        _write_json(manifest_out, cap['manifest'])
    checks['manifest'] = _step(cap['status'], cap['reason'], written=manifest_out if cap['status'] == 'PASS' and manifest_out else None)
    checks['quiet_window'] = _guarded(lambda: check_quiet_window(probes['queue']()))
    checks['saving'] = _guarded(lambda: check_saving(raw, probes['measurements']()), 'NOT_MEASURED')
    statuses = [c['status'] for c in checks.values()]
    return {'verdict': 'FAIL' if 'FAIL' in statuses else 'INCOMPLETE' if 'NOT_RUN' in statuses else 'PASS', 'checks': checks}


def _write_json(path, doc):
    tmp = '%s.tmp-%d' % (path, os.getpid())
    with open(tmp, 'w') as f:
        json.dump(doc, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def _data_folder(settings_path):
    """(folder | None, why | None). Read-only; only the DataFolder key is taken."""
    try:
        with open(settings_path) as f:
            doc = json.load(f)
        folder = doc.get('DataFolder')
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, AttributeError):
        return None, 'settings-unreadable: %s could not be parsed' % settings_path
    if folder is None:
        return None, None
    if not isinstance(folder, str) or not folder:
        return None, 'settings-invalid: DataFolder is not a non-empty path'
    folder = os.path.expanduser(folder)
    if not os.path.isabs(folder):
        return None, 'settings-invalid: DataFolder %r is relative (not resolved against the working directory)' % folder
    return folder, None


def docker_volume_ok(settings_path=None, enrolment=_LOAD, probes=None):
    """(ok, reason) for a `docker`-keyed job. OK while DataFolder is not under the enrolled mount (the whole point: a no-op today); when it is,
    OK only if the volume identity verifies. A settings file that exists but cannot be parsed is REFUSED (the job waits; nothing falls back)."""
    folder, why = _data_folder(settings_path or os.environ.get('CAE_DOCKER_SETTINGS') or DEFAULT_SETTINGS)
    if why:
        return False, why
    if enrolment is _LOAD:
        enrolment, _ = load_enrolment()
    if folder is None:
        return True, 'docker data folder is the default internal location'
    if enrolment is None:
        if os.path.realpath(folder).casefold().startswith('/volumes/'):
            return False, 'no usable enrolment: the docker data folder is under /Volumes but the enrolled volume cannot be identified'
        return True, 'docker data folder is not on the enrolled external volume'
    if not _under(folder, enrolment['mount']):
        return True, 'docker data folder is not on the enrolled external volume'
    ok, why = volume_identity(enrolment, probes or default_probes())
    return (True, 'docker data folder is on the external volume and it verifies') if ok else (False, why)


def measure_rate(directory, size=128 * 1024 * 1024):
    """(write B/s, read B/s) over one temp file of `size` (<= 256 MiB) in `directory`, deleted afterwards."""
    if size > MEASURE_MAX:
        raise ValueError('measurement file is capped at 256 MiB')
    block = os.urandom(1024 * 1024)
    fd, path = tempfile.mkstemp(dir=directory, prefix='.readiness-rate-')
    try:
        start = time.monotonic()
        with os.fdopen(fd, 'wb') as f:
            for _ in range(size // len(block)):
                f.write(block)
            f.flush(); os.fsync(f.fileno())
        write = size / max(time.monotonic() - start, 1e-9)
        with open(path, 'rb') as f:
            try:
                import fcntl
                fcntl.fcntl(f.fileno(), 48, 1)   # F_NOCACHE: time the disk, not the page cache
            except (ImportError, OSError):
                pass
            start = time.monotonic()
            while f.read(len(block)):
                pass
        return write, size / max(time.monotonic() - start, 1e-9)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def build_plan(enrol, raw, probes, floor=None, internal_path=None, rate_fn=None):
    alloc = allocated_bytes(raw) if os.path.isfile(raw) else None
    copy = _step('NOT_MEASURED', 'not measured (run plan --measure on a verified volume)')
    if rate_fn and enrol and alloc:
        ok, why = volume_identity(enrol, probes)
        if ok:
            write, read = rate_fn(os.path.realpath(enrol['mount']))
            copy = _step('MEASURED', 'slower of sequential write %.0f and read %.0f MiB/s' % (write / 2**20, read / 2**20), seconds=alloc / min(write, read))
        else:
            copy = _step('NOT_MEASURED', 'volume identity failed: ' + why)
    target = os.path.join(enrol['mount'], 'ncc-build-outputs', 'docker') if enrol else '<enrolled mount>/ncc-build-outputs/docker'
    steps = [
        'Precondition: `check --json --manifest-out <before.json>` must be PASS (identity, capacity, integrity, quiet window). Keep before.json.',
        'Quiet window: no CLAIMED or GRANTED container-suite or docker queue entry and no running build; never interrupt an active build.',
        'Do not start until docker_volume_ok() is wired into heavy-run (a separate reviewed change), so a docker job waits if the volume vanishes.',
        'Founder-approved restart window: Docker Desktop > Settings > Resources > Advanced > Disk image location > %s > Apply & restart. '
        'Docker itself stops the VM, copies Docker.raw and restarts.' % target,
        'Never edit settings-store.json and never move Docker.raw by hand; the restart is Docker Desktop\'s own.',
        'Verify: docker answers; `check --json --manifest-out <after.json>`; `compare --manifest before.json --manifest after.json` must be PASS.',
        'Rollback: the same setting back to the default disk image location, Apply & restart. It needs the allocated size free on the internal disk '
        'with the floor untouched; keep the old location until the move is verified (Docker removes the source only after its copy).',
    ]
    return {'allocated_bytes': alloc, 'steps': steps, 'copy_time': copy}


# --- backup / rollback drill primitives (tested on temp files; never called by the CLI) -----------------------------------------------

def file_sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def sparse_copy(src, dst):
    """Copy that keeps holes: all-zero chunks are skipped with a seek. `dst` must not exist."""
    size, chunk = os.path.getsize(src), 1024 * 1024
    with open(src, 'rb') as i, open(dst, 'xb') as o:
        while True:
            data = i.read(chunk)
            if not data:
                break
            if data.count(0) == len(data):
                o.seek(len(data), os.SEEK_CUR)
            else:
                o.write(data)
        o.truncate(size)


def verify_copy(src, dst):
    if not os.path.isfile(dst) or os.path.getsize(src) != os.path.getsize(dst):
        return False, 'size mismatch: the copy is missing or partial'
    if file_sha256(src) != file_sha256(dst):
        return False, 'checksum mismatch'
    return True, 'verified'


def verified_copy(src, dst):
    """(ok, reason). Never overwrites; on any failure removes only the destination this call created. The source is only read."""
    if os.path.lexists(dst):
        return False, 'destination exists'
    try:
        sparse_copy(src, dst)
        ok, why = verify_copy(src, dst)
    except OSError as exc:
        ok, why = False, 'copy failed (%s)' % exc.__class__.__name__
    if not ok and os.path.lexists(dst):
        os.unlink(dst)
    return ok, why


# --- CLI ------------------------------------------------------------------------------------------------------------------------------

def _paths(args):
    if args.enrolment:
        ed = _load('external_default_readiness', 'external_default.py')
        enrol, why = ed.load_enrolment(args.enrolment, _da().read_small_json_file)
    else:
        enrol, why = load_enrolment()
    settings = args.settings or os.environ.get('CAE_DOCKER_SETTINGS') or DEFAULT_SETTINGS
    folder, _ = _data_folder(settings)
    raw = args.docker_raw or os.path.join(folder or DEFAULT_DATA_FOLDER, 'Docker.raw')
    return enrol, why, raw


def _emit(doc, as_json, lines):
    if as_json:
        print(json.dumps(doc, sort_keys=True))
    else:
        print('\n'.join(lines))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = p.add_subparsers(dest='cmd', required=True)
    for name in ('check', 'plan'):
        s = sub.add_parser(name)
        s.add_argument('--json', action='store_true')
        s.add_argument('--enrolment'); s.add_argument('--settings'); s.add_argument('--docker-raw')
        if name == 'check':
            s.add_argument('--manifest-out')
        else:
            s.add_argument('--measure', action='store_true')
    c = sub.add_parser('compare')
    c.add_argument('--json', action='store_true'); c.add_argument('--manifest', action='append', required=True)
    args = p.parse_args(argv)

    if args.cmd == 'compare':
        if len(args.manifest) != 2:
            p.error('compare needs exactly two --manifest (before, after)')
        docs = []
        for path in args.manifest:
            with open(path) as f:
                docs.append(json.load(f))
        r = compare_manifests(*docs)
        _emit(r, args.json, ['compare: %s' % r['verdict']] + ['missing %s: %s' % (k, ', '.join(r[k])) for k in ('missing_images', 'missing_tags', 'missing_volumes') if r[k]])
        return 0 if r['verdict'] == 'PASS' else 1

    enrol, why, raw = _paths(args)
    probes = default_probes()
    if args.cmd == 'check':
        r = run_check(enrol, raw, probes, manifest_out=args.manifest_out)
        _emit(r, args.json, ['verdict: %s' % r['verdict']] + ['%-13s %-12s %s' % (k, v['status'], v['reason']) for k, v in r['checks'].items()])
        return 1 if r['verdict'] == 'FAIL' else 0
    r = build_plan(enrol, raw, probes, rate_fn=measure_rate if args.measure else None)
    _emit(r, args.json, ['%d. %s' % (n, s) for n, s in enumerate(r['steps'], 1)] + ['copy time: %s %s' % (r['copy_time']['status'], r['copy_time']['reason'])])
    return 0


if __name__ == '__main__':
    sys.exit(main())
