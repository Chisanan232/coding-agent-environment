#!/usr/bin/env python3
"""Host disk-pressure admission adapter (SPE-109 stage S1).

Answers one question for a caller: may this unit of work start given the free
space on the host data volume right now. This is a thin admission adapter over
Glomeris, the single storage authority. It is NOT a cleanup engine, registry
or daemon: it deletes nothing, tracks no resources or leases, and runs only
when called. Nothing calls it yet, so it protects nothing host-wide until a
later stage wires it into an entry point.

Free space comes from the pinned Glomeris core `status --json` (binary
resolved through the installed storage-core receipt, verified by
storage-integration.py). A statvfs reading of /System/Volumes/Data (else `/`)
is a cross-check and fallback: the smaller reading wins, either source alone
suffices, and only when both fail does the check refuse. Glomeris pressure
levels (WARN/PRESSURED/CRITICAL/EMERGENCY, by percent or bytes) are advisory
input only and are ignored here; the admission tier is computed from free bytes.

Tiers by free space (GiB = 1024**3): emergency < 20, low 20..<100,
stable 100..<200, wide >= 200. Heavy work needs stable or wide. Light work
is admitted in low, stable and wide and refused in emergency.

A latch is set when free space drops below 20 GiB and is released only once
fresh free space reaches 50 GiB. While latched every weight is refused, light
included. "Held until 50 GiB" means the 20..<50 GiB range stays refused during
recovery; that is the architect's reading, PENDING FOUNDER CONFIRMATION.
The latch comes from the fresh measurement, not only a stored flag: a missing
state file below 50 GiB is latched, and a record that contradicts itself (for
example latch=false with free_bytes under 20 GiB) is treated as corrupt. A
same-user forger who writes a self-consistent record cannot be detected; the
state file is advisory, not a security boundary.
Cleanup work is meant to stay admissible while latched but has no weight
here yet; that is a later stage.

Fail closed: an unreadable volume, a symlinked or non-regular state path, an
unwritable state file, a lock held for over 5 seconds, and a corrupt,
unparsable or wrong-schema state file (counted as latched) all refuse, each
with its own reason.

The only host write is the state file, default
~/.cache/coding-agent-environment/admission/state.json (home from the account
database, not $HOME), plus its .lock. Free space and the state path cannot be
overridden from the command line; tests inject them through arguments.

Exit codes for `check`: 0 admit, 77 refuse, 2 usage error. Callers MUST treat
every non-zero exit, not only 77, as REFUSE; unexpected errors exit 77.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import plistlib
import pwd
import re
import secrets
import shlex
import signal
import stat
import subprocess
import sys
import time
import unicodedata

GIB = 1024 ** 3
EMERGENCY_BELOW = 20 * GIB
LOW_BELOW = 100 * GIB
STABLE_BELOW = 200 * GIB
RELEASE_AT = 50 * GIB


def tier(free_bytes):
    if free_bytes < EMERGENCY_BELOW:
        return 'emergency'
    if free_bytes < LOW_BELOW:
        return 'low'
    if free_bytes < STABLE_BELOW:
        return 'stable'
    return 'wide'


WEIGHTS = ('heavy', 'light')
ADMITTED_TIERS = {'heavy': ('stable', 'wide'), 'light': ('low', 'stable', 'wide')}


def next_latch(free_bytes, state):
    """Set below 20 GiB; once set, released only at 50 GiB or more."""
    if free_bytes < EMERGENCY_BELOW:
        return True
    if state.get('latch') and free_bytes < RELEASE_AT:
        return True
    return False


def decide(weight, free_bytes, state, class_floor=None):
    """Return (admit, new_state, reason) for one unit of work.

    class_floor (ADR 0017 revision 20) is a PROVEN per-class floor in bytes, EMERGENCY_BELOW <= floor < LOW_BELOW. It lets a heavy job
    in the low tier through once free space is at least that floor. The latch above is judged first and is never relaxed."""
    if weight not in WEIGHTS:
        raise ValueError('weight must be heavy or light')
    current = tier(free_bytes)
    new_state = dict(state, latch=next_latch(free_bytes, state))
    if new_state['latch']:
        return False, new_state, '%s refused: latched until free space reaches 50 GiB (tier %s)' % (weight, current)
    if current in ADMITTED_TIERS[weight]:
        return True, new_state, '%s admitted in tier %s' % (weight, current)
    if weight == 'heavy' and current == 'low' and class_floor is not None and EMERGENCY_BELOW <= class_floor < LOW_BELOW \
            and free_bytes >= class_floor:
        return True, new_state, 'heavy admitted in tier low under its %d GiB class floor' % (class_floor // GIB)
    return False, new_state, '%s refused in tier %s' % (weight, current)


STATE_VERSION = 1
LOCK_TIMEOUT = 5.0
STATE_RELATIVE = '.cache/coding-agent-environment/admission/state.json'


def account_home():
    # The account database, not $HOME: the environment is caller-controlled.
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def default_state_path():
    return account_home() / STATE_RELATIVE


class StateError(Exception):
    """The state file or its location cannot be trusted; kind names the refusal."""

    def __init__(self, message, kind='state-untrusted'):
        super().__init__(message)
        self.kind = kind


def _refuse_symlinks(path):
    # lstat semantics: a redirected file or directory could point the write elsewhere.
    for candidate in (path, path.parent):
        if candidate.is_symlink():
            raise StateError('state path is a symlink: %s' % candidate)
    # Any redirected ancestor between the account home and the file counts too.
    root = account_home()
    if path.parent.is_relative_to(root):
        expected = os.path.join(os.path.realpath(root), path.parent.relative_to(root))
        if os.path.realpath(path.parent) != expected:
            raise StateError('state directory has a symlinked ancestor: %s' % path.parent)


@contextmanager
def state_lock(path):
    """Serialize every read-modify-write of the state file across processes."""
    _refuse_symlinks(path)
    # exist_ok: two first-time callers may race to create the directory.
    os.makedirs(path.parent, mode=0o700, exist_ok=True)
    os.chmod(path.parent, 0o700)
    descriptor = os.open(str(path) + '.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        # Bounded: a stuck holder must produce a refusal, never a hung caller.
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise StateError('lock held for more than %gs' % LOCK_TIMEOUT, 'state-lock-timeout')
                time.sleep(0.05)
        yield
    finally:
        os.close(descriptor)


def write_json_atomic(path, record):
    """Atomically replace a private JSON file; call while holding state_lock."""
    _refuse_symlinks(path)
    # Random per call: a leftover from a crashed writer must never block later writes.
    temporary = path.with_name('.%s.%s.tmp' % (path.name, secrets.token_hex(8)))
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, 'w') as handle:
            json.dump(record, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        # Persist the rename itself, not only the file contents.
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def iso_utc(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def write_state(path, free_bytes, latch, now=None):
    """Atomically replace the state file; call while holding state_lock."""
    record = {'version': STATE_VERSION, 'timestamp': iso_utc(now or datetime.now(timezone.utc)),
              'free_bytes': free_bytes, 'tier': tier(free_bytes), 'latch': bool(latch)}
    write_json_atomic(path, record)
    return record


def read_state(path):
    """Return the stored state, {} when none exists; StateError when untrustworthy."""
    _refuse_symlinks(path)
    try:
        # O_NONBLOCK: opening a FIFO must not wait for a writer.
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise StateError('state unreadable: %s' % exc, 'state-corrupt')
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise StateError('state is not a regular file', 'state-not-regular')
        try:
            record = json.loads(handle.read(65536))
        except (OSError, ValueError) as exc:
            raise StateError('state unreadable: %s' % exc, 'state-corrupt')
    valid = (isinstance(record, dict) and record.get('version') == STATE_VERSION
             and type(record.get('latch')) is bool and type(record.get('free_bytes')) is int
             and record.get('tier') in ('emergency', 'low', 'stable', 'wide')
             and isinstance(record.get('timestamp'), str))
    if not valid:
        raise StateError('state has the wrong schema', 'state-corrupt')
    # A record cannot honestly show an unlatched host below the latch line.
    if record['tier'] != tier(record['free_bytes']) or (not record['latch'] and record['free_bytes'] < EMERGENCY_BELOW):
        raise StateError('state contradicts itself', 'state-corrupt')
    return record


DATA_VOLUME = '/System/Volumes/Data'


class VolumeError(Exception):
    """Free space could not be measured, so nothing can be admitted."""


def read_free_bytes():
    # On Darwin `/` is the sealed system volume and sits near 5% forever; the
    # data volume is the one that fills up.
    mount = DATA_VOLUME if os.path.exists(DATA_VOLUME) else '/'
    try:
        stats = os.statvfs(mount)
    except OSError as exc:
        raise VolumeError('cannot read free space on %s: %s' % (mount, exc))
    return stats.f_bavail * stats.f_frsize


GLOMERIS_TIMEOUT = 10


def read_glomeris_free():
    """Free bytes from the pinned Glomeris core `status --json`.

    The binary comes from the installed storage-core receipt, only when
    storage-integration.py verifies it as installed. Glomeris pressure
    levels in the output are advisory and deliberately ignored.
    """
    try:
        from importlib.util import module_from_spec, spec_from_file_location
        spec = spec_from_file_location('storage_integration', Path(__file__).with_name('storage-integration.py'))
        storage = module_from_spec(spec)
        spec.loader.exec_module(storage)
        receipt = account_home() / '.local/share/coding-agent-environment/storage/storage-core.json'
        if storage.receipt_state(receipt) != 'installed':
            raise VolumeError('storage core is not installed')
        binary = storage.read_selection(receipt)[0]['path']
        done = subprocess.run([binary, 'status', '--json'], capture_output=True, text=True,
                              timeout=GLOMERIS_TIMEOUT, stdin=subprocess.DEVNULL, check=True)
        free = json.loads(done.stdout)['free_bytes']
    except VolumeError:
        raise
    except Exception as exc:
        raise VolumeError('glomeris status unavailable: %s' % exc)
    if type(free) is not int or free < 0:
        raise VolumeError('glomeris reported an invalid free_bytes')
    return free


def measure_with_source(glomeris=read_glomeris_free, statvfs=read_free_bytes):
    """(free bytes, source name) of the smaller readable source; VolumeError if none reads."""
    values, errors = [], []
    for name, source in (('glomeris', glomeris), ('statvfs', statvfs)):
        try:
            values.append((source(), name))
        except VolumeError as exc:
            errors.append(str(exc))
    if not values:
        raise VolumeError('; '.join(errors))
    return min(values)


def measure_free_bytes(glomeris=read_glomeris_free, statvfs=read_free_bytes):
    """Smaller of the readable sources; refuses only when none is readable."""
    return measure_with_source(glomeris, statvfs)[0]


RESERVATIONS_DIR = 'reservations'
LABEL_RE = re.compile(r'[A-Za-z0-9_][A-Za-z0-9._-]{0,63}')
DEFAULT_TTL = 4 * 3600
MAX_TTL = 24 * 3600
HEAVY_FLOOR = LOW_BELOW

# ---------------------------------------------------------------------------------------------------------------------
# Workload-specific disk floors (ADR 0017 revision 20, founder "Decision N"). The universal floor above is HEAVY_FLOOR. A host may
# carry a REVIEWED profile in this table, keyed by its verified IOPlatformUUID and CPU architecture, that names a lower floor for a few
# classes. A floor applies to ONE job only when all of these hold, else that job keeps HEAVY_FLOOR (fail safe):
#   1. the host identity read now (ioreg, platform.machine) is exactly a key of FLOOR_PROFILES, and the profile and floor validate;
#   2. the job declared a class the profile lists, and its argv PROVED that class (floor_proof) at enqueue/run and again at claim;
#   3. the floor is at least EMERGENCY_BELOW: no floor can undercut the emergency tier, and the 20 GiB latch / 50 GiB release are
#      judged first and unchanged.
# The mutual-exclusion keys, lane caps, queue order, memory/CPU budget and the memory gate are not part of this table. Any host not
# listed (every other Mac) behaves exactly as before: no ioreg call is made unless a record carries a floor_proof.
# A launcher is pinned by the sha256 of its script (the maintenance-allowlist precedent); a pin is its own reviewed edit of this table.
FLOOR_PROFILES = {
    ('ECD84ABF-45B6-54BE-8248-3232D49343CB', 'x86_64'): {
        'host': 'MacBookPro15,1 (Intel i7-8850H, 16 GiB), founder development host',
        'floors_gib': {'python-gate': 25, 'chrome-bench-isolated': 40},
        # class -> {launcher script sha256: identifier}; the pin is of the file's bytes, not of its path (docs/RESOURCE-ADMISSION.md)
        'launchers': {'chrome-bench-isolated': {'8eedef5faaf8d14fd14587a58c69162197c4d3dbc9e74e49df9a90feee14eb85': 'cib-30-storeQuotaRun.mjs@1b804cc7'}},
    },
}
# Classes whose only purpose is a reduced floor: a declaration whose argv does not prove it is REFUSED instead of silently charged 100 GiB.
FLOOR_ONLY_CLASSES = ('chrome-bench-isolated',)
CHROME_BENCH_INTERPRETERS = ('node', 'python3')
# A reduced floor is only honoured for a class whose default bytes fit under it with the emergency tier still 1 GiB away.
FLOOR_MIN_HEADROOM_GIB = 1
LOW_TIER_LANES = 1   # one lane for a proven reduced-floor job in the low tier. A second lane there is not offered: the resource budget's own caps and floor stay at the universal figures
IOREG = '/usr/sbin/ioreg'
_UUID_RE = re.compile(r'"IOPlatformUUID"\s*=\s*"([0-9A-Fa-f-]{36})"')


def read_host_identity():
    """(IOPlatformUUID upper-case, machine architecture) of this host, or None when either cannot be read."""
    try:
        done = subprocess.run([IOREG, '-rd1', '-c', 'IOPlatformExpertDevice'], capture_output=True, text=True, timeout=10,
                              stdin=subprocess.DEVNULL)
        found = _UUID_RE.search(done.stdout or '') if done.returncode == 0 else None
        arch = os.uname().machine
    except (OSError, subprocess.SubprocessError):
        return None
    return (found.group(1).upper(), arch) if found and arch else None


HOST_IDENTITY_FN = read_host_identity   # tests replace this; production never reads it from the environment or a file
_PROFILE_MEMO = []


def reset_floor_profile():
    del _PROFILE_MEMO[:]


def _valid_profile(profile):
    try:
        floors = profile['floors_gib']
        return (isinstance(floors, dict) and isinstance(profile.get('launchers', {}), dict)
                and all(name in WORKLOAD_CLASSES and name != MAINTENANCE_CLASS and type(gib) is int
                        and EMERGENCY_BELOW // GIB <= gib < LOW_BELOW // GIB
                        and gib >= EMERGENCY_BELOW // GIB + FLOOR_MIN_HEADROOM_GIB + WORKLOAD_CLASSES[name]['disk_gib']
                        for name, gib in floors.items()))
    except (KeyError, TypeError):
        return False


def host_floor_profile():
    """The reviewed floor profile of THIS host, or None (the universal floor). Memoised per process; reads the identity once."""
    if not _PROFILE_MEMO:
        try:
            identity = HOST_IDENTITY_FN()
            profile = FLOOR_PROFILES.get(tuple(identity)) if identity else None
        except Exception:
            profile = None
        _PROFILE_MEMO.append(profile if profile is not None and _valid_profile(profile) else None)
    return _PROFILE_MEMO[0]


def profile_floor_bytes(name):
    """The reduced floor (bytes) this host's profile gives class `name`, or None."""
    if not isinstance(name, str) or not any(isinstance(table, dict) and name in (table.get('floors_gib') or {}) for table in FLOOR_PROFILES.values()):
        return None   # a class no profile lists never costs a host-identity read
    profile = host_floor_profile()
    gib = profile['floors_gib'].get(name) if profile else None
    return gib * GIB if gib else None


def floor_proof(name, argv):
    """None when `argv` proves the job is class `name`, else why not. Executes nothing; reads one pinned script for a launcher."""
    inner = _maintenance_inner_argv(argv)
    if not inner:
        return 'no command to classify'
    if name == 'python-gate':
        try:
            from importlib.util import module_from_spec, spec_from_file_location
            spec = spec_from_file_location('classify_step_floor', Path(__file__).resolve().with_name('classify-step.py'))
            module = module_from_spec(spec)
            spec.loader.exec_module(module)
            verdict = module.classify(list(inner), trust_file=os.devnull)
        except Exception as exc:
            return 'the step classifier is unavailable (%s)' % exc.__class__.__name__
        return None if verdict.get('class') == 'python-gate' else 'the command is not a whole-suite python-gate shape'
    if name == 'chrome-bench-isolated':
        pins = (host_floor_profile() or {}).get('launchers', {}).get(name) or {}
        if os.path.basename(inner[0]) not in CHROME_BENCH_INTERPRETERS or len(inner) < 2 or not os.path.isabs(inner[1]):
            return 'argv must be an interpreter (%s) followed by an absolute pinned launcher script' % ', '.join(CHROME_BENCH_INTERPRETERS)
        try:
            digest = _file_sha256(inner[1])
        except (OSError, ValueError) as exc:
            return 'the launcher script cannot be read (%s)' % exc.__class__.__name__
        if not any(hmac.compare_digest(digest, pinned) for pinned in pins):
            return 'the launcher script sha256 %s is not pinned in the host floor profile' % digest
        return None
    return 'no proof is defined for class %s' % name


def record_floor(record):
    """The disk floor in bytes for one reservation, queue entry or declaration: the profile's floor only when the record carries a
    floor_proof naming its own class and this host's profile lists it, else HEAVY_FLOOR. A record that has no floor_proof (every record
    written before revision 20, and every record on a host without a profile) never reaches the host identity check."""
    if isinstance(record, dict) and record.get('floor_proof') and record.get('floor_proof') == record.get('class'):
        floor = profile_floor_bytes(record['floor_proof'])
        if floor is not None and EMERGENCY_BELOW <= floor < HEAVY_FLOOR:
            return floor
    return HEAVY_FLOOR


def effective_floor(candidate, holders):
    """The floor a candidate must leave free: the largest floor among itself and every live, granted or claimed holder, so a lane
    admitted on the full floor never has its margin eaten by a reduced-floor neighbour."""
    return max([record_floor(candidate)] + [record_floor(holder) for holder in holders])


def lanes_for(tier_name, latch, candidate):
    """heavy_lane_cap, plus LOW_TIER_LANES in the low tier for a candidate whose floor is proven below HEAVY_FLOOR (never when latched)."""
    lanes = heavy_lane_cap(tier_name, latch)
    if lanes == 0 and not latch and tier_name == 'low' and record_floor(candidate) < HEAVY_FLOOR:
        return LOW_TIER_LANES
    return lanes


def floor_text(floor):
    return '%d GiB' % (floor // GIB)
# Concurrent heavy lanes per tier. Lane 1 is admitted by the disk rules alone; lanes 2 and up also need the resource budget to
# pass (see _budget_allows), so a tier's number is a ceiling, not a promise.
HEAVY_LANES = {'emergency': 0, 'low': 0, 'stable': 2, 'wide': 2}
# A third lane is a separate reviewed change (SPE-160): THIRD_LANE_ENABLED is flipped in its own PR. It is on as a monitored,
# reversible pilot on the owner's instruction of 2026-11-16 (ADR 0017 revision 7), not on a trial PASS; reverting that PR is the
# rollback. LANE_CEILING is the most that flag, or any edit of HEAVY_LANES, can ever yield.
LANE_CEILING = 3
THIRD_LANE_ENABLED = True
# The tiers whose cap gains the third lane while THIRD_LANE_ENABLED (ADR 0017 revision 12: the stable tier joined the wide tier).
# HEAVY_LANES stays the two-lane base so that flag remains the one-line kill switch for lane 3 in every tier. In the stable tier
# (free below 200 GiB) THIRD_LANE_MARGIN still needs free - reserved - request >= HEAVY_FLOOR + 60 GiB, so lane 3 opens there only
# while reservations plus the request total at most free - 160 GiB (30 GiB at 190 GiB free).
THIRD_LANE_TIERS = ('stable', 'wide')
# Class-aware third lane (SPE-160, shadow only): the classes a third lane could admit, each at the least it needs. light holds no
# memory or cpu slots; build-crate is granted its class min_jobs. This only feeds the trial report; it does not decide admission.
# With THIRD_LANE_ENABLED the resource budget alone gates a third lane, whatever its class.
THIRD_LANE_CLASSES = ('light', 'build-crate')
# A fourth lane (SPE-176, ADR 0017 revision 8) shipped OFF; ADR 0017 revision 14 enabled it as a monitored pilot by a separate reviewed
# one-line PR flipping this constant, and reverting that PR is the rollback: there is deliberately no flag file, environment switch or kill file, because a
# file or variable an agent can write is a forgeable cap. It needs THIRD_LANE_ENABLED too and adds one wide-tier lane, never above
# FOUR_LANE_CEILING. LANE_CEILING stays 3 for the three-lane mode.
FOURTH_LANE_ENABLED = True
FOUR_LANE_CEILING = 4
# Lane 4 also needs this much free space left once every reservation and the request are counted (still the wide tier).
FOURTH_LANE_MARGIN = 200 * 1024 ** 3
# Lane 3 (SPE-176, ADR 0017 revision 11) also needs this much beyond the heavy floor left once every reservation and the request are
# counted: the same floor-plus-60-GiB the trial criteria already demand of an overlap (TRIAL_CRITERIA['free_margin_bytes']).
THIRD_LANE_MARGIN = 60 * 1024 ** 3
# Queue entries carry this extra field when the enqueuing code knows the four-lane rules. It is not part of the grant object, the
# fingerprint or RUNNER_PROTOCOL: an older caller simply lacks it and is never given lane 3 or 4 while the mode is on.
LANE_PROTOCOL = 4


def heavy_lane_cap(tier, latch=False):
    """Heavy lanes allowed at `tier`: 0 while latched or below stable, else HEAVY_LANES[tier], plus one for the wide tier once the
    third lane is enabled (a tier in THIRD_LANE_TIERS), and one more in the wide tier with the fourth, never above LANE_CEILING (FOUR_LANE_CEILING in four-lane mode). The one place a lane count is decided."""
    if latch:
        return 0
    lanes = HEAVY_LANES.get(tier, 0)
    if lanes and THIRD_LANE_ENABLED and tier in THIRD_LANE_TIERS:
        lanes += 1
        if FOURTH_LANE_ENABLED and tier == 'wide':
            lanes += 1
    return min(lanes, FOUR_LANE_CEILING if _four_lane_mode() else LANE_CEILING)


def _four_lane_mode():
    return bool(THIRD_LANE_ENABLED and FOURTH_LANE_ENABLED)


def _stamped(entry):
    """True when the queue entry was written by code that knows the four-lane rules. Missing or malformed counts as unstamped."""
    value = entry.get('lane_protocol') if isinstance(entry, dict) else None
    return type(value) is int and value >= LANE_PROTOCOL


class ReservationError(Exception):
    """A reservation or its owning process cannot be verified."""


PS_ENV = {'LC_ALL': 'C', 'PATH': '/bin:/usr/bin'}


def _ps(args, pid_text):
    try:
        return subprocess.run(['/bin/ps'] + args, capture_output=True, text=True, timeout=5,
                              stdin=subprocess.DEVNULL, env=PS_ENV)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReservationError('cannot inspect process %s: %s' % (pid_text, exc))


def process_token(pid):
    """Start-time token of a process, None when it is gone.

    pid plus start time identifies one process; a reused pid has a new token. An exited-but-unreaped (zombie) process
    still has a token: whether its lane is free is decided from the whole workload by holder_status, never from the
    wrapper alone.
    """
    done = _ps(['-o', 'lstart=', '-p', str(pid)], str(pid))
    token = done.stdout.strip()
    if done.returncode == 0 and token:
        return token
    if done.returncode == 1 and not token:
        return None
    raise ReservationError('cannot inspect process %d: ps exit %d' % (pid, done.returncode))


def waiter_token(pid, tz='UTC'):
    """Start-time token of a queue waiter: the same ps call as process_token but rendered in UTC (second precision), so a timezone or
    DST change while the waiter lives cannot make a live process look replaced. Used only for the queue `waiter` field; holder
    reservations keep process_token's local-time format. None when the process is gone."""
    try:
        done = subprocess.run(['/bin/ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True, timeout=5,
                              stdin=subprocess.DEVNULL, env=dict(PS_ENV, TZ=tz))
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReservationError('cannot inspect process %d: %s' % (pid, exc))
    token = done.stdout.strip()
    if done.returncode == 0 and token:
        return token
    if done.returncode == 1 and not token:
        return None
    raise ReservationError('cannot inspect process %d: ps exit %d' % (pid, done.returncode))


def process_table():
    """{pid: (ppid, pgid, stat, start token)} for every process; raises ReservationError when it cannot be read.

    Only these fields are read, never a command line. An unparseable line fails the whole read (fail closed).
    """
    done = _ps(['-axo', 'pid=,ppid=,pgid=,stat=,lstart='], 'table')
    if done.returncode != 0:
        raise ReservationError('cannot read the process table: ps exit %d' % done.returncode)
    table = {}
    for line in done.stdout.splitlines():
        if not line.strip():
            continue
        fields = line.split(None, 4)
        if len(fields) < 5 or not all(f.isdigit() for f in fields[:3]):
            raise ReservationError('cannot parse the process table')
        table[int(fields[0])] = (int(fields[1]), int(fields[2]), fields[3], fields[4].strip())
    if not table:
        raise ReservationError('the process table is empty')
    return table


# Workload identity (SPE-111). A wrapper that exited (even one nobody reaped) says nothing about the work it started, which
# can outlive it through setsid, a double fork or plain reparenting. The reservation therefore also records the wrapper's
# process group (when it led one) and a bounded set of descendant pid + start-token pairs, refreshed whenever the holder is
# inspected while its wrapper is alive. A lane is freed only when none of those identities is running any more.
MAX_WORKLOAD_MEMBERS = 256
WITNESSES_REQUIRED = 1  # inspections of the running wrapper, after the capture, needed before an exit can be certified
NOT_WITNESSED = 'workload-not-witnessed'  # holder_status reason prefix: the wrapper is gone and was never inspected running (the stall monitor reads it)
# SPE-591: a never-witnessed holder (wrapper gone before any inspection, nothing recorded still running) cannot be certified dead
# by the process table, but it cannot hold its lane forever either: once it is this long past its own time limit it is reaped.
# Residual risk: detached work that escaped the recorded process tree and still runs this long past its limit is invisible here.
UNWITNESSED_REAP_GRACE_S = 4 * 3600
MAX_PID = 2 ** 31


def _running(table, pid, token):
    entry = table.get(pid)
    return entry is not None and entry[3] == token and not entry[2].startswith('Z')


def capture_workload(pid, token, table_fn=None):
    """Identity snapshot of a holder, taken while it is alive; `observed` is False when the table cannot be read."""
    try:
        table = (table_fn or process_table)()
    except ReservationError:
        return {'pgid': None, 'leader': False, 'members': [], 'observed': False, 'truncated': False, 'refreshes': 0}
    entry = table.get(pid)
    pgid = entry[1] if entry is not None and entry[3] == token else None
    workload = {'pgid': pgid, 'leader': pgid == pid, 'members': [], 'observed': True, 'truncated': False, 'refreshes': 0}
    return _grown(workload, pid, token, table, wrapper_alive=entry is not None and entry[3] == token)[0]


def merge_workload(old, new):
    """Fold a stored workload (same wrapper pid and token) into a fresh capture of the same wrapper, so a re-reserve cannot
    forget a member that was reparented since. Old members are kept only if they are still in `new` or the caller already
    filtered them as running; the group and witness history is kept."""
    if old is None:
        return new
    members = {(m['pid'], m['token']): m for m in old['members'] + new['members']}
    kept = sorted(members.values(), key=lambda m: m['pid'])
    return dict(new, members=kept[:MAX_WORKLOAD_MEMBERS], truncated=old['truncated'] or new['truncated'] or len(kept) > MAX_WORKLOAD_MEMBERS,
                pgid=old['pgid'] if old['pgid'] is not None else new['pgid'], leader=old['leader'] or new['leader'],
                observed=old['observed'] or new['observed'], refreshes=max(old.get('refreshes', 0), new.get('refreshes', 0)))


def wrapper_is_zombie(pid, token, table_fn=None):
    """True when pid is the process with this start token and has exited without being reaped. Unreadable table: False
    (the caller's own checks and capture_workload's `observed` flag cover it)."""
    try:
        entry = (table_fn or process_table)().get(pid)
    except ReservationError:
        return False
    return entry is not None and entry[3] == token and entry[2].startswith('Z')


def _grown(workload, pid, token, table, wrapper_alive):
    """(workload with its running members refreshed, set of running member pids). Dead members are dropped."""
    children = {}
    for other, (ppid, _, _, _) in table.items():
        children.setdefault(ppid, []).append(other)
    running = {m['pid']: m['token'] for m in workload['members'] if m['pid'] != pid and _running(table, m['pid'], m['token'])}
    if workload['leader'] and workload['pgid'] is not None:
        leader = table.get(workload['pgid'])
        # Group members count only while the group's leader pid is still the recorded wrapper (or already gone): a
        # different process holding that pid is a reused pid, not our group.
        if leader is None or leader[3] == token:
            for other, (_, group, stat_, start) in table.items():
                if group == workload['pgid'] and other != pid and not stat_.startswith('Z'):
                    running[other] = start
    queue = list(running) + ([pid] if wrapper_alive else [])
    seen = set(queue)
    while queue:
        for child in children.get(queue.pop(), []):
            entry = table[child]
            if child not in seen and child != 1 and not entry[2].startswith('Z'):
                seen.add(child)
                running[child] = entry[3]
                queue.append(child)
    running.pop(pid, None)
    truncated = workload['truncated'] or len(running) > MAX_WORKLOAD_MEMBERS
    kept = sorted(running.items())[:MAX_WORKLOAD_MEMBERS]
    grown = dict(workload, members=[{'pid': p, 'token': t} for p, t in kept], truncated=truncated)
    return grown, set(running)


class HolderStatus:
    """state is alive, unresolved or exited. evidence explains an exit; reason explains an unresolved state."""
    __slots__ = ('state', 'evidence', 'reason', 'workload', 'failed')

    def __init__(self, state, evidence='', reason='', workload=None, failed=False):
        self.state, self.evidence, self.reason, self.workload, self.failed = state, evidence, reason, workload, failed


def holder_status(pid, token, workload, token_fn=None, table_fn=None):
    """Classify one lane holder from its wrapper identity and its recorded workload.

    alive: the wrapper is the same running process. unresolved: the lane must be kept and the reason is reported, because
    either the holder or the process table could not be inspected, or the wrapper is gone (reaped, a zombie or its pid
    reused) while a recorded workload process still runs, or the workload was never fully recorded. exited: the wrapper is
    gone and every recorded identity (descendants, and the wrapper's own process group when it led one) is gone. A reused
    pid is compared by start token, so it never counts as the wrapper nor as a member. A record without a workload
    (written before SPE-111) is judged by its wrapper alone.
    """
    try:
        current = (token_fn or process_token)(pid)
    except ReservationError as exc:
        return HolderStatus('unresolved', reason='holder-uninspectable: %s' % exc, workload=workload, failed=True)
    same = current is not None and current == token
    gone = 'pid-reused' if current is not None and not same else 'holder-exited'
    if workload is None:
        return HolderStatus('alive', workload=None) if same else HolderStatus('exited', evidence=gone)
    try:
        table = (table_fn or process_table)()
    except ReservationError as exc:
        return HolderStatus('unresolved', reason='process-table-unreadable: %s' % exc, workload=workload, failed=True)
    entry = table.get(pid)
    zombie = same and entry is not None and entry[3] == token and entry[2].startswith('Z')
    if same and not zombie:
        grown = _grown(workload, pid, token, table, wrapper_alive=True)[0]
        # A witness: the wrapper was inspected while running, after the capture. Capped so a steady holder stops writing.
        grown['observed'], grown['refreshes'] = True, min(workload.get('refreshes', 0) + 1, WITNESSES_REQUIRED + 1)
        return HolderStatus('alive', workload=grown)
    grown, running = _grown(workload, pid, token, table, wrapper_alive=False)
    if running:
        return HolderStatus('unresolved', reason='workload-outlives-wrapper: wrapper pid %d is %s but %d recorded process(es) '
                            'still run (%s)' % (pid, 'an unreaped zombie' if zombie else 'gone', len(running),
                                                ', '.join(str(p) for p in sorted(running)[:8])), workload=grown)
    if grown['truncated']:
        return HolderStatus('unresolved', reason='workload-not-fully-recorded: more than %d descendants were seen, so an '
                            'empty remainder cannot prove the workload ended' % MAX_WORKLOAD_MEMBERS, workload=grown)
    if workload.get('refreshes', 0) < WITNESSES_REQUIRED:
        return HolderStatus('unresolved', reason=NOT_WITNESSED + ': the wrapper ended before any inspection saw it '
                            'running, so detached work cannot be ruled out; release it explicitly once the job is over',
                            workload=grown)
    return HolderStatus('exited', evidence=gone, workload=grown)


def process_owner(pid):
    """Owning uid of a live process, None when it is gone."""
    try:
        done = subprocess.run(['/bin/ps', '-o', 'uid=', '-p', str(pid)], capture_output=True, text=True,
                              timeout=5, stdin=subprocess.DEVNULL, env={'LC_ALL': 'C', 'PATH': '/bin:/usr/bin'})
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReservationError('cannot inspect process %d: %s' % (pid, exc))
    value = done.stdout.strip()
    if done.returncode == 0 and value.isdigit():
        return int(value)
    if done.returncode == 1 and not value:
        return None
    raise ReservationError('cannot inspect process %d: ps exit %d' % (pid, done.returncode))


# ---------------------------------------------------------------------------------------------------------------------
# Declared workload classes and estimates (SPE-150 PR3). These fields are validated, stored and shown, and no admission
# decision (lane cap, byte floor, grant order) reads them. Only the resource budget (lanes 2 and up) and the banded job
# caps exported to a Cargo job's environment (GRANT_ENV) read them. A job declares what it expects to need; an estimate can be
# raised by the caller but never lowered below the class default.
#
# THE NUMBERS BELOW ARE CONSERVATIVE ESTIMATES. They may be lowered only by a reviewed constants change
# backed by evidence from `disk-admission.py measurements`, never by a caller and never in passing. Revision 4 of ADR 0017
# recalibrated build-workspace and container-suite to measured solo peaks x ~1.6-2.0; build-crate (already 1.37x its
# measured peak) and build-cold-isolated (fewer than MIN_SOLO_RUNS qualifying runs) were left unchanged.
# mem = mem_base_mib + mem_per_job_mib * jobs; jobs/min_jobs are the default and the lowest degraded parallelism
# (min_jobs is read by the budget's AMBER and RED grants only); disk_gib is the default for
# --bytes; excl names what two jobs of the class must not share ('target' = the Cargo target directory, 'docker' = the
# Docker daemon). A class with no entry values (light, remote) has no defaults. No class means the legacy meaning: the
# whole budget and all cores, recorded as nothing.
WORKLOAD_CLASSES = {
    'light': {},
    'remote': {},
    'build-crate': {'mem_base_mib': 2048, 'mem_per_job_mib': 1024, 'jobs': 4, 'min_jobs': 2, 'disk_gib': 10, 'excl': 'target'},
    'build-workspace': {'mem_base_mib': 2048, 'mem_per_job_mib': 768, 'jobs': 8, 'min_jobs': 4, 'disk_gib': 40, 'excl': 'target'},
    'build-cold-isolated': {'mem_base_mib': 4096, 'mem_per_job_mib': 1536, 'jobs': 8, 'min_jobs': 4, 'disk_gib': 60,
                            'excl': 'target'},
    'container-suite': {'mem_base_mib': 4096, 'mem_per_job_mib': 0, 'jobs': 4, 'min_jobs': 2, 'disk_gib': 20, 'excl': 'docker'},
    # SPE-216 / ADR 0017 revision 18: a whole-suite pure-Python test or type gate. mem = 1024 + 512 x 2 = 2 GiB (2147 MB / measured peak 473 MB RSS
    # = 4.5x); disk 4 GiB (4295 MB / measured 1.0 GB = 4.3x); jobs 2 (measured 1.09 cores peak). `excl` None: no Cargo-target or Docker key, so it
    # never excludes a cargo job (it still takes a normal heavy lane, the byte floor and the resource budget). Not in GRANT_ENV
    # (no Cargo/libtest cap to export) and not in THIRD_LANE_CLASSES (a third lane stays build-crate/light only).
    'python-gate': {'mem_base_mib': 1024, 'mem_per_job_mib': 512, 'jobs': 2, 'min_jobs': 1, 'disk_gib': 4, 'excl': None},
    # ADR 0017 revision 20: ONE isolated Chrome profile driven by a pinned launcher (the CIB touch A/B). mem = 2048 + 512 x 2 = 3 GiB, 2 cpu slots;
    # disk 2 GiB (a fresh headless profile measured 2.8 MiB, one extension-loaded profile is under 1 GiB: 2x). `excl` None: it takes no Cargo or
    # Docker key. Its reduced floor exists only through the host profile (FLOOR_PROFILES); on any other host it is charged HEAVY_FLOOR.
    'chrome-bench-isolated': {'mem_base_mib': 2048, 'mem_per_job_mib': 512, 'jobs': 2, 'min_jobs': 1, 'disk_gib': 2, 'excl': None},
    # SPE-217 / ADR 0017 revision 17: an allowlisted job that only FREES space (see MAINTENANCE_ALLOWLIST). It declares --bytes 1 (every
    # `bytes > 0` check, and older checkouts reading the entry, stay valid), takes no heavy lane and is exempt from the byte floor.
    'maintenance': {'mem_base_mib': 512, 'mem_per_job_mib': 0, 'jobs': 1, 'min_jobs': 1, 'disk_gib': 0, 'excl': 'allowlist'},
}
CLASS_RE = re.compile(r'[a-z][a-z0-9-]{0,31}')
MAX_MEM_BYTES = 2 ** 44      # 16 TiB: far above any real host, small enough to reject absurd or hostile values
MAX_CPU_SLOTS = 1024
MAX_EXCL_KEYS = 8
MAX_EXCL_KEY_LEN = 512
WORKLOAD_FIELDS = ('class', 'mem_bytes', 'cpu_slots', 'test_threads', 'excl_keys', 'created', 'owner', 'floor_proof', 'ext_target', 'ext_uuid')
DECLARED_FIELDS = ('class', 'mem_bytes', 'cpu_slots', 'test_threads')   # compared at claim; the rest is provenance
MIB = 1024 ** 2


CARGO_KEY = 'cargo-target:'
MAX_CONFIG_DEPTH = 64


def _argv_target_dir(argv):
    """The last `--target-dir X` / `--target-dir=X` cargo itself would parse: only after the first token named cargo and before a `--`
    (what follows `--` belongs to the test binary). None when the job is not a cargo command or names no target dir."""
    tokens = list(argv or [])
    start = next((i for i, token in enumerate(tokens) if isinstance(token, str) and os.path.basename(token) == 'cargo'), None)
    if start is None:
        return None
    found = None
    rest = tokens[start + 1:]
    for i, token in enumerate(rest):
        if token == '--':
            break
        if token == '--target-dir' and i + 1 < len(rest):
            found = rest[i + 1]
        elif isinstance(token, str) and token.startswith('--target-dir='):
            found = token[len('--target-dir='):]
    return found if isinstance(found, str) and found and '\0' not in found else None


def _config_target_dir(path):
    """`build.target-dir` from one Cargo config file, or None. Follows a symlink as cargo does (dotfile managers link it); a FIFO,
    device or unparseable file counts as absent."""
    try:
        import tomllib
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            build = tomllib.loads(handle.read(65536).decode()).get('build', {})
            configured = build.get('target-dir') if isinstance(build, dict) else None
    except Exception:
        return None
    return configured if isinstance(configured, str) and configured and '\0' not in configured else None


def _cargo_config_files(cwd, cargo_home):
    """Config files in cargo's merge order, highest precedence first: `.cargo/config` (legacy, which cargo prefers when both exist) or
    `.cargo/config.toml` in cwd and each ancestor up to /, then $CARGO_HOME's."""
    dirs, directory = [], cwd
    for _ in range(MAX_CONFIG_DEPTH):
        dirs.append(os.path.join(directory, '.cargo'))
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        directory = parent
    if cargo_home not in dirs:
        dirs.append(cargo_home)
    out = []
    for dot_cargo in dirs:
        path = next((p for p in (os.path.join(dot_cargo, n) for n in ('config', 'config.toml')) if os.path.isfile(p)), None)
        if path:
            out.append(path)
    return out


def _cargo_target_dir(env, home, cwd, argv=None):
    """The Cargo target directory this job would use, resolved exactly in cargo's own order: `--target-dir` in the job's argv, then
    CARGO_TARGET_DIR, then CARGO_BUILD_TARGET_DIR (the environment form of build.target-dir, which overrides every config file), then
    build.target-dir from the nearest config file (cwd upward, then $CARGO_HOME, default <home>/.cargo), else <cwd>/target. A relative
    CLI or environment value is relative to cwd; a relative config value to the directory holding that config's `.cargo` directory.
    The result is realpath-canonical (symlinks, /tmp vs /private/tmp, `..`, trailing slashes). Reads small files; executes nothing."""
    def absolute(value, base):
        return os.path.realpath(value if os.path.isabs(value) else os.path.join(base, value))

    cwd = os.path.abspath(cwd)
    value = _argv_target_dir(argv)
    if value:
        return absolute(value, cwd)
    for name in ('CARGO_TARGET_DIR', 'CARGO_BUILD_TARGET_DIR'):
        value = env.get(name)
        if isinstance(value, str) and value and '\0' not in value:
            return absolute(value, cwd)
    cargo_home = env.get('CARGO_HOME')
    cargo_home = absolute(cargo_home, cwd) if isinstance(cargo_home, str) and cargo_home and '\0' not in cargo_home else \
        os.path.join(str(home), '.cargo')
    for path in _cargo_config_files(cwd, cargo_home):
        configured = _config_target_dir(path)
        if configured:
            return absolute(configured, os.path.dirname(os.path.dirname(path)))
    return absolute('target', cwd)


def _fold_path(path):
    """Comparison form of a path that does not exist: NFC, and case-folded on macOS, whose default volumes are case-insensitive. Folding
    can only make two keys compare equal, never unequal, which is the fail-safe direction for an exclusion key."""
    path = unicodedata.normalize('NFC', path)
    return path.casefold() if sys.platform == 'darwin' else path


def excl_identity(key):
    """Comparison tokens of one exclusion key, computed at decision time: a sorted list; two keys clash when their lists share any token
    (excl_keys_clash). Every key keeps its raw string as a token, so a clash the old string comparison saw is never lost. A cargo-target
    key adds its folded realpath (NFC, case-folded on macOS) and, when the directory exists, its (st_dev, st_ino) after following
    symlinks. Several tokens instead of one form keep the comparison stable when the directory is created or removed between two stats
    (a cargo build making its target, a cargo clean): the folded realpath matches either way. So the comparison can only add clashes
    relative to string equality, never remove one.

    Known limit: os.stat and realpath run under the admission lock; a hung network mount under a target path would stall the pass. Cargo
    target directories are local in this environment."""
    tokens = {key}
    if isinstance(key, str) and key.startswith(CARGO_KEY):
        path = key[len(CARGO_KEY):]
        try:
            tokens.add(CARGO_KEY + _fold_path(os.path.realpath(path)))
        except (OSError, ValueError):
            pass
        try:
            info = os.stat(path)
            tokens.add('cargo-target-inode:%d:%d' % (info.st_dev, info.st_ino))
        except (OSError, ValueError):
            pass
    return sorted(tokens)


def excl_keys_clash(a, b):
    """True when exclusion keys `a` and `b` name the same thing (they share an excl_identity token)."""
    return bool(set(excl_identity(a)) & set(excl_identity(b)))


# ---------------------------------------------------------------------------------------------------------------------
# Maintenance class (SPE-217, ADR 0017 revision 17). A floor-blocked head freezes the whole FIFO queue, and the only job that can
# unfreeze it (reclaiming space) would wait behind it. A `maintenance` job may therefore be granted without a lane or the byte floor,
# but only when it is exactly one of the entries below: this exact argv, whose script still has the pinned sha256, before its
# deadline, on the one exclusion key fixed here (never derived from cwd or Cargo configuration). Each new entry is its own reviewed PR
# with owner authorization; reverting that PR is the rollback. The script lives in this checkout, so the pin is exact for the runner
# that reads it.
MAINTENANCE_CLASS = 'maintenance'
MAINTENANCE_WAIT_S = 2 * 3600       # the longest an ordinary same-key entry can be held back by one waiting maintenance entry
_MAINTENANCE_DIR = Path(__file__).resolve().parent / 'maintenance'
MAINTENANCE_ALLOWLIST = {
    # STANDING entry (SPE-217, founder-approved 2026-12-10) for exactly one class: the regenerable shared-target debug/incremental cache.
    # scripts/disk-lifecycle.py submits it under cooldowns when free space is low; the script itself refuses while any build can use it.
    # Nothing broader is inherited from this entry. Bounded re-review: it lapses at not_after (90 days) unless a reviewed PR renews it.
    'reclaim-shared-incremental': {
        'argv': ['/usr/bin/python3', '-I', str(_MAINTENANCE_DIR / 'reclaim-shared-incremental.py')],
        'sha256': '9a61eb02e4792bca3d7d1ffaab38db350dc0547bbe3d36f11f3f4c29742c8e32',
        'target': '.cargo/shared-target',          # relative to the account home
        'not_after': '2027-03-10T00:00:00Z',
        'max_ttl_s': 3600,
    },
    # One-shot, founder-authorized bounded reclaim of shared-target debug/deps: first Option A (HORO-2679 comment 32228), then the 2026-12-11 P0
    # directive (100 GiB), the 2026-12-14 approval (77 GiB), the 2026-12-24 owner directive (40 GiB), now FOUNDER-20270102-NIGHT-ARE-01 (40 GiB total, new cumulative ledger). Not a recurring policy: it ends with the
    # deadline. The script pins the sha256 of the cargo-deps-reclaim.py it runs, so this one pin covers both files.
    'reclaim-shared-deps': {
        'argv': ['/usr/bin/python3', '-I', str(_MAINTENANCE_DIR / 'reclaim-shared-deps.py')],
        'sha256': 'cdfe8e03fa1fe9688287fa5a25228080fa61c83189b5d843477e7b98161e945e',
        'target': '.cargo/shared-target',
        'not_after': '2027-01-05T00:00:00Z',
        'max_ttl_s': 3600,
    },
}
# scripts/heavy-run starts every job as `/bin/sh -c 'touch "$1" && shift && exec "$@"' heavy-run <proof> JOB...`, which execs JOB
# itself: that exact shape, with a proof file named `started`, is accepted around an allowlisted argv.
HEAVY_RUN_PROOF_PREFIX = ('/bin/sh', '-c', 'touch "$1" && shift && exec "$@"', 'heavy-run')


def _maintenance_inner_argv(argv):
    argv = list(argv or [])
    if (len(argv) > 5 and tuple(argv[:4]) == HEAVY_RUN_PROOF_PREFIX and isinstance(argv[4], str) and os.path.isabs(argv[4])
            and os.path.basename(argv[4]) == 'started'):
        return argv[5:]
    return argv


def _file_sha256(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('not a regular file')
        data = handle.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError('too large')
    return hashlib.sha256(data).hexdigest()


def maintenance_match(argv, now=None):
    """(id, spec, None) when `argv` is exactly an allowlisted maintenance job whose script hash matches and whose deadline has not
    passed, else (None, None, reason). Reads the script (a few KiB); executes nothing."""
    inner = _maintenance_inner_argv(argv)
    for ident, spec in MAINTENANCE_ALLOWLIST.items():
        if inner != spec['argv']:
            continue
        try:
            digest = _file_sha256(spec['argv'][-1])
        except (OSError, ValueError) as exc:
            return None, None, 'the %s script cannot be read (%s)' % (ident, exc.__class__.__name__)
        if not hmac.compare_digest(digest, spec['sha256']):
            return None, None, 'the %s script does not match its pinned sha256' % ident
        if (now or datetime.now(timezone.utc)) >= _parse_time(spec['not_after']):
            return None, None, 'the %s allowlist entry ended at %s' % (ident, spec['not_after'])
        return ident, spec, None
    return None, None, 'the command is not on the maintenance allowlist'


def maintenance_key(spec, home=None):
    """The exclusion key the allowlist entry fixes: the Cargo target it reclaims inside, under the account home."""
    return CARGO_KEY + os.path.realpath(os.path.join(str(home if home is not None else account_home()), spec['target']))


def _is_maintenance(record):
    return isinstance(record, dict) and record.get('class') == MAINTENANCE_CLASS


# SPE-615 / ADR 0017 revision 22, the Normal tier (founder decision FOUNDER-20270102-NCC-FOUR-TIER-01). A whole-suite pure-Python gate
# (python-gate) is small, has no exclusion key and is not a scarce heavy resource, so it no longer occupies a heavy lane: it has its own
# cap of NORMAL_CAP, and it still needs the byte floor, the tier latch and the one host resource budget. A waiting heavy head never
# blocks it and it never takes the bytes the head needs. Reverting NORMAL_TIER_ENABLED (one line, its own PR) restores the old rules:
# there is deliberately no flag file or environment switch, because a file an agent can write is a forgeable cap.
NORMAL_TIER_ENABLED = True
NORMAL_CLASSES = ('python-gate',)
NORMAL_CAP = 12


def _is_normal(record):
    return bool(NORMAL_TIER_ENABLED and isinstance(record, dict) and record.get('class') in NORMAL_CLASSES)


def _normal_refusal(budget, in_use):
    """Why the host resource budget refuses one more Normal-tier job beside `in_use` running jobs of any tier, or None. Like heavy lane 1,
    the first job on an idle host needs only the disk rules; every later one needs a host sample that is ok and whose memory, cpu and
    band checks pass. The heavy lane cap does not apply, so `cap_reason` is ignored. Pure: no I/O."""
    if in_use == 0:
        return None
    if not budget:
        return 'budget: no host sample, so a normal job beside a running job is not admitted'
    if budget.get('status') != 'ok':
        return 'budget: unavailable (%s), so a normal job beside a running job is not admitted' % budget.get('reason')
    why = list(budget.get('resource_reasons') or [])
    if budget.get('band') not in ('GREEN', 'AMBER') and not any(r.startswith('band RED') for r in why):
        why.append('band %s: a normal job beside a running job needs GREEN or AMBER' % budget.get('band'))
    return 'budget: ' + '; '.join(why) if why else None


def _maintenance_entry_ok(entry, now):
    """True when a queue entry of class maintenance still names an allowlisted key before that entry's deadline. The argv is not
    stored (the claim re-verifies it); this keeps a forged entry from ever being granted."""
    keys = entry.get('excl_keys') or []
    return entry.get('bytes') == 1 and len(keys) == 1 and any(
        keys[0] == maintenance_key(spec) and now < _parse_time(spec['not_after']) for spec in MAINTENANCE_ALLOWLIST.values())


def _maintenance_clash(key_ids, record):
    """True when a live reservation or queue entry uses, or may use, the maintenance key. A record that declared no class is a legacy
    whole-budget job whose use of the target is unknown, so it counts as a clash."""
    if 'class' not in record:
        return True
    return bool({token for key in record.get('excl_keys') or [] for token in excl_identity(key)} & key_ids)


# Opt-in split accounting (CANDIDATE): a job whose Cargo target lives on a VERIFIED external volume is charged to the internal disk only its
# residual (rustc temp files, logs, caches), never less than EXTERNAL_RESIDUAL_FLOOR, and never discounted by a path alone. Everything
# downstream (floor, lane-3 and lane-4 margins, tier cap) still sees the reserved bytes, so it composes with the unchanged rules. The
# default is the legacy meaning: with external=None nothing below runs. Anything unknown, stale or mismatched is REFUSED; there is no fallback.
EXTERNAL_RESIDUAL_GIB = {'build-crate': 2, 'build-workspace': 6}
EXTERNAL_RESIDUAL_FLOOR = 1 * GIB
EXTERNAL_PROOF_MAX_AGE_S = 60
EXTERNAL_FLOOR = 100 * GIB
EXTERNAL_MAX_JOBS = 2


EXT_UUID_RE = re.compile(r'[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}')


def external_uuid_of(mount):
    """Stable volume UUID of `mount` via diskutil (read-only), or None. Tests replace this."""
    import plistlib
    import subprocess
    try:
        out = subprocess.run(['/usr/sbin/diskutil', 'info', '-plist', mount], capture_output=True, timeout=10, check=True).stdout
        value = plistlib.loads(out).get('VolumeUUID')
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return value if isinstance(value, str) and EXT_UUID_RE.fullmatch(value) else None


def external_dev_of(path):
    """st_dev of the nearest existing ancestor of `path` (the target need not exist yet), or None."""
    probe = path
    while probe and not os.path.lexists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            return None
        probe = parent
    try:
        return os.stat(probe).st_dev
    except OSError:
        return None


def _under(path, root):
    return path == root or path.startswith(root.rstrip('/') + '/')


def verify_external_target(proof, enrolment, job_target, now_ts, internal_dev, uuid_fn=None, dev_fn=None, label=None, free_fn=None, res_fn=None):
    """(external dict for external_residual, ext fields, None) or (None, None, why). The proof is checked against evidence read NOW, never
    against itself: the job's own resolved Cargo target must be the proof's target (a conflicting --target-dir, CARGO_TARGET_DIR or config
    value refuses), the target must lie under the enrolled mount, the mount's CURRENT volume UUID must equal the enrolled UUID, and the
    CURRENT device of the target's nearest existing ancestor must equal the enrolled mount's current device and differ from the internal one.
    Capacity and reservations are MEASURED here, never taken from the proof: free space from the volume now, and this job's own charge plus every
    other hold from the enrolled reservation directory, whose entry for `label` must bind exactly this target. The proof document contributes only
    its target, volume UUID and timestamp."""
    uuid_fn = uuid_fn or external_uuid_of
    dev_fn = dev_fn or external_dev_of
    if not isinstance(enrolment, dict) or not isinstance(enrolment.get('mount'), str) or not os.path.isabs(enrolment['mount']):
        return None, None, 'volume is not enrolled'
    uuid = enrolment.get('uuid')
    if not (isinstance(uuid, str) and EXT_UUID_RE.fullmatch(uuid)):
        return None, None, 'enrolment has no volume UUID'
    target = proof.get('target')
    if not (isinstance(target, str) and os.path.isabs(target)) or os.path.realpath(target) != target:
        return None, None, 'proof names no canonical absolute target'
    if job_target != target:
        return None, None, 'the job builds into %s, not the proven target' % job_target
    mount = os.path.realpath(enrolment['mount'])
    if not _under(target, mount) or target == mount:
        return None, None, 'target is not inside the enrolled volume'
    if proof.get('uuid') != uuid:
        return None, None, 'proof volume UUID differs from the enrolment'
    current_uuid = uuid_fn(mount)
    if current_uuid is None:
        return None, None, 'enrolled volume is not mounted (no current UUID)'
    if current_uuid.lower() != uuid.lower():
        return None, None, 'volume UUID changed since enrolment'
    mount_dev, target_dev = dev_fn(mount), dev_fn(target)
    if mount_dev is None or target_dev is None or mount_dev != target_dev:
        return None, None, 'target is not on the enrolled volume now'
    resdir = enrolment.get('reservations')
    if not (isinstance(resdir, str) and os.path.isabs(resdir)) or not _under(os.path.realpath(resdir), mount) or os.path.realpath(resdir) == mount:
        return None, None, 'enrolment names no reservation directory inside the volume'
    if not (isinstance(label, str) and LABEL_RE.fullmatch(label)):
        return None, None, 'no valid job label to bind the external reservation to'
    own, held_bytes, held_jobs, why = (res_fn or external_reservations_of)(os.path.realpath(resdir), label, target)
    if why:
        return None, None, why
    free = (free_fn or external_capacity_of)(target)
    if type(free) is not int or free < 0:
        return None, None, 'external free space could not be measured'
    external = dict(mounted=True, dev=target_dev, expect_dev=mount_dev, internal_dev=internal_dev, ts=proof.get('ts'),
                    free_bytes=free, charge_bytes=own, held_bytes=held_bytes, held_jobs=held_jobs)
    return external, {'ext_target': target, 'ext_uuid': uuid.upper()}, None


EXT_FILE_MAX_BYTES = 4096


def _no_repeated_keys(pairs):
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError('repeated key')
    return dict(pairs)


def read_small_json_file(path):
    """(object, None) from a small regular JSON file owned by this user, else (None, why). Every check is made on the OPENED descriptor, so the
    file that is validated is the file that is read: opened with O_NOFOLLOW (a symlink refuses) and O_NONBLOCK (a FIFO cannot hang the open),
    then fstat for regular-file status, owner and size, then at most EXT_FILE_MAX_BYTES + 1 bytes are read, so a file that grows or is swapped
    after the open cannot exceed the bound. A repeated JSON key refuses."""
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0))
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > EXT_FILE_MAX_BYTES:
            return None, 'must be a small regular file owned by this user'
        data = b''
        while len(data) <= EXT_FILE_MAX_BYTES:
            chunk = os.read(fd, EXT_FILE_MAX_BYTES + 1 - len(data))
            if not chunk:
                break
            data += chunk
        if len(data) > EXT_FILE_MAX_BYTES:
            return None, 'must be a small regular file owned by this user'
        record = json.loads(data.decode('utf-8'), object_pairs_hook=_no_repeated_keys)
    except (OSError, ValueError, RecursionError):
        return None, 'is unreadable or not unambiguous JSON'
    finally:
        if fd is not None:
            os.close(fd)
    return (record, None) if isinstance(record, dict) else (None, 'is not a JSON object')


def load_external_proof(path):
    """(proof dict, None) from `path` (see read_small_json_file), else (None, why)."""
    record, why = read_small_json_file(path)
    return (record, None) if why is None else (None, 'proof file ' + why)


def external_capacity_of(path):
    """Free bytes NOW on the volume holding `path` (its nearest existing ancestor), or None. The authoritative measurement; tests replace it."""
    probe = path
    while probe and not os.path.lexists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            return None
        probe = parent
    try:
        info = os.statvfs(probe)
    except OSError:
        return None
    return info.f_bavail * info.f_frsize


def external_reservations_of(resdir, label, target):
    """(own_charge_bytes, others_bytes, others_jobs, None) read NOW from the external reservation directory, else (None, 0, 0, why). This job's
    own reservation (`<label>.res`) must exist and name exactly this target; every other `.res` file is counted. Any unreadable, malformed or
    foreign-owned reservation refuses (fail closed), never counts as zero."""
    try:
        names = sorted(os.listdir(resdir))
    except OSError:
        return None, 0, 0, 'external reservation directory is unreadable'
    own, others_bytes, others_jobs = None, 0, 0
    for name in names:
        if not name.endswith('.res'):
            continue
        record, why = read_small_json_file(os.path.join(resdir, name))
        gib = record.get('gib') if record else None
        try:
            charge = math.ceil(gib * GIB) if type(gib) in (int, float) and math.isfinite(gib) and gib > 0 else None   # round UP: never under-count a hold
        except (OverflowError, ValueError):
            charge = None
        if why or charge is None or not isinstance(record.get('id'), str):
            return None, 0, 0, 'external reservation %s is not a readable reservation' % name
        if record['id'] + '.res' != name:
            return None, 0, 0, 'external reservation %s does not match its own id' % name
        if record['id'] == label:
            if record.get('target') != target:
                return None, 0, 0, 'the external reservation of %s binds another target' % label
            own = charge
        else:
            others_bytes += charge
            others_jobs += 1
    if own is None:
        return None, 0, 0, 'no external reservation exists for %s' % label
    return own, others_bytes, others_jobs, None


def external_residual(name, external, now_ts):
    """(residual_bytes, None) when `external` proves a usable external target for class `name`, else (None, why). Pure.
    external: {mounted, dev, expect_dev, internal_dev, free_bytes, ts, charge_bytes, held_bytes, held_jobs}."""
    if name not in EXTERNAL_RESIDUAL_GIB:
        return None, 'external target is not offered for class %s' % name
    if not isinstance(external, dict) or not external.get('mounted'):
        return None, 'external volume is not mounted'
    dev = external.get('dev')
    if type(dev) is not int or dev != external.get('expect_dev'):
        return None, 'external volume identity does not match its enrolment'
    if dev == external.get('internal_dev'):
        return None, 'external target is on the internal device'
    ts = external.get('ts')
    if (type(ts) not in (int, float) or not math.isfinite(ts) or type(now_ts) not in (int, float) or not math.isfinite(now_ts)
            or abs(now_ts - ts) > EXTERNAL_PROOF_MAX_AGE_S):
        return None, 'external volume proof is stale or not a finite time'
    free, charge = external.get('free_bytes'), external.get('charge_bytes')
    held, jobs = external.get('held_bytes'), external.get('held_jobs')
    if not all(type(v) is int and v >= 0 for v in (free, charge, held, jobs)) or charge <= 0:
        return None, 'external space is unknown'
    if jobs + 1 > EXTERNAL_MAX_JOBS:
        return None, 'external contention cap: %d of %d jobs' % (jobs, EXTERNAL_MAX_JOBS)
    if free - held - charge < EXTERNAL_FLOOR:
        return None, 'external floor: %.1f GiB free, %.1f held, %.1f requested' % (free / GIB, held / GIB, charge / GIB)
    return max(EXTERNAL_RESIDUAL_GIB[name] * GIB, EXTERNAL_RESIDUAL_FLOOR), None


def resolve_workload(name, mem_gib, cpus, nbytes, env=None, home=None, cwd=None, session_id=None, ticket=None, now=None, argv=None,
                     cargo_target=True, external=None):
    """(fields, error). fields is {} when nothing was declared (the legacy meaning), else the optional record fields.

    Unknown class names fail closed. --mem-gib, --cpus and --bytes may raise an estimate and never lower it below the class
    default. Nothing is executed and nothing outside the Cargo config files is read; `argv` (the job) is read only for `--target-dir`.
    """
    if name is None and mem_gib is None and cpus is None:
        return {}, None
    spec = None
    if name is not None:
        if not (isinstance(name, str) and name in WORKLOAD_CLASSES):
            return None, 'invalid-request: unknown workload class (known: %s)' % ', '.join(sorted(WORKLOAD_CLASSES))
        spec = WORKLOAD_CLASSES[name]
        if name == MAINTENANCE_CLASS and nbytes != 1:
            return None, 'invalid-request: a maintenance job declares --bytes 1'
    if mem_gib is not None and not (type(mem_gib) in (int, float) and 0 < mem_gib <= MAX_MEM_BYTES / GIB and mem_gib == mem_gib):
        return None, 'invalid-request: --mem-gib is out of range'
    if cpus is not None and not (type(cpus) is int and 0 < cpus <= MAX_CPU_SLOTS):
        return None, 'invalid-request: --cpus is out of range'
    default_mem = default_cpus = None
    if spec:
        default_cpus = spec['jobs']
        default_mem = (spec['mem_base_mib'] + spec['mem_per_job_mib'] * spec['jobs']) * MIB
        min_bytes = spec['disk_gib'] * GIB
        if external is not None:
            residual, why = external_residual(name, external, (now or datetime.now(timezone.utc)).timestamp())
            if why:
                return None, 'invalid-request: external target refused: ' + why
            min_bytes = residual
        if nbytes is not None and nbytes < min_bytes:
            return None, 'invalid-request: --bytes is below the %s default of %d GiB (an estimate can be raised, never lowered)' % (
                name, min_bytes // GIB if min_bytes >= GIB else 0)
    mem_bytes = int(mem_gib * GIB) if mem_gib is not None else None
    if default_mem is not None and mem_bytes is not None and mem_bytes < default_mem:
        return None, 'invalid-request: --mem-gib is below the %s default of %.2f GiB (an estimate can be raised, never lowered)' % (
            name, default_mem / GIB)
    if default_cpus is not None and cpus is not None and cpus < default_cpus:
        return None, 'invalid-request: --cpus is below the %s default of %d (an estimate can be raised, never lowered)' % (
            name, default_cpus)
    mem_bytes = mem_bytes if mem_bytes is not None else default_mem
    slots = cpus if cpus is not None else default_cpus
    fields = {}
    if name is not None:
        fields['class'] = name
    if mem_bytes is not None:
        fields['mem_bytes'] = mem_bytes
    if slots is not None:
        fields['cpu_slots'] = slots
        fields['test_threads'] = slots
    if spec:
        env = os.environ if env is None else env
        if spec['excl'] == 'allowlist':
            # The key comes from the allowlist entry, never from cwd, the environment or Cargo configuration.
            _, matched, why = maintenance_match(argv, now)
            if why:
                return None, 'invalid-request: maintenance: ' + why
            key = maintenance_key(matched, home)
        elif spec['excl'] == 'target' and not cargo_target:
            key = None    # a job declared not to use a Cargo target (a pure-Python gate) takes no target exclusion
        elif spec['excl'] == 'target':
            key = CARGO_KEY + _cargo_target_dir(env, home if home is not None else account_home(), cwd or os.getcwd(), argv)
        else:
            key = spec['excl']
        fields['excl_keys'] = [key] if key else []
    elif name is not None:
        fields['excl_keys'] = []
    if name is not None and profile_floor_bytes(name) is not None:
        why = floor_proof(name, argv)
        if why is None:
            fields['floor_proof'] = name
        elif name in FLOOR_ONLY_CLASSES:
            return None, 'invalid-request: class %s: %s (a reduced floor is never taken on assertion)' % (name, why)
    fields['created'] = iso_utc(now or datetime.now(timezone.utc))
    fields['owner'] = {'uid': os.getuid(), 'session_id': session_id, 'ticket': ticket}
    return fields, None


def _valid_declared(record):
    """Schema check of the optional SPE-150 fields on a reservation or queue entry. Absent fields are fine (legacy);
    present ones must be well typed and in range, with booleans never accepted as numbers."""
    def number(key, upper):
        return key not in record or (type(record[key]) is int and 0 < record[key] <= upper)

    # granted_jobs (SPE-160) is additive: what the claim exported as CARGO_BUILD_JOBS. It is not a declared field, so it is
    # neither compared at claim nor part of the fingerprint.

    owner = record.get('owner')
    return (('class' not in record or (isinstance(record['class'], str) and CLASS_RE.fullmatch(record['class']) is not None))
            and ('floor_proof' not in record or (isinstance(record['floor_proof'], str) and CLASS_RE.fullmatch(record['floor_proof']) is not None))
            and ('ext_target' not in record or (isinstance(record['ext_target'], str) and os.path.isabs(record['ext_target']) and len(record['ext_target']) <= 1024
                                                and not any(ord(c) < 32 or ord(c) == 127 for c in record['ext_target'])))
            and ('ext_uuid' not in record or (isinstance(record['ext_uuid'], str) and EXT_UUID_RE.fullmatch(record['ext_uuid']) is not None))
            and ('ext_target' in record) == ('ext_uuid' in record)
            and number('mem_bytes', MAX_MEM_BYTES) and number('cpu_slots', MAX_CPU_SLOTS) and number('test_threads', MAX_CPU_SLOTS)
            and number('granted_jobs', MAX_CPU_SLOTS)
            and ('excl_keys' not in record or (isinstance(record['excl_keys'], list) and len(record['excl_keys']) <= MAX_EXCL_KEYS
                                               and all(isinstance(k, str) and 0 < len(k) <= MAX_EXCL_KEY_LEN
                                                       and not any(ord(c) < 32 or ord(c) == 127 for c in k) for k in record['excl_keys'])))
            and ('created' not in record or _valid_time_text(record['created']))
            and ('owner' not in record or (isinstance(owner, dict) and type(owner.get('uid')) is int and 0 <= owner['uid'] < 2 ** 32
                                           and (owner.get('session_id') is None or (isinstance(owner['session_id'], str)
                                                and SESSION_RE.fullmatch(owner['session_id']) is not None))
                                           and (owner.get('ticket') is None or (isinstance(owner['ticket'], str)
                                                and TICKET_RE.fullmatch(owner['ticket']) is not None)))))


def _valid_time_text(text):
    try:
        return isinstance(text, str) and len(text) <= 64 and datetime.fromisoformat(text.replace('Z', '+00:00')).tzinfo is not None
    except ValueError:
        return False


def _declared(record):
    """Compared at claim and part of the queue fingerprint. A legacy record keeps the exact four-field tuple (so entries queued before an
    upgrade still verify); an external-target record appends its target and volume UUID, so a claim for another target or volume differs."""
    base = tuple(record.get(key) for key in DECLARED_FIELDS)
    return base + (record['ext_target'], record['ext_uuid']) if 'ext_target' in record else base


def _declared_fields(record):
    return {key: record[key] for key in WORKLOAD_FIELDS if key in record}


def reservations_dir(state_path):
    return state_path.parent / RESERVATIONS_DIR


def write_reservation(state_path, label, nbytes, pid, token, expires, queue_id=None, workload=None, declared=None,
                      granted_jobs=None):
    """Create or replace this job's reservation file; call while holding state_lock."""
    directory = reservations_dir(state_path)
    _refuse_symlinks(directory / label)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    record = {'version': STATE_VERSION, 'label': label, 'bytes': nbytes, 'pid': pid,
              'start_token': token, 'expires': iso_utc(expires)}
    if declared:
        record.update(declared)
    if queue_id:
        record['queue_id'] = queue_id
    if workload is not None:
        record['workload'] = workload
    if granted_jobs:
        record['granted_jobs'] = granted_jobs
    write_json_atomic(directory / (label + '.json'), record)
    return record


def _valid_pid(value):
    return type(value) is int and 1 < value < MAX_PID


def _valid_workload(workload, wrapper_pid=None):
    """Schema check. A leader's group is its own pid (never init's or anyone else's group), so a hand-edited record cannot
    attribute an unrelated group to a holder."""
    return (isinstance(workload, dict) and type(workload.get('leader')) is bool and type(workload.get('observed')) is bool
            and type(workload.get('truncated')) is bool and type(workload.get('refreshes', 0)) is int
            and 0 <= workload.get('refreshes', 0) <= 1000
            and (workload.get('pgid') is None or _valid_pid(workload['pgid']))
            and (not workload['leader'] or (workload.get('pgid') is not None and (wrapper_pid is None or workload['pgid'] == wrapper_pid)))
            and isinstance(workload.get('members'), list) and len(workload['members']) <= MAX_WORKLOAD_MEMBERS
            and all(isinstance(m, dict) and _valid_pid(m.get('pid')) and isinstance(m.get('token'), str)
                    and m['pid'] != wrapper_pid for m in workload['members']))


def _read_reservation(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('not a regular file')
        record = json.loads(handle.read(65536))
    valid = (isinstance(record, dict) and record.get('version') == STATE_VERSION
             and record.get('label') == path.stem and LABEL_RE.fullmatch(path.stem)
             and type(record.get('bytes')) is int and record['bytes'] > 0
             and type(record.get('pid')) is int and record['pid'] > 0
             and isinstance(record.get('start_token'), str) and isinstance(record.get('expires'), str))
    if (not valid or ('workload' in record and not _valid_workload(record['workload'], record['pid']))
            or not _valid_declared(record)):
        raise ValueError('wrong schema')
    expires_at = datetime.fromisoformat(record['expires'].replace('Z', '+00:00'))
    if expires_at.tzinfo is None:
        # A naive time cannot be compared with now; treat it as a damaged record.
        raise ValueError('expires has no timezone')
    record['expires_at'] = expires_at
    return record


def _persist_workload(state_path, path, record, workload):
    """Best effort: keep the refreshed workload on the reservation and on its queue entry. A failed write only means the
    next inspection starts from the older snapshot."""
    if workload is None or workload == record.get('workload'):
        return
    try:
        fresh = {k: v for k, v in record.items() if k not in ('expires_at', 'past_ttl', 'unresolved')}
        fresh['workload'] = workload
        write_json_atomic(path, fresh)
        record['workload'] = workload
        qid = record.get('queue_id')
        if qid and QUEUE_ID_RE.fullmatch(qid):
            entry = _read_queue_entry(queue_dir(state_path) / (qid + '.json'))
            if entry['state'] == 'CLAIMED' and entry['holder']['pid'] == record['pid']:
                _persist_holder_workload(state_path, entry, workload)
    except (OSError, ValueError, StateError):
        pass


def _persist_holder_workload(state_path, entry, workload):
    """Best effort: keep the refreshed workload on a CLAIMED entry, also after an explicit release removed its reservation."""
    if workload is None or workload == entry['holder'].get('workload') or state_path is None:
        return
    try:
        entry['holder']['workload'] = workload
        _write_queue_entry(state_path, entry)
    except OSError:
        pass


def live_reservations(state_path, now=None, token_fn=process_token, table_fn=None):
    """Return (live records, problems); call while holding state_lock.

    A reservation is deleted only on positive evidence that its holder is finished: the wrapper is gone (or its pid was
    reused, compared by start token) and every recorded workload identity is gone too. A wrapper that is gone or an
    unreaped zombie while recorded workload processes still run, or a holder or process table that cannot be inspected,
    keeps its lane and bytes and is returned with `unresolved` set to the reason (an inspection failure is also a
    problem). An expired reservation whose holder is still running keeps its lane too (marked past_ttl): the time limit is
    not evidence of release, and freeing the lane would double-book a running job. Only well-formed files of this schema
    are ever deleted; anything else is reported as a problem and left alone.
    """
    now = now or datetime.now(timezone.utc)
    directory = reservations_dir(state_path)
    live, problems = [], []
    if not directory.exists():
        return live, problems
    _refuse_symlinks(directory / 'x')
    cache = {}

    def table():
        # One process-table read per pass; a failure is cached too so every record reports the same inspection failure.
        if not cache:
            try:
                cache['table'] = (table_fn or process_table)()
            except ReservationError as exc:
                cache['error'] = exc
        if 'error' in cache:
            raise cache['error']
        return cache['table']

    for path in sorted(directory.glob('*.json')):
        try:
            record = _read_reservation(path)
        except (OSError, ValueError) as exc:
            problems.append('reservation-unreadable: %s: %s' % (path.name, exc))
            continue
        status = holder_status(record['pid'], record['start_token'], record.get('workload'), token_fn, table)
        if status.state == 'exited':
            path.unlink()
            continue
        if (status.state == 'unresolved' and not status.failed and status.reason.startswith(NOT_WITNESSED)
                and record['expires_at'] + timedelta(seconds=UNWITNESSED_REAP_GRACE_S) <= now):
            path.unlink()   # wrapper gone, no recorded process runs, and twice its time limit has passed (SPE-591)
            continue
        if status.state == 'unresolved':
            record['unresolved'] = status.reason
            if status.failed:
                problems.append('reservation-unverifiable: %s: %s' % (path.name, status.reason))
        _persist_workload(state_path, path, record, status.workload)
        if record['expires_at'] <= now:
            record['past_ttl'] = True
        live.append(record)
    return live, problems


REFUSED = {'admit': False, 'tier': None, 'free_bytes': None, 'latch': None, 'timestamp': None}


def _evaluate_locked(weight, state_path, free_fn, now, class_floor=None):
    """The measure-decide-persist step; the caller holds state_lock."""
    try:
        free = free_fn()
    except VolumeError as exc:
        return dict(REFUSED, reason='volume-unreadable: %s' % exc)
    try:
        state, corrupt = read_state(state_path), None
    except StateError as exc:
        if exc.kind != 'state-corrupt':
            raise
        # Unparsable state counts as latched until it is rewritten and free space recovers.
        state, corrupt = {'latch': True}, str(exc)
    # Lost history cannot prove the host never fell below 20 GiB, so below
    # 50 GiB a missing record is latched; only fresh free space releases it.
    missing = not state and free < RELEASE_AT and corrupt is None
    if missing:
        state = {'latch': True}
    admit, new_state, reason = decide(weight or 'light', free, state, class_floor)
    if missing:
        reason = 'state-missing: %s' % reason
    if corrupt:
        admit, new_state = False, dict(new_state, latch=True)
        reason = 'state-corrupt: %s; treated as latched' % corrupt
    record = write_state(state_path, free, new_state['latch'], now)
    return dict(admit=admit, reason=reason, tier=record['tier'], free_bytes=free,
                latch=record['latch'], timestamp=record['timestamp'])


def evaluate(weight, state_path, free_fn=measure_free_bytes, now=None, class_floor=None):
    """Measure, decide and persist under one lock; weight None only refreshes state.

    Returns a result dict. admit is False whenever anything is untrustworthy.
    """
    try:
        with state_lock(state_path):
            return _evaluate_locked(weight, state_path, free_fn, now, class_floor)
    except StateError as exc:
        return dict(REFUSED, reason='%s: %s' % (exc.kind, exc))
    except OSError as exc:
        return dict(REFUSED, reason='state-unwritable: %s' % exc)


def _refusal(reason, **extra):
    return dict(REFUSED, reason=reason, **extra)


def reserve(label, nbytes, pid, state_path, free_fn=measure_free_bytes, now=None,
            token_fn=process_token, ttl=DEFAULT_TTL, owner_fn=process_owner, allow_long=False, table_fn=None, declared=None,
            host_fn=None, grant_environ=None):
    """Admit or refuse via _reserve, then record a measurement sample outside the lock for an admitted reservation.

    host_fn (optional) supplies the host sample for the resource budget, taken here before the lock; only a lane beside a running
    job depends on it (no sample means no second lane).
    grant_environ (the environment the job will run with, when this process is about to exec it) lets the reservation record the
    Cargo job limit the job will actually get."""
    now = now or datetime.now(timezone.utc)
    if _is_maintenance(declared):
        # A maintenance job has no lane and no floor, which is safe only through the queue's exclusivity checks (_queue_claim).
        return _refusal('maintenance-queue-only: the maintenance class runs only through a queue grant, never a direct reservation')
    result = _reserve(label, nbytes, pid, state_path, free_fn, now, token_fn, ttl, owner_fn, allow_long, table_fn, declared,
                      _host_or_error(host_fn), grant_environ)
    if result.get('admit') and str(result.get('reason', '')).startswith('reserved '):
        _measure(state_path, 'reserve', result.get('free_bytes'), now)
    return result


def _reserve(label, nbytes, pid, state_path, free_fn, now, token_fn, ttl, owner_fn, allow_long, table_fn=None, declared=None,
             host=None, grant_environ=None):
    """Admit one heavy job and record its byte reservation, or refuse.

    Admission needs: heavy admitted by tier and latch, a free heavy lane, and
    free bytes minus live reservations minus this request still at or above
    the 100 GiB floor. Everything runs under the state lock, so concurrent
    callers cannot jointly overcommit.
    """
    if not (isinstance(label, str) and LABEL_RE.fullmatch(label) and type(nbytes) is int and nbytes > 0
            and type(pid) is int and pid > 0 and type(ttl) is int and 0 < ttl <= (MAX_TTL if allow_long else DEFAULT_TTL)):
        return _refusal('invalid-request: label, bytes, pid or ttl is out of range')
    if declared and not (isinstance(declared, dict) and set(declared) <= set(WORKLOAD_FIELDS) and _valid_declared(declared)):
        return _refusal('invalid-request: workload class or estimates are malformed')
    now = now or datetime.now(timezone.utc)
    try:
        with state_lock(state_path):
            own = declared or _own_declaration(state_path, label, pid, token_fn)   # only this very process's own record: pid and start token must match
            cand_floor = record_floor(own)
            result = _evaluate_locked('heavy', state_path, free_fn, now, cand_floor if cand_floor < HEAVY_FLOOR else None)
            if not result['admit']:
                return result
            live, problems = live_reservations(state_path, now, token_fn, table_fn)
            if problems:
                return dict(result, admit=False, reason=problems[0])
            token = token_fn(pid)
            if token is None:
                return dict(result, admit=False, reason='process-not-running: pid %d' % pid)
            if wrapper_is_zombie(pid, token, table_fn):
                return dict(result, admit=False, reason='process-not-running: pid %d has exited' % pid)
            workload = capture_workload(pid, token, table_fn)
            try:
                owner = owner_fn(pid)
            except ReservationError as exc:
                return dict(result, admit=False, reason='process-unverifiable: %s' % exc)
            if owner != os.getuid():
                return dict(result, admit=False, reason='process-not-owned: pid %d is not run by this user' % pid)
            same = [r for r in live if r['label'] == label]
            if same and (same[0]['pid'], same[0]['start_token']) != (pid, token):
                return dict(result, admit=False, reason='label-in-use: %s belongs to another live process' % label)
            others = [r for r in live if r['label'] != label]
            queued, queue_problems = _queue_entries(state_path)
            if queue_problems and (not same or nbytes > same[0]['bytes']):
                # With a damaged queue only a same-process refresh that does not grow its bytes can pass.
                return dict(result, admit=False, reason=queue_problems[0])
            # Only the claiming process itself (same pid and start token) is excused from the orphan count; an orphan that
            # holds this label under another process keeps its lane and the label.
            orphans = [] if queue_problems else [e for e in _claimed_orphans(queued, live, token_fn, table_fn, state_path)
                                                  if not (e['label'] == label and e['holder']['pid'] == pid
                                                          and e['holder']['start_token'] == token)]
            if not same and any(e['label'] == label for e in orphans):
                return dict(result, admit=False, reason='label-in-use: %s belongs to a running claimed job' % label)
            normal = _is_normal(declared or own)   # a Normal-tier job has its own queue position and cap (SPE-615)
            if not same:
                ahead = [e for e in queued if e['state'] in WAITING_STATES and not _entry_lapsed(e, now) and _is_normal(e) == normal]
                if ahead:
                    return dict(result, admit=False, reason='queue-ahead: %d queued entries wait for the heavy lane (first %s, %s); '
                                'enqueue instead of reserving directly' % (len(ahead), ahead[0]['id'], ahead[0]['label']))
            if same and not declared and any(_declared(same[0])):
                declared = _declared_fields(same[0])   # a refresh without a declaration keeps what the job declared before
            if same and same[0].get('workload') is not None:
                workload = merge_workload(same[0]['workload'], workload)   # a refresh must not forget reparented members
            if not declared and not same:
                own = {}   # no live holder with this identity: a leftover file under the label proves nothing
            lanes = NORMAL_CAP if normal else lanes_for(result['tier'], result['latch'], declared or own)
            reserved = sum(r['bytes'] for r in others) + sum(e['bytes'] for e in orphans)
            all_held = len(others) + len(orphans)
            in_use = sum(1 for r in list(others) + list(orphans) if _is_normal(r) == normal)   # a tier counts only its own holders
            lane_full = in_use >= lanes
            floor = effective_floor(declared or own, others + orphans)
            floor_ok = result['free_bytes'] - reserved - nbytes >= floor
            budget = None
            if host is not None:
                budget = _shadow_site(host, 'reserve', label, lambda: (budget_holders(others, orphans, queued, now), budget_request(
                    declared or {}, nbytes, label)), result['tier'], result['free_bytes'], reserved, True)
            # A job refreshing its own reservation already holds its lane and is running: only a new lane needs the budget.
            budget_why = None if same else (_normal_refusal(budget, all_held) if normal else
                                             _lane_refusal(budget, in_use, result['free_bytes'], reserved, nbytes, running=all_held))
            _mark_enforced(budget, not lane_full and floor_ok and not budget_why)
            if budget is not None and queue_dir(state_path).exists():
                _budget_receipt(state_path, {'id': '-', 'label': label, 'tickets': []}, now, budget)
            if lane_full:
                return _with_budget(dict(result, admit=False, reserved_bytes=reserved,
                                         reason='lane-cap: %d of %d %s lanes in use (%s)' % (in_use, lanes, 'normal' if normal else 'heavy', ', '.join(
                                             '%s pid %d%s%s' % (r['label'], r['pid'], ' past its time limit' if r.get('past_ttl') else '',
                                                                ' UNRESOLVED: ' + r['unresolved'] if r.get('unresolved') else '')
                                             for r in others))), budget)
            if not floor_ok:
                return _with_budget(dict(result, admit=False, reserved_bytes=reserved,
                                         reason='over-capacity: %.1f GiB free, %.1f GiB reserved, %.1f GiB requested, floor %s' % (
                                             result['free_bytes'] / GIB, reserved / GIB, nbytes / GIB, floor_text(floor))), budget)
            if budget_why:
                return _with_budget(dict(result, admit=False, reserved_bytes=reserved, reason=budget_why), budget)
            kept = same[0].get('granted_jobs') if same else None
            # A refresh keeps exactly what the running job was given. A non-exec refresh (no environment) of an existing holder records
            # nothing new: it must neither raise a lower limit nor turn an unlimited holder into a capped one (SPE-171).
            granted = kept if same and grant_environ is None else (_granted_jobs(budget, declared, grant_environ) or kept)
            write_reservation(state_path, label, nbytes, pid, token, now + timedelta(seconds=ttl), workload=workload, declared=declared,
                              granted_jobs=granted)
            return _with_budget(dict(result, reserved_bytes=reserved + nbytes,
                                     reason='reserved %.1f GiB for %s (lane %d of %d)' % (nbytes / GIB, label, len(others) + 1, lanes)),
                                budget)
    except StateError as exc:
        return _refusal('%s: %s' % (exc.kind, exc))
    except OSError as exc:
        return _refusal('state-unwritable: %s' % exc)


def _own_declaration(state_path, label, pid, token_fn):
    """The declared fields of this label's existing reservation when it belongs to THIS process (same pid and start token), else {}.
    A leftover file of an exited holder, or of another process, never lends its floor proof (read-only; any problem means {})."""
    try:
        record = _read_reservation(reservations_dir(state_path) / (label + '.json'))
        if record.get('pid') != pid or record.get('start_token') != token_fn(pid):
            return {}
    except (OSError, ValueError, AttributeError, TypeError, ReservationError):
        return {}
    return _declared_fields(record)


def release(label, state_path, free_fn=read_free_bytes):
    """Delete this tool's reservation file for label (a missing one is success); log an end line when one was deleted."""
    held = None
    if isinstance(label, str) and LABEL_RE.fullmatch(label):
        try:
            held = _read_reservation(reservations_dir(state_path) / (label + '.json'))
        except (OSError, ValueError):
            held = None
    result = _release(label, state_path)
    if held is not None and result.get('admit') and str(result.get('reason', '')).startswith('released '):
        _end_measurement(state_path, held, _free_or_none(free_fn), datetime.now(timezone.utc))
    return result


def _release(label, state_path):
    if not (isinstance(label, str) and LABEL_RE.fullmatch(label)):
        return _refusal('invalid-request: bad label')
    try:
        with state_lock(state_path):
            path = reservations_dir(state_path) / (label + '.json')
            _refuse_symlinks(path)
            if not path.exists():
                return dict(REFUSED, admit=True, reason='no reservation named %s' % label)
            _read_reservation(path)
            path.unlink()
            return dict(REFUSED, admit=True, reason='released %s' % label)
    except StateError as exc:
        return _refusal('%s: %s' % (exc.kind, exc))
    except (OSError, ValueError) as exc:
        return _refusal('reservation-unreadable: %s' % exc)


# ---------------------------------------------------------------------------------------------------------------------
# Measurement log (SPE-150 PR2). Observational only: it records how much memory a reservation holder's process tree
# really used so a later change can size lanes from evidence. It never feeds an admission decision, never runs under the
# admission lock, and every failure is swallowed (counted in MEASUREMENT_FAILURES). Lines hold numbers and the label,
# pid and start token only: never argv, a command line or the environment.
MEASUREMENTS_NAME = 'measurements.jsonl'
MEASUREMENT_VERSION = 1
# Lines in the measurement log that are not part of a run's start/sample history: the end summary and the per-run
# footprint (SPE-216). Readers that derive timing or concurrency from a run's earlier lines must skip them.
RUN_LINE_EXCLUDED_EVENTS = ('end', 'footprint')
MEASUREMENT_FAILURES = 0
SAMPLE_INTERVAL_S = 60  # the snapshot refresher's cadence, so figures are lower bounds
MIN_SOLO_RUNS = 3
PS_ROW_RE = re.compile(r'\s*(\d+)\s+(\d+)\s+(\d+)\s+(\S+)\s*$')


def _parse_cpu_time(text):
    """ps TIME ([dd-][hh:]mm:ss[.ff]) in seconds; None when unparsable."""
    try:
        days, _, rest = text.rpartition('-')
        total = 0.0
        for part in rest.split(':'):
            total = total * 60 + float(part)
        return total + (int(days) * 86400 if days else 0)
    except ValueError:
        return None


def _process_rows():
    """{pid: (ppid, rss_kib, cpu_s)} from one ps call (no args column); None when ps fails."""
    try:
        done = subprocess.run(['/bin/ps', '-axo', 'pid=,ppid=,rss=,time='], capture_output=True, text=True, timeout=5,
                              stdin=subprocess.DEVNULL, env={'LC_ALL': 'C', 'PATH': '/bin:/usr/bin'})
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    rows = {}
    for line in done.stdout.splitlines():
        match = PS_ROW_RE.fullmatch(line)
        cpu = _parse_cpu_time(match.group(4)) if match else None
        if match and cpu is not None:
            rows[int(match.group(1))] = (int(match.group(2)), int(match.group(3)), cpu)
    return rows


def _read_pressure():
    """Kernel memory pressure level (1 normal, 2 warn, 4 critical); None when unreadable."""
    try:
        done = subprocess.run(['/usr/sbin/sysctl', '-n', 'kern.memorystatus_vm_pressure_level'], capture_output=True,
                              text=True, timeout=5, stdin=subprocess.DEVNULL, env={'LC_ALL': 'C', 'PATH': '/usr/sbin:/usr/bin'})
        level = int(done.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return level if level in (1, 2, 4) else None


SWAPUSAGE_USED_RE = re.compile(r'used\s*=\s*([\d.]+)\s*([KMG])')


def _read_swap_used():
    """Swap currently in use in bytes (vm.swapusage); None when unreadable. Telemetry only: macOS keeps swap files allocated long
    after the pages stop mattering, so this is a trend across a trial, never an admission input."""
    try:
        done = subprocess.run(['/usr/sbin/sysctl', '-n', 'vm.swapusage'], capture_output=True, text=True, timeout=5,
                              stdin=subprocess.DEVNULL, env={'LC_ALL': 'C', 'PATH': '/usr/sbin:/usr/bin'})
        match = SWAPUSAGE_USED_RE.search(done.stdout)
        return int(float(match.group(1)) * {'K': 1024, 'M': MIB, 'G': GIB}[match.group(2)]) if match else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _subtree(rows, root):
    """(rss_bytes, cpu_s, process count) of root and every descendant; None when root is not running."""
    if root not in rows:
        return None
    children = {}
    for pid, (ppid, _, _) in rows.items():
        children.setdefault(ppid, []).append(pid)
    seen, stack = set(), [root]
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        stack.extend(children.get(pid, ()))
    return (sum(rows[p][1] for p in seen) * 1024, sum(rows[p][2] for p in seen), len(seen))


def _reservation_holders(state_path):
    """Reservation records as currently on disk, read-only and without verification; unreadable ones are skipped."""
    holders = []
    directory = reservations_dir(state_path)
    for path in sorted(directory.glob('*.json')):
        try:
            holders.append(_read_reservation(path))
        except (OSError, ValueError):
            continue
    return holders


def _measurements_path(state_path):
    return state_path.parent / MEASUREMENTS_NAME


def _append_measurement(state_path, line):
    path = _measurements_path(state_path)
    _rotate_once(path)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'a') as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(json.dumps(line, sort_keys=True) + '\n')


def _run_key(record):
    return {'label': record['label'], 'pid': record['pid'], 'start_token': record['start_token']}


def _measure(state_path, source, free_bytes=None, now=None):
    """Append one sample line per live reservation holder; never raises and never alters the caller's result."""
    global MEASUREMENT_FAILURES
    try:
        now = now or datetime.now(timezone.utc)
        holders = _reservation_holders(state_path)
        if not holders:
            return
        rows = _process_rows()
        if rows is None:
            MEASUREMENT_FAILURES += 1
            return
        pressure, swap_used = _read_pressure(), _read_swap_used()
        for record in holders:
            try:
                if process_token(record['pid']) != record['start_token']:
                    continue  # pid reused (or gone): another process's memory must not be attributed to this run
            except ReservationError:
                continue
            tree = _subtree(rows, record['pid'])
            if tree is None:
                continue  # the holder is gone: the lazy reaper owns that, and a dead process has nothing to measure
            line = dict(_run_key(record), v=MEASUREMENT_VERSION, ts=iso_utc(now), event=source, rss_bytes=tree[0],
                        cpu_s=round(tree[1], 2), procs=tree[2], pressure=pressure, concurrent=len(holders),
                        free_bytes=free_bytes, swap_used_bytes=swap_used)
            if record.get('queue_id'):
                line['queue_id'] = record['queue_id']
            if isinstance(record.get('class'), str):
                line['class'] = record['class']
            _append_measurement(state_path, line)
    except Exception:  # observation must never change an admission outcome
        MEASUREMENT_FAILURES += 1


def _read_measurement_lines(state_path):
    """Parsed lines from the rotated and current log, oldest first, plus the count of lines skipped as unreadable."""
    lines, skipped = [], 0
    base = _measurements_path(state_path)
    for path in (base.with_name(base.name + '.1'), base):
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        except OSError:
            continue
        with os.fdopen(descriptor, 'rb') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                continue
            size, cap = os.fstat(handle.fileno()).st_size, 4 * RECEIPT_ROTATE_BYTES
            handle.seek(max(0, size - cap))  # newest data wins if rotation ever fails to keep the file small
            data = handle.read(cap)
            if size > cap:
                data = data.partition(b'\n')[2]  # drop the cut-off first line
            for raw in data.splitlines():
                try:
                    line = json.loads(raw)
                    if not (isinstance(line, dict) and isinstance(line.get('label'), str) and isinstance(line.get('ts'), str)):
                        raise ValueError
                    lines.append(line)
                except ValueError:
                    skipped += 1
    return lines, skipped


def _end_measurement(state_path, record, free_bytes, now):
    """Close a run: duration and free-bytes change since its first line. Never raises."""
    global MEASUREMENT_FAILURES
    try:
        key = _run_key(record)
        everything = [ln for ln in _read_measurement_lines(state_path)[0] if all(ln.get(k) == v for k, v in key.items())]
        if any(ln.get('event') == 'end' for ln in everything):
            return  # one end line per run: the legacy release() and the queue's release pass can both see the same run
        mine = [ln for ln in everything if ln.get('event') not in RUN_LINE_EXCLUDED_EVENTS]
        line = dict(key, v=MEASUREMENT_VERSION, ts=iso_utc(now), event='end', duration_s=None, free_delta_bytes=None,
                    free_bytes=free_bytes)
        if record.get('queue_id'):
            line['queue_id'] = record['queue_id']
        if isinstance(record.get('class'), str):
            line['class'] = record['class']
        if mine:
            # The host-wide free-space change is only that run's footprint when nothing else ran or was cleaned meanwhile.
            line['solo'] = all(type(ln.get('concurrent')) is int and ln['concurrent'] <= 1 for ln in mine)
            started = _parse_time(mine[0]['ts'])
            line['duration_s'] = max(0, int((now - started).total_seconds()))
            first = mine[0].get('free_bytes')
            if type(first) is int and type(free_bytes) is int:
                line['free_delta_bytes'] = free_bytes - first
        _append_measurement(state_path, line)
    except Exception:
        MEASUREMENT_FAILURES += 1


def _free_or_none(free_fn):
    try:
        return free_fn()
    except Exception:
        return None


def _percentile95(values):
    ordered = sorted(values)
    return ordered[max(0, -(-95 * len(ordered) // 100) - 1)]


FOOTPRINT_VERSION = 1
FOOTPRINT_MAX_BYTES = 2 ** 50   # 1 PiB: above any real directory, small enough that float division and display can never overflow
FOOTPRINT_TEXT_MAX = 64         # host/class/reason strings are echoed in reports; longer or control-character values are refused


def _footprint_text(value):
    """A short printable string, else None. Log lines are untrusted: a newline in host/class would forge report rows."""
    return value if isinstance(value, str) and 0 < len(value) <= FOOTPRINT_TEXT_MAX and value.isprintable() else None


def _footprint_summary(lines):
    """Per host x class x resource-kind observations from `footprint` lines (SPE-216). Report only: nothing here feeds WORKLOAD_CLASSES or an
    admission decision. A sample counts only when the walk proved exclusivity (attribution `exclusive`, walk not truncated, a sane
    non-negative byte count); hosts, classes and resource kinds are never pooled. `born_bytes` is a single end-of-job reading, not a peak:
    files deleted before the job ended are not in it, so `max_end_born_bytes` is an observation, never a size to reserve."""
    groups, skipped = {}, 0
    for line in lines:
        if line.get('event') != 'footprint':
            continue
        walk = line.get('walk') if isinstance(line.get('walk'), dict) else {}
        resource = line.get('resource') if isinstance(line.get('resource'), dict) else {}
        host, kind, born = _footprint_text(line.get('host')), _footprint_text(resource.get('kind')), line.get('born_bytes')
        name = _footprint_text(line.get('class')) if line.get('class') is not None else 'unclassified'
        if type(line.get('fp_v')) is not int or line['fp_v'] != FOOTPRINT_VERSION or not host or not kind or not name:
            skipped += 1
            continue
        group = groups.setdefault((host, name, kind), {'runs': 0, 'attribution': {}, 'reasons': {}, 'born': []})
        group['runs'] += 1
        attribution = line.get('attribution') if line.get('attribution') in ('exclusive', 'shared', 'unknown') else 'unknown'
        group['attribution'][attribution] = group['attribution'].get(attribution, 0) + 1
        reason = _footprint_text(line.get('reason')) or 'unknown'
        if reason not in group['reasons'] and len(group['reasons']) >= 16:
            reason = 'other'   # bounded: a hostile log cannot grow the report, and the counts still add up to `runs`
        group['reasons'][reason] = group['reasons'].get(reason, 0) + 1
        if (attribution == 'exclusive' and walk.get('truncated') is False and type(born) is int and 0 <= born <= FOOTPRINT_MAX_BYTES):
            group['born'].append(born)
    out = []
    for (host, name, kind), group in sorted(groups.items()):
        born = group['born']
        enough = len(born) >= MIN_SOLO_RUNS
        out.append({'host': host, 'class': name, 'kind': kind, 'runs': group['runs'], 'attribution': group['attribution'],
                    'reasons': group['reasons'], 'qualifying_runs': len(born),
                    'max_end_born_bytes': max(born) if enough else None, 'p95_end_born_bytes': _percentile95(born) if enough else None,
                    'observation': ('max end-of-job born %.2f GiB over %d exclusive runs (not a peak)' % (max(born) / GIB, len(born))
                                    if enough else 'insufficient evidence')})
    return {'groups': out, 'skipped_lines': skipped}


def measurements_summary(state_path):
    """Per-class evidence from the log. Read-only. Peaks are lower bounds: a sample is taken about every 60 s."""
    lines, skipped = _read_measurement_lines(state_path)
    runs = {}
    for line in lines:
        if line.get('event') in RUN_LINE_EXCLUDED_EVENTS or type(line.get('rss_bytes')) is not int:
            continue
        key = (line['label'], line.get('pid'), line.get('start_token'))
        run = runs.setdefault(key, {'class': line.get('class') or line['label'] or 'unclassified', 'peak': 0, 'concurrent': False,
                                    'pressured': 0, 'unknown_pressure': 0, 'samples': 0})
        run['samples'] += 1
        run['peak'] = max(run['peak'], line['rss_bytes'])
        run['concurrent'] = run['concurrent'] or (type(line.get('concurrent')) is int and line['concurrent'] > 1)
        pressure = line.get('pressure')
        if type(pressure) is not int:
            run['unknown_pressure'] += 1
        elif pressure > 1:
            run['pressured'] += 1
    classes = {}
    for run in runs.values():
        classes.setdefault(run['class'], []).append(run)
    out = {}
    for name, group in sorted(classes.items()):
        peaks = [r['peak'] for r in group]
        qualifying = [r['peak'] for r in group if not r['concurrent'] and not r['pressured'] and not r['unknown_pressure']]
        entry = {'runs': len(group), 'max_rss_bytes': max(peaks), 'p95_rss_bytes': _percentile95(peaks),
                 'solo_runs': sum(1 for r in group if not r['concurrent']),
                 'concurrent_runs': sum(1 for r in group if r['concurrent']),
                 'pressured_samples': sum(r['pressured'] for r in group),
                 'qualifying_solo_runs': len(qualifying)}
        entry['estimate_rss_bytes'] = max(qualifying) if len(qualifying) >= MIN_SOLO_RUNS else None
        entry['estimate'] = ('%.2f GiB' % (entry['estimate_rss_bytes'] / GIB) if len(qualifying) >= MIN_SOLO_RUNS
                             else 'insufficient evidence')
        out[name] = entry
    return {'classes': out, 'footprints': _footprint_summary(lines), 'skipped_lines': skipped, 'failures_this_process': MEASUREMENT_FAILURES,
            'note': 'lower bounds: processes are sampled about every %d s, so a short peak can be missed; an estimate needs '
                    '>= %d solo runs with pressure 1 throughout' % (SAMPLE_INTERVAL_S, MIN_SOLO_RUNS)}


def format_measurements(summary):
    rows = ['%-32s runs=%d max=%.2f GiB p95=%.2f GiB solo=%d concurrent=%d pressured_samples=%d estimate=%s' % (
        name, e['runs'], e['max_rss_bytes'] / GIB, e['p95_rss_bytes'] / GIB, e['solo_runs'], e['concurrent_runs'],
        e['pressured_samples'], e['estimate']) for name, e in summary['classes'].items()]
    foot = summary.get('footprints', {}).get('groups', [])
    rows += ['footprint %s %s %s runs=%d qualifying=%d attribution=%s: %s' % (
        g['host'], g['class'], g['kind'], g['runs'], g['qualifying_runs'], ','.join('%s:%d' % kv for kv in sorted(g['attribution'].items())),
        g['observation']) for g in foot]
    return '\n'.join(rows + ['no measurements recorded'] * (not rows) +
                     ['note: ' + summary['note'], 'unreadable lines skipped: %d' % summary['skipped_lines']])


# ---------------------------------------------------------------------------------------------------------------------
# Heavy-lane queue (SPE-111). Non-preemptive and first-in-first-out: it never touches a holder, it only decides who is
# granted the lane after the current holder is gone. A grant is a durable record plus a marker file; resuming the owning
# session is an explicit handoff (queue status prints the commands and never runs them). Nothing here polls: state
# advances when a queue-aware command runs. Entries record only a digest of the job argv, never the argv itself.
QUEUE_DIR = 'queue'
QUEUE_VERSION = 1
# Bumped when a runner gains behaviour another runner's grants cannot be trusted without (2: memory-gated advance, SPE-175). A grant
# stamped with a lower protocol, or with none, came from an outdated caller; stall detection reports it (SPE-176).
RUNNER_PROTOCOL = 2
QUEUE_WAIT_S = 24 * 3600
QUEUE_GRANT_S = 3600
# Grant window for an entry with no declared waiter (a manual hand-off), SPE-176 / ADR 0019. Observed grant-to-claim p99 is 29 min, so 20 min is
# the claim window: an absent hand-off owner holds the only usable lane at most 20 min per grant. On lapse the existing EXPIRED path applies and
# the owner re-enqueues. Entries with a declared waiter keep min(grant_s, QUEUE_MAX_GRANT_S); an explicit smaller grant_s still wins.
HANDOFF_GRANT_S = 1200
QUEUE_MAX_GRANT_S = 4 * 3600
# Bounded backfill (SPE-176, ADR 0017 revision 10) is ON: queue advance may grant one later, compatible entry a lane while the oldest
# waiting entry is blocked only by an exclusion key held by a claimed running job. Before revision 10 it shipped OFF and wrote only
# rate-limited `backfill-shadow` receipts (still the behaviour when this is False). It was turned on by a separate reviewed one-line PR
# flipping BACKFILL_ENABLED, and reverting that PR is the rollback; as with FOURTH_LANE_ENABLED there is deliberately no flag file or environment switch (a writable switch is a forgeable
# cap). BACKFILL_MAX is how many entries may hold a lane ahead of the oldest waiting entry at once.
BACKFILL_ENABLED = True
BACKFILL_MAX = 1
# SPE-176 (ADR 0017 revision 13): extra disk headroom a NEW backfill grant needs above HEAVY_FLOOR for the head's protection. Free space
# jitters by a few hundred MB within seconds (live 2026-11-21: a grant with ~152 MB of margin was revoked 15 s later at claim time), so a
# grant on a sliver of margin is wasted. 4 GiB is roughly ten times that jitter and small against the 25-40 GiB declared jobs. Grant time
# only: the claim-time recheck keeps the plain floor. It only tightens; nothing is ever granted that was refused before.
BACKFILL_HYSTERESIS = 4 * 1024 ** 3
# SPE-176 / HORO-2959 (ADR 0017 revision 19): the same grant-time margin for the head's MEMORY budget. Live 2026-12-12: seven backfill grants
# (q001902-q001909) were issued with 5-100 MB between the head's projected memory and its limit (96.19 of 96.21 GB), then revoked
# `head-unprotected` 13-25 s later at claim time when the host sample moved by a few MB; each chain used up BACKFILL_REQUEUE_MAX and the waiter
# exited 77. Of the 44 grants on record, 7 of 9 with under 1 GiB of margin were revoked against 5 of 35 with 1 GiB or more. Grant time only;
# the claim-time recheck keeps the plain limit. It only tightens: nothing is granted that was refused before.
BACKFILL_MEM_HYSTERESIS = 1024 ** 3
# SPE-188 (ADR 0017 revision 15, owner decision 2026-11-24): while a head waits for free space alone (it could not start on an empty queue),
# backfilled jobs may take at most this much usable space from it, counted from the first pass that saw it floor-blocked. The floor itself
# is never breached; this bounds how much farther from fitting the head can be pushed by jobs that keep their output. Measured against the
# current free space, so reclaimed space gives the headroom back, and counted conservatively: a candidate's declared bytes are treated as
# kept. Grant time and claim time both apply it; a rollback is reverting the PR.
BACKFILL_LOSS_CAP = 20 * 1024 ** 3
BACKFILL_BASELINE_FILE = 'backfill-baseline.json'
BACKFILL_SHADOW_WINDOW_S = 600
# Claim window of a backfilled grant (SPE-176 hardening): it holds a lane ahead of the oldest waiting entry, so it gets half the hand-off
# window. Its waiter is proven alive when granted and polls for the grant; a lapse takes the existing EXPIRED path and frees the in-flight
# count at once. Only `expires` changes: the grant object stays {at, expires}.
BACKFILL_GRANT_S = 600
# A wrapper whose backfilled grant was revoked at claim, or lapsed unclaimed, re-queues the same job with `queue enqueue --requeue-of`
# (SPE-176). The replacement gets a new id and seq (ids are never reused) and inherits the lost entry's FIFO position as `order`, so it
# waits behind every entry queued before the original and ahead of every entry queued after it. A chain is capped at this many
# replacements, so a job cannot hold a borrowed position forever; past the cap the wrapper exits 77 as for any expired entry.
BACKFILL_REQUEUE_MAX = 3
WAITING_STATES = ('QUEUED', 'ELIGIBLE', 'GRANTED')
LIVE_STATES = WAITING_STATES + ('CLAIMED',)
TERMINAL_STATES = ('RELEASED', 'EXPIRED', 'CANCELLED')
HARNESSES = ('claude', 'codex')
TICKET_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,31}')
SESSION_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{7,63}')
QUEUE_ID_RE = re.compile(r'q[0-9]{6}')
QUEUE_STATUS_SCOPED = True   # `queue status --json --id QID` reads one entry; scripts/heavy-run probes for this name as text
RECEIPT_ROTATE_BYTES = 1024 * 1024


def queue_dir(state_path):
    return state_path.parent / QUEUE_DIR


def _queue_prepare(state_path):
    directory = queue_dir(state_path)
    _refuse_symlinks(directory / 'x')
    os.makedirs(directory / 'granted', mode=0o700, exist_ok=True)
    for sub in (directory, directory / 'granted'):
        os.chmod(sub, 0o700)
    return directory


def _rotate_once(path):
    """Move a private JSONL log aside to <name>.1 once it passes 1 MiB; one backup, never a symlink."""
    # Unlocked writers can race here: the size is re-read right before the move and the same file must still be
    # over the limit, so a concurrent rotation that already ran is never replayed over the backup. A line written
    # in the remaining microsecond window lands in the backup, not lost.
    try:
        first = path.lstat()
        if first.st_size > RECEIPT_ROTATE_BYTES and not path.is_symlink():
            again = path.lstat()
            if again.st_ino == first.st_ino and again.st_size > RECEIPT_ROTATE_BYTES:
                os.replace(path, path.with_name(path.name + '.1'))
    except OSError:
        pass


def _queue_receipt(state_path, event, entry, now, **extra):
    """Append one private JSONL line per transition; rotated once at 1 MiB. Call while holding state_lock."""
    directory = queue_dir(state_path)
    path = directory / 'receipts.jsonl'
    _rotate_once(path)
    line = dict({'ts': iso_utc(now), 'event': event, 'id': entry['id'], 'label': entry['label'],
                 'tickets': entry['tickets']}, **extra)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, 'a') as handle:
            handle.write(json.dumps(line, sort_keys=True) + '\n')
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        return False  # the state change already happened; the caller reports it with receipt_ok=False
    return True


def _read_queue_entry(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('not a regular file')
        entry = json.loads(handle.read(65536))
    valid = (isinstance(entry, dict) and entry.get('version') == QUEUE_VERSION and entry.get('id') == path.stem
             and QUEUE_ID_RE.fullmatch(path.stem) and entry.get('state') in LIVE_STATES + TERMINAL_STATES
             and type(entry.get('seq')) is int and type(entry.get('bytes')) is int and entry['bytes'] > 0
             and isinstance(entry.get('label'), str) and LABEL_RE.fullmatch(entry['label'])
             and isinstance(entry.get('tickets'), list) and entry.get('harness') in HARNESSES
             and isinstance(entry.get('fingerprint'), str) and len(entry['fingerprint']) == 64
             and isinstance(entry.get('wait_expires'), str)
             and ('order' not in entry or (type(entry['order']) is int and 1 <= entry['order'] <= entry['seq']))
             and ('requeue_of' not in entry or (isinstance(entry['requeue_of'], str) and QUEUE_ID_RE.fullmatch(entry['requeue_of'])))
             and ('requeues' not in entry or (type(entry['requeues']) is int and 1 <= entry['requeues'] <= BACKFILL_REQUEUE_MAX))
             and entry.get('requeue_evidence', 'backfill-revoked') in ('backfill-revoked', 'backfill-lapsed')
             and entry.get('requeue_capable', True) is True
             and ('waiter' not in entry or (isinstance(entry['waiter'], dict) and type(entry['waiter'].get('pid')) is int
                                            and entry['waiter']['pid'] > 0 and isinstance(entry['waiter'].get('start_token'), str)
                                            and 0 < len(entry['waiter']['start_token']) <= 64))
             and (entry.get('grant') is None or (isinstance(entry['grant'], dict) and isinstance(entry['grant'].get('expires'), str)))
             and (entry['state'] != 'CLAIMED' or (isinstance(entry.get('holder'), dict) and type(entry['holder'].get('pid')) is int
                                                  and isinstance(entry['holder'].get('start_token'), str)
                                                  and ('workload' not in entry['holder'] or _valid_workload(entry['holder']['workload'], entry['holder']['pid']))
                                                  and _valid_declared({k: v for k, v in entry['holder'].items() if k == 'granted_jobs'}))))
    if not valid or not _valid_declared(entry):
        raise ValueError('wrong schema')
    return entry


# SPE-613: among ELIGIBLE backfill candidates, a worktree under this directory of the account home is picked first (rank 0, else 1).
# A code constant, not a flag: the rank never skips a floor, lane, budget, key, waiter or memory check, never reorders the head or an
# in-order grant, and only chooses between candidates that already qualified.
PRIORITY_WORKTREE_ROOT = ('Bryant-Developments', 'AI-agent-assembly')


def _priority_rank(entry):
    """0 when the entry's worktree is under account_home()/PRIORITY_WORKTREE_ROOT (real path, compared on path components so
    'AI-agent-assembly-x' does not match), else 1. Any failure reading either path ranks 1: no priority is ever assumed."""
    try:
        root = Path(os.path.realpath(account_home().joinpath(*PRIORITY_WORKTREE_ROOT))).parts
        tree = Path(os.path.realpath(entry['worktree'])).parts
    except (KeyError, TypeError, ValueError, OSError, RuntimeError):
        return 1
    return 0 if tree[:len(root)] == root else 1


def _queue_order(entry):
    """FIFO position: the inherited `order` of a backfill re-queue (SPE-176), else seq; seq breaks ties. Every ordering decision uses
    this key, so a replacement keeps its original place without ever reusing an id."""
    return (entry.get('order', entry['seq']), entry['seq'])


def _queued_after_grant(waiting, granted):
    """True when `waiting` is a backfill re-queue created after `granted` got its grant: an in-order grant made while the replacement
    did not exist yet did not overtake it. Only replacements qualify (for any other entry an earlier position means an earlier
    creation), and unparseable times count as overtaken (fail closed: the grant stays subject to the backfill rules)."""
    if 'requeue_of' not in waiting:
        return False
    try:
        return _parse_time(waiting['created']) > _parse_time(granted['grant']['at'])
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def _queue_entries(state_path):
    """Return (entries in FIFO order, problems). Unreadable files are reported and never deleted."""
    directory = queue_dir(state_path)
    entries, problems = [], []
    if not directory.exists():
        return entries, problems
    _refuse_symlinks(directory / 'x')
    for path in sorted(directory.glob('q*.json')):
        try:
            entries.append(_read_queue_entry(path))
        except (OSError, ValueError) as exc:
            problems.append('queue-entry-unreadable: %s: %s' % (path.name, exc))
    return sorted(entries, key=_queue_order), problems


def _write_queue_entry(state_path, entry):
    write_json_atomic(queue_dir(state_path) / (entry['id'] + '.json'), entry)


def _parse_time(text):
    moment = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if moment.tzinfo is None:
        raise ValueError('time has no timezone')
    return moment


def _read_small_json(path, limit=4096):
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('not a regular file')
        return json.loads(handle.read(limit))


def _queue_salt(state_path):
    """Per-store random salt so a digest of a low-entropy argv cannot be brute-forced from an entry file. Under the lock."""
    path = queue_dir(state_path) / 'fingerprint.salt'
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, 'w') as handle:
            handle.write(secrets.token_hex(32))
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError:
        pass
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('salt is not a regular file')
        salt = handle.read(256)
    if len(salt) < 32:
        raise ValueError('salt is too short')
    return salt


def _fingerprint(salt, repo, worktree, tickets, argv, nbytes, declared=None):
    """Salted digest of the job. `declared` (class, mem_bytes, cpu_slots, test_threads) joins the digest only when something was
    declared, so a legacy entry's fingerprint is byte-identical to what it was before SPE-150 PR3."""
    material = {'repo': repo, 'worktree': worktree, 'tickets': sorted(tickets), 'argv': list(argv), 'bytes': nbytes}
    if declared and any(value is not None for value in declared):
        material['declared'] = list(declared)
    canonical = json.dumps(material, sort_keys=True, separators=(',', ':'))
    return hmac.new(salt, canonical.encode(), hashlib.sha256).hexdigest()


def _entry_lapsed(entry, now):
    """True when a waiting entry's wait limit or a grant's window has passed (read-only; advance records the expiry)."""
    try:
        if entry['state'] == 'GRANTED':
            return _parse_time(entry['grant']['expires']) <= now
        if entry['state'] in ('QUEUED', 'ELIGIBLE'):
            return _parse_time(entry['wait_expires']) <= now
    except (KeyError, ValueError, TypeError):
        return False  # unparseable stays counted (fail closed)
    return False


def _claimed_orphans(entries, live, token_fn, table_fn=None, state_path=None):
    """CLAIMED entries whose reservation file is gone (explicit `release` while the job runs) but whose holder is not
    finished. They keep occupying a lane and their bytes: a deleted file is not evidence the job stopped. A holder is
    finished only by holder_status: unresolved (uninspectable, or workload still running behind a gone wrapper) stays counted."""
    held = {(r['label'], r['pid']) for r in live}
    orphans = []
    for entry in entries:
        if entry['state'] != 'CLAIMED' or (entry['label'], entry['holder']['pid']) in held:
            continue
        holder = entry['holder']
        status = holder_status(holder['pid'], holder['start_token'], holder.get('workload'), token_fn, table_fn)
        if status.state != 'exited':
            orphans.append(entry)
            _persist_holder_workload(state_path, entry, status.workload)
    return orphans


def _requeue_evidence(state_path, qid):
    """'backfill-revoked' or 'backfill-lapsed' when the receipts show that qid's backfilled grant ended without a claim, else None.

    Durable evidence the scheduler already writes: a `backfill` receipt, then `backfill-revoked` (claim-time revoke), or `expired` with
    was=GRANTED (the shortened window lapsed), and never `claimed`. Both the live log and its one rotated backup are read; anything
    missing or unreadable yields None, so the job loses its position rather than invents one."""
    events = []
    directory = queue_dir(state_path)
    for path in (directory / 'receipts.jsonl.1', directory / 'receipts.jsonl'):
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(descriptor, 'rb') as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    continue
                raw = handle.read(4 * RECEIPT_ROTATE_BYTES).decode('utf-8', 'replace')
        except OSError:
            continue
        for text in raw.splitlines():
            try:
                line = json.loads(text)
            except ValueError:
                continue
            if isinstance(line, dict) and line.get('id') == qid:
                events.append(line)
    names = [line.get('event') for line in events]
    if 'claimed' in names or 'backfill' not in names:
        return None
    after = events[len(names) - 1 - names[::-1].index('backfill'):]
    if any(line.get('event') == 'backfill-revoked' for line in after):
        return 'backfill-revoked'
    if any(line.get('event') == 'expired' and line.get('was') == 'GRANTED' for line in after):
        return 'backfill-lapsed'
    return None


def _requeue_refusal(old, entries, fingerprint, session_id, waiter, state_path):
    """(None, evidence) when `old` may be replaced at its own FIFO position, else (reason, None). Judged under the lock: the caller must
    be the same job, session and live waiter, and the entry must have lost a backfilled grant and not have been replaced already."""
    if old is None:
        return 'no such queue entry', None
    if old['state'] != 'EXPIRED':
        return 'is %s, not EXPIRED' % old['state'], None
    if old['fingerprint'] != fingerprint or old.get('session_id') != session_id:
        return 'belongs to a different job or session', None
    if waiter is None or old.get('waiter') != waiter:
        return 'was queued by a different waiter (pass the same --waiter-pid)', None
    replaced = next((e['id'] for e in entries if e.get('requeue_of') == old['id']), None)
    if replaced:
        return 'was already re-queued as %s' % replaced, None
    if old.get('requeues', 0) >= BACKFILL_REQUEUE_MAX:
        return 'reached the re-queue limit of %d' % BACKFILL_REQUEUE_MAX, None
    evidence = _requeue_evidence(state_path, old['id'])
    if evidence is None:
        return 'did not lose a backfilled grant (no backfill-revoked or unclaimed backfill lapse on record)', None
    return None, evidence


def queue_enqueue(state_path, label, tickets, repo, worktree, harness, session_id, nbytes, argv, again=False, now=None,
                  wait_s=QUEUE_WAIT_S, declared=None, waiter_pid=None, token_fn=None, owner_fn=process_owner,
                  ancestor_fn=None, requeue_of=None, requeue_capable=False):
    """Add one durable entry, or return the live one with the same fingerprint. Never stores argv.

    waiter_pid (SPE-176) names the supervising wrapper that will claim the entry. It must be a live process of this user that is this
    process, its parent or one of its ancestors, so a session cannot declare an unrelated process as its waiter. Its pid and start
    token are stored; once that process is provably gone, queue advance cancels the entry. Without it nothing is ever auto-cancelled.

    requeue_of (SPE-176) names an EXPIRED entry of this same job, session and waiter whose backfilled grant was revoked or lapsed
    unclaimed (_requeue_refusal). The new entry gets a fresh id and seq but inherits that entry's FIFO position (`order`)."""
    now = now or datetime.now(timezone.utc)
    bad = None
    if not (isinstance(label, str) and LABEL_RE.fullmatch(label)):
        bad = 'label'
    elif not (isinstance(tickets, list) and 1 <= len(tickets) <= 8
              and all(isinstance(t, str) and TICKET_RE.fullmatch(t) for t in tickets)):
        bad = 'tickets'
    elif harness not in HARNESSES:
        bad = 'harness'
    elif not (isinstance(session_id, str) and SESSION_RE.fullmatch(session_id)):
        bad = 'session-id'
    elif not (type(nbytes) is int and nbytes > 0):
        bad = 'bytes'
    elif not (isinstance(argv, list) and 1 <= len(argv) <= 64 and all(isinstance(a, str) and '\0' not in a for a in argv) and argv[0]):
        bad = 'argv'
    elif not (isinstance(repo, str) and 0 < len(repo) <= 200):
        bad = 'repo'
    elif not (type(wait_s) is int and 0 < wait_s <= QUEUE_WAIT_S):
        bad = 'wait'
    elif not (isinstance(worktree, str) and os.path.isabs(worktree) and os.path.isdir(worktree)):
        bad = 'worktree'
    elif declared and not (isinstance(declared, dict) and set(declared) <= set(WORKLOAD_FIELDS) and _valid_declared(declared)):
        bad = 'workload'
    elif waiter_pid is not None and not (type(waiter_pid) is int and 0 < waiter_pid < MAX_PID):
        bad = 'waiter-pid'
    elif requeue_of is not None and not (isinstance(requeue_of, str) and QUEUE_ID_RE.fullmatch(requeue_of) and again):
        bad = 'requeue-of (a queue id, with --again)'
    if bad:
        return {'ok': False, 'reason': 'invalid-request: %s is missing or out of range' % bad}
    if _is_maintenance(declared):
        _, matched, why = maintenance_match(argv, now)
        if why:
            return {'ok': False, 'reason': 'invalid-request: maintenance: ' + why}
        if nbytes != 1 or declared.get('excl_keys') != [maintenance_key(matched)]:
            return {'ok': False, 'reason': 'invalid-request: maintenance: --bytes 1 and the allowlisted exclusion key are required'}
        wait_s = min(wait_s, MAINTENANCE_WAIT_S)   # a waiting maintenance entry holds same-key entries back, so its wait is bounded
    waiter = None
    if waiter_pid is not None:
        waiter, why = _waiter_identity(waiter_pid, token_fn or waiter_token, owner_fn, ancestor_fn)
        if why:
            return {'ok': False, 'reason': 'invalid-request: waiter-pid %s' % why}
    real_worktree = os.path.realpath(worktree)
    try:
        with state_lock(state_path):
            _queue_prepare(state_path)
            entries, problems = _queue_entries(state_path)
            if problems:
                return {'ok': False, 'reason': problems[0]}
            try:
                salt = _queue_salt(state_path)
            except ValueError as exc:
                return {'ok': False, 'reason': 'queue-salt-unreadable: %s; remove queue/fingerprint.salt only when no entry is live '
                                               '(a new salt stops dedupe of existing entries)' % exc}
            fingerprint = _fingerprint(salt, repo, real_worktree, tickets, argv, nbytes, _declared(declared or {}))
            for entry in entries:
                if entry['fingerprint'] != fingerprint:
                    continue
                if entry['state'] in LIVE_STATES and not _entry_lapsed(entry, now):
                    if entry.get('session_id') != session_id:
                        return {'ok': False, 'reason': 'this job is already queued as %s by another session (%s)' % (
                            entry['id'], entry['label'])}
                    if requeue_of is not None and entry.get('requeue_of') != requeue_of:
                        # A re-queue may only return its own replacement. Any other live entry of this job (an ordinary duplicate queued
                        # next to an expired one) is refused, so a wrapper never adopts an entry another wrapper waits on.
                        return {'ok': False, 'reason': 'not-requeueable: %s; this job is already live as %s, which is not its replacement'
                                                       % (requeue_of, entry['id'])}
                    out = {'ok': True, 'id': entry['id'], 'reason': 'already queued as %s' % entry['id'], 'existing': True}
                    if requeue_of is not None:
                        out.update(requeue_of=requeue_of, order=entry.get('order'), evidence=entry.get('requeue_evidence'))
                    return out
                if entry['state'] in LIVE_STATES:
                    continue  # lapsed: advance will record the expiry; a fresh entry may be queued
                if entry['state'] == 'RELEASED' and not again:
                    return {'ok': False, 'reason': '%s already ran this job (RELEASED); pass --again to queue it again' % entry['id']}
                if entry['state'] in ('CANCELLED', 'EXPIRED') and not again:
                    return {'ok': False, 'reason': '%s was %s; pass --again to queue it again' % (entry['id'], entry['state'])}
            inherited = {}
            if requeue_of is not None:
                old = next((e for e in entries if e['id'] == requeue_of), None)
                why, evidence = _requeue_refusal(old, entries, fingerprint, session_id, waiter, state_path)
                if why:
                    return {'ok': False, 'reason': 'not-requeueable: %s %s' % (requeue_of, why)}
                inherited = {'order': _queue_order(old)[0], 'requeue_of': old['id'], 'requeues': old.get('requeues', 0) + 1,
                             'requeue_evidence': evidence}
                if old.get('requeue_capable') is True:
                    inherited['requeue_capable'] = True
            seq_path = queue_dir(state_path) / 'seq.json'
            floor = 1 + max([e['seq'] for e in entries] or [0])
            try:
                seq = _read_small_json(seq_path)['next']
                if type(seq) is not int or seq < 1:
                    raise ValueError('bad counter')
            except FileNotFoundError:
                seq = floor
            except (OSError, ValueError, KeyError, TypeError) as exc:
                return {'ok': False, 'reason': 'queue-entry-unreadable: seq.json: %s' % exc}
            seq = max(seq, floor)  # a rewound counter must never reuse an id
            if seq > 999999:
                return {'ok': False, 'reason': 'queue-full: sequence exhausted'}
            entry = {'version': QUEUE_VERSION, 'id': 'q%06d' % seq, 'seq': seq, 'label': label, 'state': 'QUEUED',
                     'tickets': list(tickets), 'repo': repo, 'worktree': real_worktree, 'harness': harness,
                     'session_id': session_id, 'owner_uid': os.getuid(), 'bytes': nbytes, 'fingerprint': fingerprint,
                     'created': iso_utc(now), 'wait_expires': iso_utc(now + timedelta(seconds=wait_s)), 'grant': None,
                     'lane_protocol': LANE_PROTOCOL}
            entry.update({k: v for k, v in (declared or {}).items() if k != 'created'})  # the entry already has `created`
            if waiter:
                entry['waiter'] = waiter
            entry.update(inherited)
            if requeue_capable is True:
                # SPE-176: the waiter re-queues a lost backfilled grant itself, so only such an entry may be backfilled. Additive and
                # absent on older entries; not part of the fingerprint or the grant object.
                entry['requeue_capable'] = True
            if (queue_dir(state_path) / (entry['id'] + '.json')).exists():
                return {'ok': False, 'reason': 'queue-entry-unreadable: %s already exists' % entry['id']}
            write_json_atomic(seq_path, {'next': seq + 1})  # counter first: a crash leaves a gap, never a reused id
            _write_queue_entry(state_path, entry)
            extra = dict(inherited, evidence=evidence) if inherited else {}
            receipt_ok = _queue_receipt(state_path, 'enqueued', entry, now, **extra)
            ahead = sum(1 for e in entries if e['state'] in WAITING_STATES and not _entry_lapsed(e, now) and _queue_order(e) < _queue_order(entry))
            out = {'ok': True, 'id': entry['id'], 'receipt_ok': receipt_ok, 'reason': 'queued as %s (position %d)' % (entry['id'], 1 + ahead)}
            if inherited:
                out.update(requeue_of=old['id'], order=inherited['order'], evidence=evidence)
            return out
    except StateError as exc:
        return {'ok': False, 'reason': '%s: %s' % (exc.kind, exc)}
    except OSError as exc:
        return {'ok': False, 'reason': 'state-unwritable: %s' % exc}


def _waiter_identity(pid, token_fn, owner_fn, ancestor_fn):
    """({'pid', 'start_token'}, None) for a live same-user process that is us, our parent or an ancestor; else (None, reason)."""
    if pid <= 1:
        return None, 'is not a supervising process'
    try:
        token = token_fn(pid)
        owner = owner_fn(pid) if token is not None else None
    except ReservationError as exc:
        return None, 'cannot be verified: %s' % exc
    if token is None:
        return None, 'is not a running process'
    if owner != os.getuid():
        return None, 'is not run by this user'
    related = ancestor_fn(pid) if ancestor_fn else (pid == os.getpid() or _is_strict_ancestor(pid))
    if not related:
        return None, 'must be this command, its parent or an ancestor (the supervising wrapper)'
    return {'pid': pid, 'start_token': token}, None


def _waiter_gone(entry, token_fn):
    """True only when the entry's waiter process is provably gone (no such pid, or a reused pid with a new start token).
    No waiter, a live waiter and an uninspectable one are all False: never cancel on doubt."""
    waiter = entry.get('waiter')
    if not waiter:
        return False
    try:
        current = token_fn(waiter['pid'])
    except (ReservationError, OSError, subprocess.SubprocessError):
        return False
    return current is None or current != waiter['start_token']


def _drop_marker(state_path, qid):
    try:
        (queue_dir(state_path) / 'granted' / qid).unlink()
    except FileNotFoundError:
        pass


def _has_waiting(state_path):
    """Read-only, unlocked: is any entry waiting for a lane? Only then is a host sample worth taking for the shadow budget."""
    try:
        return any(e['state'] in ('QUEUED', 'ELIGIBLE') for e in _queue_entries(state_path)[0])
    except (StateError, OSError):
        return False


def _has_normal_waiting(state_path):
    """Read-only, unlocked: is a Normal-tier entry waiting? Without one the second pass is skipped, so an idle tier adds no `ps` or lock."""
    try:
        return any(e['state'] in ('QUEUED', 'ELIGIBLE') and _is_normal(e) for e in _queue_entries(state_path)[0])
    except (StateError, OSError):
        return False


def queue_advance(state_path, free_fn=measure_free_bytes, now=None, token_fn=process_token, grant_s=QUEUE_GRANT_S, table_fn=None,
                  host_fn=None, memory_fn=None, waiter_token_fn=None, normal_memory_fn=None):
    """_queue_advance, then a measurement sample per reservation holder outside the lock. host_fn feeds the resource budget.

    memory_fn (the CLI passes the SPE-117 gate) makes a grant conditional on the memory gate admitting: a grant that queue_claim
    would then refuse only holds a lane for its whole window and lapses unclaimed, consuming the queue without starting anything.
    The gate takes 10 s or more, so it runs outside the lock and only when a grant is otherwise possible (first pass finds the head
    grantable and returns grant_pending; second pass applies the verdict). A refusal leaves every entry QUEUED in FIFO order."""
    caller_now, now = now, now or datetime.now(timezone.utc)
    host = _host_or_error(host_fn) if host_fn is not None and _has_waiting(state_path) else None
    seen = {}

    def free():
        seen['free'] = free_fn()
        return seen['free']

    out = _queue_advance(state_path, free, now, token_fn, grant_s, table_fn, host, memory='probe' if memory_fn else None,
                         waiter_token_fn=waiter_token_fn)
    if memory_fn and out.pop('grant_pending', False):
        admitted, why = memory_fn()
        first = out
        out = _queue_advance(state_path, free, datetime.now(timezone.utc) if caller_now is None else now, token_fn, grant_s, table_fn, host,
                             memory=(bool(admitted), why), waiter_token_fn=waiter_token_fn)
        for key in ('expired', 'released', 'cancelled'):
            out[key] = first[key] + out[key]
    # SPE-615: the Normal tier is a second pass with its own memory verdict (no heavy-lane veto), run whatever the heavy head did, so a
    # blocked heavy head never holds back an eligible Normal entry.
    nmem = normal_memory_fn or memory_fn
    normal_out = {'granted': [], 'reason': 'ok'} if not _has_normal_waiting(state_path) else _queue_advance(state_path, free, now, token_fn, grant_s, table_fn, host, memory='probe' if nmem else None,
                                waiter_token_fn=waiter_token_fn, tier_pass='normal')
    if nmem and normal_out.pop('grant_pending', False):
        admitted, why = nmem()
        normal_out = _queue_advance(state_path, free, datetime.now(timezone.utc) if caller_now is None else now, token_fn, grant_s, table_fn,
                                    host, memory=(bool(admitted), why), waiter_token_fn=waiter_token_fn, tier_pass='normal')
    for key in ('granted', 'expired', 'released', 'cancelled'):
        out[key] = list(out[key]) + [q for q in normal_out.get(key, []) if q not in out[key]]
    if normal_out['granted']:
        out['normal_granted'] = list(normal_out['granted'])
    elif normal_out['reason'] != 'ok':
        out['normal_reason'] = normal_out['reason']
    _measure(state_path, 'advance', seen.get('free'), now)
    _end_released_runs(state_path, out.get('released') or (), seen.get('free'), now)
    return out


def _end_released_runs(state_path, released_ids, free_bytes, now):
    """Write the run-end measurement line for each queue entry this advance recorded as RELEASED. The legacy release() is the only
    other writer, and queued runs never pass through it, so before this the log held no end line at all. Observational: never raises."""
    global MEASUREMENT_FAILURES
    try:
        wanted = set(released_ids)
        if not wanted:
            return
        for entry in _queue_entries(state_path)[0]:
            holder = entry.get('holder')
            if entry['id'] in wanted and isinstance(holder, dict) and isinstance(entry.get('label'), str):
                _end_measurement(state_path, {'label': entry['label'], 'pid': holder.get('pid'),
                                              'start_token': holder.get('start_token'), 'queue_id': entry['id'],
                                              'class': entry.get('class')}, free_bytes, now)
    except Exception:
        MEASUREMENT_FAILURES += 1


def _queue_advance(state_path, free_fn, now, token_fn, grant_s, table_fn=None, host=None, memory=None, waiter_token_fn=None,
                   tier_pass='heavy'):
    """One advance step under the lock: expire lapsed grants and waits, then grant the first in line if a lane is free.

    A lane is occupied by a live reservation (including one past its time limit or unverifiable) and by an unclaimed,
    unlapsed grant. Nothing here ever signals or releases a holder.
    """
    now = now or datetime.now(timezone.utc)
    out = {'granted': [], 'expired': [], 'eligible': [], 'released': [], 'cancelled': [], 'reason': 'ok'}
    if not (type(grant_s) is int and 0 < grant_s <= QUEUE_MAX_GRANT_S):
        out['reason'] = 'invalid-request: grant window out of range'
        return out
    # One waiter `ps` per process for this pass: the waiter-gone sweep and every backfill candidate would otherwise each fork their own
    # (holder checks keep their own calls: each one must fail closed on its own reading).
    waiter_fn = _per_pass_memo(waiter_token_fn or waiter_token)
    try:
        with state_lock(state_path):
            if not queue_dir(state_path).exists():
                return out
            _queue_prepare(state_path)
            entries, problems = _queue_entries(state_path)
            if problems:
                out['reason'] = problems[0]
                return out
            result = _evaluate_locked(None, state_path, free_fn, now)
            if result['tier'] is None:
                out['reason'] = result['reason']
                return out
            live, res_problems = live_reservations(state_path, now, token_fn, table_fn)
            if res_problems:
                out['reason'] = res_problems[0]
                return out
            for entry in entries:
                if entry['state'] != 'CLAIMED':
                    continue
                holder = entry['holder']
                status = holder_status(holder['pid'], holder['start_token'], holder.get('workload'), token_fn, table_fn)
                if status.state != 'exited':
                    _persist_holder_workload(state_path, entry, status.workload)
                    continue  # alive, or unresolved (uninspectable / workload still running): the lane stays occupied
                evidence, alive = status.evidence, False
                entry['state'] = 'RELEASED'
                entry['release'] = {'at': iso_utc(now), 'evidence': evidence, 'holder_alive': alive}
                _write_queue_entry(state_path, entry)
                _queue_receipt(state_path, 'released', entry, now, evidence=evidence, holder_alive=alive)
                out['released'].append(entry['id'])
            for entry in entries:
                try:
                    lapsed = (entry['state'] == 'GRANTED' and _parse_time(entry['grant']['expires']) <= now) or (
                        entry['state'] in ('QUEUED', 'ELIGIBLE') and _parse_time(entry['wait_expires']) <= now)
                except ValueError as exc:
                    out['reason'] = 'queue-entry-unreadable: %s: %s' % (entry['id'], exc)
                    return out
                if lapsed:
                    was = entry['state']
                    entry['state'] = 'EXPIRED'
                    _write_queue_entry(state_path, entry)
                    _drop_marker(state_path, entry['id'])
                    _queue_receipt(state_path, 'expired', entry, now, was=was)
                    out['expired'].append(entry['id'])
            for entry in entries:
                # SPE-176: a waiter that is provably gone will never claim; free its place (and a granted lane) now. A CLAIMED entry
                # is not in WAITING_STATES and is left to the holder rules above.
                if entry['state'] in WAITING_STATES and _waiter_gone(entry, waiter_fn):
                    was = entry['state']
                    entry['state'] = 'CANCELLED'
                    _write_queue_entry(state_path, entry)
                    _drop_marker(state_path, entry['id'])
                    _queue_receipt(state_path, 'cancelled', entry, now, was=was, evidence='waiter-exited')
                    out['cancelled'].append(entry['id'])
            # SPE-217: maintenance entries never enter the ordinary FIFO: they are granted by the pre-pass below, take no lane, and only
            # their same-key ordinary entries are held back while they wait or run.
            maintenance = [e for e in entries if _is_maintenance(e)]
            waiting = [e for e in entries if e['state'] in ('QUEUED', 'ELIGIBLE') and not _is_maintenance(e) and not _is_normal(e)]
            normal_waiting = sorted((e for e in entries if e['state'] in ('QUEUED', 'ELIGIBLE') and _is_normal(e)), key=_queue_order)
            granted = [e for e in entries if e['state'] == 'GRANTED']
            maintenance_waiting = [e for e in maintenance if e['state'] in ('QUEUED', 'ELIGIBLE')]
            if tier_pass == 'normal':
                return _normal_pass(state_path, out, result, live, entries, waiting, normal_waiting, now, host, memory, token_fn, table_fn,
                                    grant_s)
            if not waiting and not maintenance_waiting:
                _drop_loss_baseline(state_path)   # no waiting head: the baseline of the last one is finished
                return out
            orphans = _claimed_orphans(entries, live, token_fn, table_fn, state_path)
            # Maintenance holders are charged to the memory budget and the reserved bytes, but occupy no heavy lane.
            in_use = sum(1 for record in live + granted + orphans if not _is_maintenance(record) and not _is_normal(record))   # Normal jobs hold no heavy lane
            reserved = sum(r['bytes'] for r in live) + sum(e['bytes'] for e in orphans) + sum(e['bytes'] for e in granted)
            normal_held = sum(1 for record in live + granted + orphans if _is_normal(record))   # the first heavy lane beside them still needs the budget
            backfill = None   # set at the pivot when bounded backfill applies (ADR 0017 revision 9)
            maintenance_granted = set()

            def grant(nxt, backfilled=False, maintenance_job=False):
                nonlocal in_use, reserved
                window = min(grant_s, QUEUE_MAX_GRANT_S if 'waiter' in nxt else HANDOFF_GRANT_S)   # once per entry: grant, marker, receipt
                if backfilled or maintenance_job:
                    window = min(window, BACKFILL_GRANT_S)
                nxt['state'] = 'GRANTED'
                # The grant object is exactly {at, expires}: a hand-off consumer validates it as a closed key set (the HORO-2139 executor
                # refused a grant with two extra keys on 2026-11-19 and its waiter died). The runner stamp goes in the receipt only.
                nxt['grant'] = {'at': iso_utc(now), 'expires': iso_utc(now + timedelta(seconds=window))}
                stamp = {'runner': {'protocol': RUNNER_PROTOCOL, 'checkout': Path(__file__).resolve().parent.parent.name},
                         'memory_gate': 'admitted' if type(memory) is tuple else 'not-asked'}
                _write_queue_entry(state_path, nxt)
                marker = queue_dir(state_path) / 'granted' / nxt['id']
                write_json_atomic(marker, {'id': nxt['id'], 'label': nxt['label'], 'tickets': nxt['tickets'],
                                           'expires': nxt['grant']['expires']})
                _queue_receipt(state_path, 'granted', nxt, now, expires=nxt['grant']['expires'], tier=result['tier'],
                               runner=stamp['runner'], memory_gate=stamp['memory_gate'], **({'maintenance': True} if maintenance_job else {}))
                out['granted'].append(nxt['id'])
                granted.append(nxt)
                if not maintenance_job:
                    in_use += 1
                reserved += nxt['bytes']

            # SPE-217: grant the oldest waiting maintenance entry when it cannot touch anything that is running or about to run. Only
            # its own exclusion key matters (no lane, no byte floor), plus the disk latch and the memory gate every grant needs.
            oldest = min((e for e in maintenance_waiting if _maintenance_entry_ok(e, now)), key=_queue_order, default=None)   # a stale entry never blocks a valid one
            if (oldest is not None and not result['latch'] and _maintenance_entry_ok(oldest, now)
                    and not any(e['state'] in ('GRANTED', 'CLAIMED') for e in maintenance)):
                key_ids = _excl_id_set(oldest)
                clash = (any(_maintenance_clash(key_ids, record) for record in live)
                         or any(_maintenance_clash(key_ids, e) for e in entries if e['state'] in ('GRANTED', 'CLAIMED')))
                if not clash:
                    if memory == 'probe':
                        out['grant_pending'] = True   # the memory gate runs outside the lock, then the final pass re-derives everything
                        return out
                    if type(memory) is tuple and not memory[0]:
                        out['reason'] = 'memory-gate: %s' % memory[1]
                    else:
                        grant(oldest, maintenance_job=True)
                        maintenance_granted.add(oldest['id'])
            # Ordinary entries that share a key with a waiting or running maintenance entry are held back (bounded: a waiting
            # maintenance entry lapses after MAINTENANCE_WAIT_S). Everything else keeps strict FIFO.
            drain_keys = set()
            for e in maintenance:
                if e['state'] in ('GRANTED', 'CLAIMED') or (e['state'] in ('QUEUED', 'ELIGIBLE') and _maintenance_entry_ok(e, now)):
                    drain_keys |= _excl_id_set(e)
            if not waiting:
                _drop_loss_baseline(state_path)
                return out
            first = waiting[0]
            lanes = lanes_for(result['tier'], result['latch'], first)
            if lanes == 0:
                if first['state'] != 'ELIGIBLE':
                    first['state'] = 'ELIGIBLE'
                    _write_queue_entry(state_path, first)
                    _queue_receipt(state_path, 'eligible', first, now, tier=result['tier'])
                out['eligible'].append(first['id'])
                out['reason'] = 'no heavy lane at tier %s' % result['tier']
                return out
            drained_keys = set()
            pick = [None, []]   # SPE-613: [(qualifier, verdict, rank) to grant, the qualifiers it outranked]

            def scan(candidates):
                """Evaluate later entries in FIFO order as backfill candidates (the keys of each join the skipped set) and hold the best one:
                the lowest _priority_rank, the oldest among equals. True when the pass must return now (shadow mode reached its cap)."""
                nonlocal in_use, reserved
                drained = set()
                for cand in candidates:
                    if (drain_keys | drained_keys | drained) & _excl_id_set(cand):
                        drained |= _excl_id_set(cand)
                        backfill['keys'] |= _excl_id_set(cand)
                        continue
                    if pick[0] is not None:
                        # One qualifier is held: a later entry can only beat it by a better rank, so everything else is left unevaluated
                        # (its keys still hold every later same-key entry behind it) and an AASM pick ends the scan.
                        if pick[0][2] == 0:
                            break
                        if _priority_rank(cand) != 0:
                            backfill['keys'] |= _excl_id_set(cand)
                            continue
                    verdict = _backfill_candidate(state_path, cand, backfill, host, result, live, orphans, granted, entries, now, in_use,
                                                  reserved, lanes, waiter_fn)
                    if verdict == 'stop':
                        break
                    if verdict is None:
                        continue
                    if not BACKFILL_ENABLED:
                        # The shadow never runs the SPE-117 memory-admission check: that check writes the shared latch state, so asking it
                        # would let a disabled feature change live admission. The band and memory projection of _protects_head apply.
                        if not _recent_backfill_shadow(queue_dir(state_path) / 'receipts.jsonl', backfill['pivot'], cand['id'], now):
                            _queue_receipt(state_path, 'backfill-shadow', cand, now, memory_gate='not-asked', **verdict)
                        out['backfill_shadow'].append(cand['id'])
                        # Judge a later shadow candidate beside this one, exactly as the enabled pass would after granting it.
                        shadow = dict(cand, state='GRANTED', grant={'at': iso_utc(now), 'expires': iso_utc(now + timedelta(seconds=BACKFILL_GRANT_S))})
                        granted.append(shadow)
                        in_use += 1
                        reserved += cand['bytes']
                        backfill['keys'] |= _excl_id_set(cand)
                        backfill['taken'] += 1
                        if backfill['in_flight'] + backfill['taken'] >= BACKFILL_MAX:
                            return True
                        continue
                    backfill['keys'] |= _excl_id_set(cand)
                    rank = _priority_rank(cand)
                    if pick[0] is None or rank < pick[0][2]:
                        if pick[0] is not None:
                            pick[1].append(pick[0][0])
                        pick[0] = (cand, verdict, rank)
                return False

            ordinary_granted = lambda: [qid for qid in out['granted'] if qid not in maintenance_granted]

            # First in, first out: grant the head, then try the next with the budget recomputed beside the new grant, and stop at the
            # first entry that does not fit (the pivot). A later entry overtakes it only through bounded backfill: the pivot is blocked
            # solely by an exclusion key a claimed running job holds, the candidate shares no key with the pivot or any skipped entry,
            # passes every lane check and leaves room for the pivot once its blocker releases (_backfill_candidate).
            for i, nxt in enumerate(waiting):
                if (drain_keys | drained_keys) & _excl_id_set(nxt):
                    # Held back, but only this key: the entry is skipped (it is never a pivot) and later entries on the same key cannot
                    # overtake it; entries on other keys keep being granted in order.
                    drained_keys |= _excl_id_set(nxt)
                    if backfill is not None:
                        backfill['keys'] |= _excl_id_set(nxt)
                    if out['reason'] == 'ok':
                        out['reason'] = 'maintenance-drain: %s waits for the maintenance job on its exclusion key' % nxt['id']
                    continue
                if backfill is not None:
                    if scan(waiting[i:]):
                        return out
                    # Grant the held qualifier, then (BACKFILL_MAX > 1) scan what is left beside it, as each earlier grant was followed by
                    # the next entry. At the shipped cap of 1 this is exactly one pick per pass.
                    while pick[0] is not None:
                        chosen, verdict, _ = pick[0]
                        if memory == 'probe':
                            out['grant_pending'] = True   # the final pass re-derives the whole decision from scratch
                            return out
                        if type(memory) is tuple and not memory[0]:
                            out['reason'] = 'memory-gate: %s' % memory[1]
                            _log_backfill_decision(state_path, backfill, chosen, now, 'refused', 'memory-gate')
                            return out
                        for loser in pick[1]:
                            _log_backfill_decision(state_path, backfill, loser, now, 'refused', 'outranked')
                        _queue_receipt(state_path, 'backfill', chosen, now, **verdict)
                        _log_backfill_decision(state_path, backfill, chosen, now, 'granted', 'qualified')
                        grant(chosen, backfilled=True)
                        out['backfilled'].append(chosen['id'])
                        backfill['keys'] = _excl_id_set(backfill['head']) | _excl_id_set(chosen)
                        backfill['taken'] += 1
                        pick[0], pick[1] = None, []
                        if backfill['in_flight'] + backfill['taken'] >= BACKFILL_MAX:
                            return out
                        if scan([e for e in waiting[i:] if e['state'] in ('QUEUED', 'ELIGIBLE')]):
                            return out
                    return out
                floor = effective_floor(nxt, [r for r in live + granted + orphans if not _is_maintenance(r)])
                floor_ok = result['free_bytes'] - reserved - nxt['bytes'] >= floor
                budget = None
                if host is not None:
                    budget = _shadow_site(host, 'advance', nxt['label'], lambda: (
                        budget_holders(live, orphans, granted, now), budget_request(nxt, nxt['bytes'], nxt['label'])), result['tier'],
                                          result['free_bytes'], reserved, True)
                budget_why = _lane_refusal(budget, in_use, result['free_bytes'], reserved, nxt['bytes'], nxt,
                                           running=in_use + normal_held) if in_use < lanes else None
                _mark_enforced(budget, in_use < lanes and floor_ok and not budget_why)
                if budget is not None:
                    out['budget'] = budget
                    if memory != 'probe':   # the probe pass repeats in the final pass: one receipt per decision, not two
                        _budget_receipt(state_path, nxt, now, budget)
                if in_use >= lanes or not floor_ok or budget_why:
                    if ordinary_granted():
                        return out   # a pass that granted in order never also backfills: the pivot is always the oldest waiting entry
                    out['reason'] = ('lane occupied' if in_use >= lanes else
                                     'over-capacity: %.1f GiB free, %.1f GiB reserved, %.1f GiB requested for %s, floor %s' % (
                                         result['free_bytes'] / GIB, reserved / GIB, nxt['bytes'] / GIB, nxt['id'], floor_text(floor))
                                     if not floor_ok else budget_why)
                    loss_baseline = _loss_baseline_sync(state_path, nxt, result['free_bytes'], reserved, now)
                    blockers, why = _excl_only_blockers(budget, in_use, lanes, floor_ok, result['free_bytes'], reserved, nxt, live, entries)
                    floor_only = False
                    if blockers is None:
                        blockers = _floor_only_blockers(budget, in_use, lanes, floor_ok, result['free_bytes'], nxt)
                        floor_only = blockers is not None
                    if blockers is None:
                        if why:   # the head waits on a key whose holder cannot be trusted to release it: say so instead of stalling silently
                            _log_backfill_decision(state_path, {'pivot': nxt['id'], 'blockers': [], 'in_flight': 0, 'taken': 0}, nxt, now,
                                                   'refused', 'blocker-disqualified', {'blocker_why': why})
                        return out
                    # Overtakers already in flight, from durable states alone: a GRANTED or CLAIMED entry queued after the oldest waiting
                    # one got its lane by backfill. Read under the lock, so concurrent pollers can never exceed BACKFILL_MAX together.
                    in_flight = sum(1 for e in entries if e['state'] in ('GRANTED', 'CLAIMED') and _queue_order(e) > _queue_order(nxt)
                                    and not _queued_after_grant(nxt, e) and not _is_maintenance(e))
                    out.update(head_reason=out['reason'], backfilled=[], backfill_shadow=[])
                    backfill = {'pivot': nxt['id'], 'head': nxt, 'blockers': blockers, 'keys': _excl_id_set(nxt),
                                'in_flight': in_flight, 'taken': 0, 'floor_only': floor_only, 'loss_baseline': loss_baseline}
                    if in_flight >= BACKFILL_MAX:
                        behind = waiting[waiting.index(nxt) + 1:]
                        if behind:   # the entry backfill would have tried first
                            _log_backfill_decision(state_path, backfill, behind[0], now, 'refused', 'in-flight-cap')
                        return out
                    continue
                _drop_loss_baseline(state_path, nxt['id'])   # the head fits: its floor-blocked wait, and the baseline counted against it, are over
                if memory == 'probe':
                    out['grant_pending'] = True   # the head fits: the caller asks the memory gate outside the lock, then calls again
                    return out
                if type(memory) is tuple and not memory[0] and not ordinary_granted():
                    out['reason'] = 'memory-gate: %s' % memory[1]
                    return out
                grant(nxt)
            return out
    except StateError as exc:
        out['reason'] = '%s: %s' % (exc.kind, exc)
        return out
    except OSError as exc:
        out['reason'] = 'state-unwritable: %s' % exc
        return out


NORMAL_HEAD_WAIT_S = 1800


def _head_starved(head, held, now, lanes):
    """True when the oldest waiting heavy entry has waited longer than NORMAL_HEAD_WAIT_S and no holder shares an exclusion key with it, so
    only capacity (bytes, memory, cpu) can be holding it: new Normal grants then pause so the running ones drain and the head can start.
    A head held back by a key, or by every heavy lane being taken, stays untouched: Normal jobs never cause that wait and must not pay for it."""
    try:
        if (now - _parse_time(head['created'])).total_seconds() <= NORMAL_HEAD_WAIT_S:
            return False
        if sum(1 for r in held if not _is_normal(r)) >= lanes:
            return False   # every heavy lane is taken by other heavy jobs: draining Normal frees nothing for the head
        ids = _excl_id_set(head)
        return not any(ids & _excl_id_set(r) for r in held if not _is_normal(r))
    except (KeyError, ValueError, TypeError):
        return False


def _normal_pass(state_path, out, result, live, entries, waiting, normal_waiting, now, host, memory, token_fn, table_fn, grant_s):
    """Grant waiting Normal-tier entries, oldest first, up to NORMAL_CAP, under the lock _queue_advance holds. It never looks at the heavy
    head except to leave it the bytes it needs: a waiting heavy head does not block an eligible Normal entry, and a Normal grant never
    takes the space the head is waiting for. Each grant needs the tier latch off and a heavy-admitting tier, the byte floor, the one host
    resource budget (_normal_refusal) and the memory gate (without its heavy-lane veto). The first entry that does not fit stops the
    pass (first in, first out inside the tier). Nothing here signals or releases a holder."""
    if not normal_waiting:
        return out
    if result['latch'] or result['tier'] not in ADMITTED_TIERS['heavy']:
        out['reason'] = 'no normal slot at tier %s' % result['tier']
        return out
    orphans = _claimed_orphans(entries, live, token_fn, table_fn, state_path)
    granted = [e for e in entries if e['state'] == 'GRANTED']
    held = [r for r in list(live) + granted + list(orphans) if not _is_maintenance(r)]
    in_use = sum(1 for r in held if _is_normal(r))
    all_held = len(held)
    reserved = sum(r['bytes'] for r in live) + sum(e['bytes'] for e in orphans) + sum(e['bytes'] for e in granted)
    head_need = waiting[0]['bytes'] if waiting else 0
    if waiting and _head_starved(waiting[0], held, now, heavy_lane_cap(result['tier'], result['latch'])):
        out['reason'] = 'normal paused: heavy head %s has waited over %d min, no new Normal grant until it runs' % (waiting[0]['id'], NORMAL_HEAD_WAIT_S // 60)
        return out
    for nxt in normal_waiting:
        if in_use >= NORMAL_CAP:
            out['reason'] = 'normal cap: %d of %d normal slots in use' % (in_use, NORMAL_CAP)
            return out
        floor = effective_floor(nxt, held)
        if result['free_bytes'] - reserved - nxt['bytes'] - head_need < floor:
            out['reason'] = 'over-capacity: %s leaves no room for the heavy head, floor %s' % (nxt['id'], floor_text(floor))
            return out
        budget = None
        if host is not None:
            budget = _shadow_site(host, 'advance', nxt['label'], lambda: (
                budget_holders(live, orphans, granted, now), budget_request(nxt, nxt['bytes'], nxt['label'])), result['tier'],
                                  result['free_bytes'], reserved, True)
        why = _normal_refusal(budget, all_held)
        _mark_enforced(budget, not why)
        if budget is not None and memory != 'probe':
            _budget_receipt(state_path, nxt, now, budget)
        if why:
            out['reason'] = why
            return out
        if memory == 'probe':
            out['grant_pending'] = True
            return out
        if type(memory) is tuple and not memory[0]:
            out['reason'] = 'memory-gate: %s' % memory[1]
            return out
        window = min(grant_s, QUEUE_MAX_GRANT_S if 'waiter' in nxt else HANDOFF_GRANT_S)
        nxt['state'] = 'GRANTED'
        nxt['grant'] = {'at': iso_utc(now), 'expires': iso_utc(now + timedelta(seconds=window))}
        _write_queue_entry(state_path, nxt)
        write_json_atomic(queue_dir(state_path) / 'granted' / nxt['id'], {'id': nxt['id'], 'label': nxt['label'], 'tickets': nxt['tickets'],
                                                                           'expires': nxt['grant']['expires']})
        _queue_receipt(state_path, 'granted', nxt, now, expires=nxt['grant']['expires'], tier=result['tier'], normal=True,
                       runner={'protocol': RUNNER_PROTOCOL, 'checkout': Path(__file__).resolve().parent.parent.name},
                       memory_gate='admitted' if type(memory) is tuple else 'not-asked')
        out['granted'].append(nxt['id'])
        granted.append(nxt)
        held.append(nxt)
        in_use += 1
        all_held += 1
        reserved += nxt['bytes']
    return out


# The memory gate's own wording for "too many heavy workloads are running" (memory-admission.py). "a second heavy lane needs swap/load/..." is a
# real pressure limit for running beside another job and is NOT excused for a Normal job.
LANE_OCCUPANCY_REASON = re.compile(r'(\d+ heavy (build )?workload\(s\) running|another heavy build/test process is running)[^\n]*?: heavy lanes full( .*)?$')


def _memory_precondition_normal():
    """The same SPE-117 gate for a Normal-tier job: a refusal whose every reason is heavy-lane occupancy ("N heavy workload(s) running: heavy
    lanes full ...") does not apply to a job that holds no heavy lane; any memory reason (pressure, swap, compressor, load, "a second heavy lane
    needs ...", critical mode, an unreadable gate, no stated reason) still refuses it. SPE-615."""
    script = Path(__file__).resolve().with_name('memory-admission.py')
    try:
        done = subprocess.run([sys.executable, str(script), 'check', '--weight', 'heavy', '--memory-only'], capture_output=True,
                              text=True, timeout=120, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, 'memory-gate-unavailable: %s' % exc
    lines = [line.strip() for line in done.stdout.splitlines() if line.strip()]
    if done.returncode == 0:
        return True, (lines[0] if lines else 'memory gate exit 0')[:400]
    reasons = [line[len('reason:'):].strip() for line in lines[1:] if line.startswith('reason:')]
    if reasons and all(LANE_OCCUPANCY_REASON.match(r) for r in reasons):
        return True, 'normal tier: only heavy-lane occupancy refused'
    return False, ('; '.join(reasons) if reasons else (lines[0] if lines else 'memory gate exit %d' % done.returncode))[:400]


def _memory_precondition():
    """Fresh memory, CPU and heavy-process check via the existing SPE-117 gate (memory only: disk is judged under our lock)."""
    script = Path(__file__).resolve().with_name('memory-admission.py')
    try:
        done = subprocess.run([sys.executable, str(script), 'check', '--weight', 'heavy', '--memory-only'], capture_output=True,
                              text=True, timeout=120, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, 'memory-gate-unavailable: %s' % exc
    lines = [line.strip() for line in done.stdout.splitlines() if line.strip()]
    if not lines:
        return done.returncode == 0, 'memory gate exit %d' % done.returncode
    # The first line is the verdict and metrics; the first `reason:` line says why (for example which exit limit a recovering latch fails).
    reasons = [line[len('reason:'):].strip() for line in lines[1:] if line.startswith('reason:')]
    return done.returncode == 0, (lines[0] + (' ; ' + reasons[0] if reasons else ''))[:400]


CLAIM_REFUSED_WINDOW_S = 600
CLAIM_REFUSED_KINDS = (('memory-gate', 'memory-gate'), ('over-capacity', 'floor'), ('lane-cap', 'lane'), ('budget', 'budget'),
                       ('backfill-revoked', 'backfill-revoked'), ('backfill-unverifiable', 'backfill-unverifiable'),
                       ('maintenance', 'maintenance'))


def _claim_refusal_kind(reason):
    """A fixed enum from the reason's prefix; the free text of a reason never reaches a receipt."""
    return next((kind for prefix, kind in CLAIM_REFUSED_KINDS if str(reason).startswith(prefix)), 'other')


def _recent_claim_refusal(path, qid, kind, now):
    """True when the newest claim-refused line for this entry and kind is inside the window (tail of the log only)."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, 'rb') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return False
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - RECEIPT_ROTATE_BYTES))
            raw = handle.read(RECEIPT_ROTATE_BYTES + 1).decode('utf-8', 'replace')
    except OSError:
        return False
    for text in reversed(raw.splitlines()):
        try:
            line = json.loads(text)
            if line.get('event') == 'claim-refused' and line.get('id') == qid and line.get('kind') == kind:
                return (now - _parse_time(line['ts'])).total_seconds() < CLAIM_REFUSED_WINDOW_S
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return False


def _record_claim_refusal(state_path, qid, reason, now):
    """Append a rate-limited `claim-refused` receipt (one per entry and kind per 10 minutes); entry state is never changed."""
    kind = _claim_refusal_kind(reason)
    try:
        with state_lock(state_path):
            entries, _ = _queue_entries(state_path)
            entry = next((e for e in entries if e['id'] == qid), None)
            if entry is None:
                return
            if not _recent_claim_refusal(queue_dir(state_path) / 'receipts.jsonl', qid, kind, now):
                _queue_receipt(state_path, 'claim-refused', entry, now, kind=kind)
    except (StateError, OSError, ValueError):
        pass  # a missing receipt must never change the refusal the caller gets


def queue_claim(state_path, qid, label, nbytes, argv, cwd, free_fn=measure_free_bytes, pid=None, now=None, token_fn=process_token,
                owner_fn=process_owner, ttl=DEFAULT_TTL, memory_fn=_memory_precondition, exec_fn=None, allow_long=False,
                table_fn=None, declared=None, host_fn=None, grant_environ=None, normal_memory_fn=None):
    """_queue_claim; a refusal (exit 77) on a valid queue id also leaves a rate-limited `claim-refused` receipt (SPE-176), so a
    stall shows in history. The receipt is written after the claim's own critical sections, never inside them."""
    out = _queue_claim(state_path, qid, label, nbytes, argv, cwd, free_fn, pid, now, token_fn, owner_fn, ttl, memory_fn, exec_fn,
                       allow_long, table_fn, declared, host_fn, grant_environ,
                       normal_memory_fn or (_memory_precondition_normal if memory_fn is _memory_precondition else None))
    if not out.get('ok') and out.get('exit') == REFUSED_EXIT and isinstance(qid, str) and QUEUE_ID_RE.fullmatch(qid):
        _record_claim_refusal(state_path, qid, out.get('reason', ''), now or datetime.now(timezone.utc))
    return out


def _queue_claim(state_path, qid, label, nbytes, argv, cwd, free_fn, pid, now, token_fn, owner_fn, ttl, memory_fn, exec_fn,
                 allow_long, table_fn, declared, host_fn, grant_environ, normal_memory_fn=None):
    """Claim a granted lane for this very process, then exec the job; every precondition is revalidated first.
    host_fn feeds the resource budget (sampled after the memory gate, before the lock); only a lane beside a running job depends
    on it.

    Outside the lock: the entry must be GRANTED and unlapsed, owned by this uid, and match label, bytes, worktree and job
    fingerprint; then fresh memory/CPU/heavy-process admission. Under the lock: the entry again, then tier, latch, lane
    count (the grant itself does not count), disk floor and our own process; the reservation and the holder are written in
    one critical section. A refusal keeps the grant. Returns a dict with ok, reason and exit (77 refused, 127 exec failed).
    """
    fresh_clock = now is None
    now = now or datetime.now(timezone.utc)
    pid = pid or os.getpid()
    exec_fn = exec_fn or _exec_job
    budget = None

    def refuse(reason):
        return {'ok': False, 'reason': reason, 'exit': REFUSED_EXIT}

    if not (isinstance(qid, str) and QUEUE_ID_RE.fullmatch(qid) and isinstance(label, str) and LABEL_RE.fullmatch(label)
            and type(nbytes) is int and nbytes > 0 and type(ttl) is int and 0 < ttl <= (MAX_TTL if allow_long else DEFAULT_TTL)
            and isinstance(argv, list) and argv and all(isinstance(a, str) and '\0' not in a for a in argv) and argv[0]):
        return refuse('invalid-request: queue id, label, bytes, ttl or command is out of range')
    is_maintenance = _is_maintenance(declared)
    maintenance_spec = None
    if is_maintenance:
        # SPE-217: the exact allowlisted argv, its pinned script hash and its deadline are judged again here (and once more under the
        # lock, after the memory gate), whatever the entry says.
        _, maintenance_spec, why = maintenance_match(argv, now)
        if why:
            return refuse('maintenance-not-allowed: ' + why)
        if ttl > maintenance_spec['max_ttl_s']:
            return refuse('maintenance-not-allowed: --ttl-s %d is above the allowlist limit of %d' % (ttl, maintenance_spec['max_ttl_s']))

    def check_entry(entry):
        if entry is None:
            return 'no queue entry %s' % qid
        if entry['state'] != 'GRANTED':
            return '%s is not granted (state %s)' % (qid, entry['state'])
        try:
            if _parse_time(entry['grant']['expires']) <= now:
                return 'grant for %s lapsed; run queue advance and wait for the next grant' % qid
        except (KeyError, ValueError, TypeError):
            return 'queue-entry-unreadable: %s grant time' % qid
        if entry['owner_uid'] != os.getuid():
            return '%s belongs to another user' % qid
        if entry['label'] != label or entry['bytes'] != nbytes:
            return '%s was granted for label %s and %d bytes' % (qid, entry['label'], entry['bytes'])
        if _declared(entry) != _declared(declared or {}):
            return '%s was queued with a different workload class or estimate (class %s, mem_bytes %s, cpu_slots %s)' % (
                qid, entry.get('class'), entry.get('mem_bytes'), entry.get('cpu_slots'))
        if entry.get('floor_proof') != (declared or {}).get('floor_proof'):
            return '%s was queued with a different disk-floor proof (%s, now %s); re-enqueue' % (
                qid, entry.get('floor_proof'), (declared or {}).get('floor_proof'))
        if is_maintenance and entry.get('excl_keys') != [maintenance_key(maintenance_spec)]:
            return 'maintenance-not-allowed: %s does not name the allowlisted exclusion key' % qid
        if os.path.realpath(cwd) != entry['worktree']:
            return '%s was granted for worktree %s' % (qid, entry['worktree'])
        try:
            salt = _queue_salt(state_path)
        except (OSError, ValueError) as exc:
            return 'queue-salt-unreadable: %s' % exc
        if _fingerprint(salt, entry['repo'], entry['worktree'], entry['tickets'], argv, nbytes, _declared(entry)) != entry['fingerprint']:
            return '%s was granted for a different job (fingerprint mismatch)' % qid
        return None

    def find(entries):
        return next((e for e in entries if e['id'] == qid), None)

    try:
        with state_lock(state_path):
            entries, problems = _queue_entries(state_path)
            if problems:
                return refuse(problems[0])
            why = check_entry(find(entries))
        if why:
            return refuse(why)
        admitted, memory_reason = (normal_memory_fn or memory_fn)() if _is_normal(declared) else memory_fn()
        if not admitted:
            return refuse('memory-gate: %s' % memory_reason)
        host = _host_or_error(host_fn)
        if fresh_clock:
            now = datetime.now(timezone.utc)  # the memory gate takes 10 s or more; judge lapse and expiry at the real time
        with state_lock(state_path):
            entries, problems = _queue_entries(state_path)
            if problems:
                return refuse(problems[0])
            entry = find(entries)
            why = check_entry(entry)
            if why:
                return refuse(why)
            if is_maintenance:
                _, maintenance_spec, why = maintenance_match(argv, now)   # after the memory gate: the deadline and hash at the real time
                if why:
                    return refuse('maintenance-not-allowed: ' + why)
            # A maintenance job takes no heavy lane: only the latch (and so the light tier rules) applies to it.
            cand_floor = record_floor(entry)
            result = _evaluate_locked('light' if is_maintenance else 'heavy', state_path, free_fn, now,
                                      cand_floor if cand_floor < HEAVY_FLOOR else None)
            if not result['admit']:
                return refuse(result['reason'])
            try:
                live, res_problems = live_reservations(state_path, now, token_fn, table_fn)
            except ReservationError as exc:
                return refuse('process-unverifiable: %s' % exc)
            if res_problems:
                return refuse(res_problems[0])
            try:
                token = token_fn(pid)
                owner = owner_fn(pid) if token is not None else None
            except ReservationError as exc:
                return refuse('process-unverifiable: %s' % exc)
            if token is None:
                return refuse('process-not-running: pid %d' % pid)
            if owner != os.getuid():
                return refuse('process-not-owned: pid %d is not run by this user' % pid)
            if any(r['label'] == label for r in live):
                return refuse('label-in-use: %s already holds a reservation' % label)
            orphans = _claimed_orphans(entries, live, token_fn, table_fn, state_path)
            key_ids = _excl_id_set(entry)
            if is_maintenance:
                busy = ([r['label'] for r in live if _maintenance_clash(key_ids, r)]
                        + [e['label'] for e in entries if e['id'] != qid and e['state'] in ('GRANTED', 'CLAIMED')
                           and (_is_maintenance(e) or _maintenance_clash(key_ids, e))])
                if busy:
                    return refuse('maintenance-busy: %s may still use the exclusion key; the grant is kept, retry' % ', '.join(sorted(set(busy))))
            else:
                held_by = next((e for e in entries if _is_maintenance(e) and e['id'] != qid and e['state'] in ('GRANTED', 'CLAIMED')
                                and _excl_id_set(e) & key_ids), None)
                if held_by is not None:
                    return refuse('maintenance-hold: %s runs a maintenance job on this exclusion key; the grant is kept, retry' % held_by['id'])
            normal = _is_normal(entry)   # SPE-615: the Normal tier counts only its own holders against NORMAL_CAP
            lanes = NORMAL_CAP if normal else lanes_for(result['tier'], result['latch'], entry)
            reserved = sum(r['bytes'] for r in live) + sum(e['bytes'] for e in orphans)
            all_held = sum(1 for record in list(live) + list(orphans) if not _is_maintenance(record))
            in_use = sum(1 for record in list(live) + list(orphans) if not _is_maintenance(record) and _is_normal(record) == normal)   # maintenance occupies no lane
            lane_full = in_use >= lanes and not is_maintenance
            floor = effective_floor(entry, [r for r in list(live) + list(orphans) if not _is_maintenance(r)])
            floor_ok = is_maintenance or result['free_bytes'] - reserved - nbytes >= floor   # a job that only frees space has no floor
            if host is not None and not is_maintenance:
                budget = _shadow_site(host, 'claim', label, lambda: (budget_holders(live, orphans, entries, now, skip_id=qid),
                                                          budget_request(entry, nbytes, label)), result['tier'], result['free_bytes'], reserved, True)
            budget_why = None if is_maintenance else (_normal_refusal(budget, all_held) if normal else
                                                      _lane_refusal(budget, in_use, result['free_bytes'], reserved, nbytes, entry, running=all_held))   # re-checked now: what fitted at grant time may not fit any more
            _mark_enforced(budget, not lane_full and floor_ok and not budget_why)
            if budget is not None:
                _budget_receipt(state_path, entry, now, budget)
            if lane_full:
                return _with_budget(refuse('lane-cap: %d of %d %s lanes in use (%s)' % (in_use, lanes, 'normal' if normal else 'heavy', ', '.join(
                    ['%s pid %d%s%s' % (r['label'], r['pid'], ' past its time limit' if r.get('past_ttl') else '',
                                    ' UNRESOLVED: ' + r['unresolved'] if r.get('unresolved') else '') for r in live] +
                    ['%s pid %d (reservation removed, job still running)' % (e['label'], e['holder']['pid']) for e in orphans]))), budget)
            if not floor_ok:
                return _with_budget(refuse('over-capacity: %.1f GiB free, %.1f GiB reserved, %.1f GiB requested, floor %s' % (
                    result['free_bytes'] / GIB, reserved / GIB, nbytes / GIB, floor_text(floor))), budget)
            if budget_why:
                return _with_budget(refuse(budget_why), budget)   # the grant is kept: a later claim may fit
            lost = None if is_maintenance or normal else _backfill_protection_lost(host, entry, entries, live, orphans, now, result, reserved, in_use,
                                                                         lanes, state_path)
            if lost and lost[0] == 'no-host-sample':
                # Unknown, not disproved: refuse and keep the grant (its BACKFILL_GRANT_S window bounds the hold).
                return _with_budget(refuse('backfill-unverifiable: no host sample, so %s cannot show it still protects the oldest waiting '
                                           'entry %s; the grant is kept, retry' % (qid, lost[1])), budget)
            if lost:
                # A backfilled grant whose head protection no longer holds is withdrawn, not kept: keeping it would hold a lane ahead of
                # the oldest waiting entry on a premise that is gone. Ordinary grants never reach this branch.
                entry['state'] = 'EXPIRED'
                _write_queue_entry(state_path, entry)
                _drop_marker(state_path, qid)
                _queue_receipt(state_path, 'backfill-revoked', entry, now, kind=lost[0], blocked_id=lost[1])
                return _with_budget(refuse('backfill-revoked: %s no longer protects the oldest waiting entry %s (%s); the grant is '
                                           'withdrawn, re-enqueue' % (qid, lost[1], lost[0])), budget)
            if wrapper_is_zombie(pid, token, table_fn):
                return refuse('process-not-running: pid %d has exited' % pid)
            workload = capture_workload(pid, token, table_fn)
            granted = _granted_jobs(budget, _declared_fields(entry), grant_environ)
            write_reservation(state_path, label, nbytes, pid, token, now + timedelta(seconds=ttl), queue_id=qid, workload=workload,
                              declared=dict(_declared_fields(entry), created=iso_utc(now)) if any(_declared(entry)) else None,
                              granted_jobs=granted)
            try:
                entry['state'] = 'CLAIMED'
                entry['holder'] = {'pid': pid, 'start_token': token, 'claimed_at': iso_utc(now), 'workload': workload}
                if granted:
                    entry['holder']['granted_jobs'] = granted
                _write_queue_entry(state_path, entry)
            except OSError:
                try:
                    (reservations_dir(state_path) / (label + '.json')).unlink()  # no half claim: the job is not exec'd
                except OSError:
                    pass
                raise
            try:
                _drop_marker(state_path, qid)
            except OSError:
                pass  # a stale marker is harmless: the entry is CLAIMED and the grant cannot be claimed again
            _queue_receipt(state_path, 'claimed', entry, now, pid=pid)
    except StateError as exc:
        return refuse('%s: %s' % (exc.kind, exc))
    except OSError as exc:
        return refuse('state-unwritable: %s' % exc)
    _measure(state_path, 'claim', _free_or_none(free_fn), now)
    apply_grant_env(budget, _declared_fields(entry))   # the entry's recorded class: one source for the table and the numbers
    export_holder_marker(label, pid)
    try:
        write_target_receipt(_declared_fields(entry).get('class'), entry.get('session_id'), os.environ)
    except Exception:
        pass
    try:
        exec_fn(argv[0], argv)
    except OSError as exc:
        release(label, state_path)
        _queue_mark_released(state_path, qid, now, 'exec-failed', False)
        return _with_budget({'ok': False, 'reason': 'exec failed: %s' % exc, 'exit': 127}, budget)
    return _with_budget({'ok': True, 'reason': 'claimed %s for %s' % (qid, label), 'exit': 0}, budget)


def _reserved_jobs(state_path, label):
    """The granted_jobs recorded on label's reservation, or None."""
    try:
        return _read_reservation(reservations_dir(state_path) / (label + '.json')).get('granted_jobs')
    except (OSError, ValueError, AttributeError):
        return None


def _entry_granted_jobs(state_path, qid):
    """The granted_jobs recorded on a CLAIMED entry's holder, or None."""
    try:
        entries, _ = _queue_entries(state_path)
    except (StateError, OSError):
        return None
    return next((e['holder'].get('granted_jobs') for e in entries if e['id'] == qid and e.get('holder')), None)


def _queue_mark_released(state_path, qid, now, evidence, alive):
    try:
        with state_lock(state_path):
            entries, _ = _queue_entries(state_path)
            for entry in entries:
                if entry['id'] == qid and entry['state'] == 'CLAIMED':
                    entry['state'] = 'RELEASED'
                    entry['release'] = {'at': iso_utc(now), 'evidence': evidence, 'holder_alive': alive}
                    _write_queue_entry(state_path, entry)
                    _queue_receipt(state_path, 'released', entry, now, evidence=evidence, holder_alive=alive)
    except (StateError, OSError):
        pass


def _handoff(entry):
    """Commands for the owner to run. They are printed, never executed; resuming a session is explicit."""
    if entry['harness'] == 'claude':
        resume = 'cd %s && claude --resume %s' % (shlex.quote(entry['worktree']), entry['session_id'])
    else:
        resume = ('cd %s && codex exec resume %s  # codex exec resume is unverified in this environment' %
                  (shlex.quote(entry['worktree']), entry['session_id']))
    claim = ('cd %s && disk-admission.py run --queue-id %s --label %s --bytes %d -- <the exact job>' % (
        shlex.quote(entry['worktree']), entry['id'], entry['label'], entry['bytes']))
    if any(_declared(entry)):
        # Always the recorded values: the claim re-resolves them and must match the entry exactly, raised estimates included.
        # Built only from the fields present: an entry may declare just some (a legacy one has a class and no estimate).
        flags = []
        if 'class' in entry:
            flags.append(' --class ' + entry['class'])
        if 'mem_bytes' in entry:
            flags.append(' --mem-gib %s' % (entry['mem_bytes'] / GIB))
        if 'cpu_slots' in entry:
            flags.append(' --cpus %d' % entry['cpu_slots'])
        claim = claim.replace(' -- <the exact job>', ''.join(flags) + ' -- <the exact job>')
    return {'resume': resume, 'claim': claim}


def queue_status(state_path, now=None, qid=None):
    """Read-only: entries (no argv, digest only) with handoff text for granted ones. Writes and deletes nothing.

    `readable` says whether the answer can be trusted to list every entry: False when the queue directory or (scoped) the one entry file
    could not be read. A caller must never treat an entry that is absent from an unreadable answer as gone, and an entry named in
    `problems` (queue-entry-unreadable) is present but momentarily unreadable, not missing. With `qid` only that entry's own file is read
    (never the whole historical listing); `found` is then True or False for a readable answer."""
    now = now or datetime.now(timezone.utc)
    if qid is not None:
        return _queue_status_one(state_path, qid, now)
    try:
        entries, problems = _queue_entries(state_path)
    except (StateError, OSError) as exc:
        return {'entries': [], 'problems': ['queue-unreadable: %s' % exc], 'readable': False}
    shown = []
    for entry in entries:
        item = {k: v for k, v in entry.items()}
        if entry['state'] == 'GRANTED' and not _entry_lapsed(entry, now):
            item['handoff'] = _handoff(entry)
        shown.append(item)
    return {'entries': shown, 'problems': problems, 'readable': True}


def _queue_status_one(state_path, qid, now):
    """The scoped form of queue_status: one entry, read straight from its own file."""
    if not isinstance(qid, str) or not QUEUE_ID_RE.fullmatch(qid):
        return {'entries': [], 'problems': ['bad-queue-id'], 'readable': False, 'scoped': str(qid)[:40]}
    out = {'scoped': qid}
    absent = dict(out, entries=[], problems=[], readable=True, found=False)
    try:
        directory = queue_dir(state_path)
        try:
            os.lstat(directory)
        except FileNotFoundError:
            return absent
        _refuse_symlinks(directory / 'x')
        path = directory / (qid + '.json')
        try:
            os.lstat(path)           # only a true not-found is absence: a dangling symlink or a permission error is an unreadable entry
        except FileNotFoundError:
            return absent
        entry = _read_queue_entry(path)
    except FileNotFoundError:
        return absent                # removed between the check and the read
    except (StateError, OSError, ValueError) as exc:
        return dict(out, entries=[], problems=['queue-entry-unreadable: %s.json: %s' % (qid, exc)], readable=False)
    item = {k: v for k, v in entry.items()}
    if entry['state'] == 'GRANTED' and not _entry_lapsed(entry, now):
        item['handoff'] = _handoff(entry)
    return dict(out, entries=[item], problems=[], readable=True, found=True)


# ---------------------------------------------------------------------------------------------------------------------
# Concurrency trial report (SPE-160). Read-only evidence for the decision to enable a third heavy lane: it reads the queue
# entries, the receipts log and the measurement log, never takes the lock and writes nothing. Every missing input yields
# "insufficient", never PASS. Times are upper bounds where noted: a release is recorded when a queue-aware command next runs.
# Revision 3 (SPE-172): the stage gates count jobs that ran with exactly TRIAL_STAGE_N jobs at once (2 evidences the step to a third lane).
TRIAL_STAGE_N = 2
# Revision 4 (SPE-172): a job counts as overlapped only if at least `overlap_share` of its life ran with another job (one concurrent sample
# in a long job is not an overlap), and a comparison or share judged on a handful of samples is insufficient, not FAIL:
# slowdown and queue-to-completion need `jobs_per_class` solo and overlapped runs, the fits share needs `min_verdicts` verdicts.
# Revision 6 (SPE-160, owner-approved 2026-11-14): overlap time is at least 15 minutes (was 5 h, about 35 days of the measured traffic) and at
# least `overlap_samples` overlap samples must be evaluable (free and reserved bytes known); every other threshold is unchanged.
TRIAL_CRITERIA = {'overlapped_jobs': 20, 'classes': 2, 'jobs_per_class': 5, 'overlap_hours': 0.25, 'overlap_samples': 20,
                  'q2c_improvement': 0.20,
                  'slowdown': 1.6, 'swap_growth_bytes': 2 * GIB, 'free_margin_bytes': 60 * GIB, 'fits_share': 0.5,
                  'overlap_share': 0.5, 'min_verdicts': 10}


def _median(values):
    ordered = sorted(values)
    if not ordered:
        return None
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def _trial_time(text):
    try:
        return _parse_time(text) if isinstance(text, str) else None
    except ValueError:
        return None


def _read_jsonl_lines(path):
    """Parsed dict lines of a private JSONL log, unreadable lines skipped, no symlinks followed."""
    out = []
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return out
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return out
        for raw in handle.read(4 * RECEIPT_ROTATE_BYTES).splitlines():
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if isinstance(line, dict):
                out.append(line)
    return out


def _trial_jobs(entries, lines_by_queue_id, since, until):
    """One record per claimed queue entry whose claim falls in [since, until]."""
    jobs = []
    for entry in entries:
        holder = entry.get('holder') or {}
        claimed, created = _trial_time(holder.get('claimed_at')), _trial_time(entry.get('created'))
        if entry['state'] not in ('CLAIMED', 'RELEASED') or claimed is None or not since <= claimed <= until:
            continue
        released = _trial_time((entry.get('release') or {}).get('at')) if entry['state'] == 'RELEASED' else None
        stamps = [t for t in (_trial_time(ln.get('ts')) for ln in lines_by_queue_id.get(entry['id'], [])) if t is not None]
        lower = max(stamps) if stamps else None
        job = {'id': entry['id'], 'label': entry['label'], 'bytes': entry.get('bytes'), 'class': entry.get('class') or 'unclassified', 'claimed': claimed,
               'created': created, 'released': released, 'finished': released is not None and released >= claimed}
        job['wait_s'] = (claimed - created).total_seconds() if created and created <= claimed else None
        job['run_s'] = (released - claimed).total_seconds() if job['finished'] else None
        job['run_lower_s'] = max(0.0, (lower - claimed).total_seconds()) if lower else None
        job['q2c_s'] = (released - created).total_seconds() if job['finished'] and created and created <= released else None
        job['lines'] = lines_by_queue_id.get(entry['id'], [])
        job['end'] = lower if lower and (released is None or lower <= released) else released
        jobs.append(job)
    for job in jobs:
        share = TRIAL_CRITERIA['overlap_share']
        sampled = [ln['concurrent'] for ln in job['lines'] if type(ln.get('concurrent')) is int]
        if sampled:
            job['touched'] = any(n > 1 for n in sampled)
            job['overlapped'] = sum(1 for n in sampled if n > 1) / len(sampled) >= share
        else:
            start, end = job['claimed'], job['end'] or until
            life = (end - start).total_seconds()
            others = sorted((max(start, o['claimed']), min(end, o['end'] or until)) for o in jobs
                            if o is not job and o['claimed'] < end and start < (o['end'] or until))
            covered, edge = 0.0, start
            for lo, hi in others:   # union of the other jobs' time inside this job's life
                lo = max(lo, edge)
                if hi > lo:
                    covered += (hi - lo).total_seconds()
                    edge = hi
            job['touched'] = bool(others)
            job['overlapped'] = life > 0 and covered / life >= share
    return jobs


def _concurrency_segments(jobs, until):
    """(start, end, jobs running) for each stretch of time between two claim/end events."""
    events = sorted([(j['claimed'], 1) for j in jobs] + [(j['end'] or until, -1) for j in jobs], key=lambda e: (e[0], e[1]))
    segments, current = [], 0
    for index, (moment, step) in enumerate(events):
        current += step
        if index + 1 < len(events) and events[index + 1][0] > moment and current > 0:
            segments.append((moment, events[index + 1][0], current))
    return segments


def _ran_with(jobs, until):
    """Most jobs running at once during each job's life, from claim times and from the sampled `concurrent` figure (the larger)."""
    segments = _concurrency_segments(jobs, until)
    for job in jobs:
        end = job['end'] or until
        timed = max([n for s, e, n in segments if s < end and job['claimed'] < e], default=1)
        sampled = [ln['concurrent'] for ln in job['lines'] if type(ln.get('concurrent')) is int]
        job['ran_with'] = max([timed] + sampled)


def _overlap_hours(jobs, until, n):
    return sum((e - s).total_seconds() for s, e, count in _concurrency_segments(jobs, until) if count == n) / 3600


def _reserved_at(jobs, moment, until):
    """Bytes reserved by the jobs live at `moment`, or None when any of them has no declared byte figure."""
    live = [j for j in jobs if j['claimed'] <= moment <= (j['end'] or until)]
    return sum(j['bytes'] for j in live) if live and all(type(j['bytes']) is int for j in live) else None


def _peak_concurrent(jobs, until):
    events = sorted([(j['claimed'], 1) for j in jobs] + [(j['end'] or until, -1) for j in jobs], key=lambda e: (e[0], e[1]))
    peak = current = 0
    for _, step in events:
        current += step
        peak = max(peak, current)
    sampled = [ln['concurrent'] for j in jobs for ln in j['lines'] if type(ln.get('concurrent')) is int]
    return max([peak] + sampled)


def _busy_hours(jobs, until):
    spans = sorted((j['claimed'], j['end'] or until) for j in jobs)
    total, cursor = 0.0, None
    for start, end in spans:
        start = max(start, cursor) if cursor else start
        if end > start:
            total += (end - start).total_seconds()
            cursor = end
    return total / 3600


def _criterion(name, value, verdict, needed):
    return {'name': name, 'value': value, 'needed': needed, 'verdict': verdict}


def trial_report(state_path, since, until=None, baseline=None, now=None, policy='cap-3'):
    """Read-only trial evidence for a third heavy lane. `since`/`until` bound the trial window (aware datetimes); `baseline` is
    an optional (since, until) pair whose solo jobs form the comparison, else the solo jobs of the trial window. Returns a
    JSON-safe dict with per-job rows, per-class figures, the criteria and an overall verdict that is PASS only when every criterion
    passes (FAIL when any fails, else INSUFFICIENT). `policy` 'class-aware' swaps the fits criterion for the class-aware third lane
    (light and build-crate at min_jobs): only receipts that carry the verdict count, and only verdicts of an eligible class."""
    now = now or datetime.now(timezone.utc)
    until = until or now
    out = {'ok': True, 'since': iso_utc(since), 'until': iso_utc(until), 'writes': 'nothing'}
    try:
        entries, problems = _queue_entries(state_path)
    except (StateError, OSError) as exc:
        return {'ok': False, 'reason': 'queue-unreadable: %s' % exc}
    out['problems'] = problems
    measurement_lines = _read_measurement_lines(state_path)[0]
    by_qid = {}
    for line in measurement_lines:
        if line.get('event') not in RUN_LINE_EXCLUDED_EVENTS and isinstance(line.get('queue_id'), str):
            by_qid.setdefault(line['queue_id'], []).append(line)
    jobs = _trial_jobs(entries, by_qid, since, until)
    base_jobs = _trial_jobs(entries, by_qid, baseline[0], baseline[1]) if baseline else jobs
    solo = [j for j in base_jobs if j['finished'] and not j['touched']]   # any overlap at all keeps a job out of the baseline
    _ran_with(jobs, until)
    stage_n = TRIAL_STAGE_N
    at_stage = [j for j in jobs if j['finished'] and j['ran_with'] == stage_n]
    overlapped = [j for j in jobs if j['finished'] and j['overlapped']]
    in_window = [ln for ln in measurement_lines if (t := _trial_time(ln.get('ts'))) is not None and since <= t <= until]
    receipts = []
    base = queue_dir(state_path) / 'receipts.jsonl'
    for path in (base.with_name(base.name + '.1'), base):
        receipts += _read_jsonl_lines(path)
    # Only a verdict made while a job was running says anything about a third lane (a verdict on an empty host is trivially "fits"),
    # and a polled entry repeats the same verdict, so each (entry, situation) counts once.
    verdicts, counted, ineligible = [], set(), 0
    for r in receipts:
        b = r.get('budget')
        if r.get('event') != 'shadow-budget' or not isinstance(b, dict) or not ((t := _trial_time(r.get('ts'))) and since <= t <= until):
            continue
        # fits() is count + 1 <= limit, so only a verdict made with exactly stage_n jobs running asks whether one more (a third lane) fits;
        # with fewer running it says nothing beyond the current cap.
        if b.get('count') != stage_n or type(b['count']) is not int or type(b.get('fits_if_cap_were_3')) is not bool:
            continue
        if policy == 'class-aware':
            if type(b.get('fits_if_class_aware_3')) is not bool or type(b.get('class_aware_eligible')) is not bool:
                continue   # a receipt from before the verdict existed says nothing about it

        # The reason text carries live figures ("projected 95.8 GiB"), so keying on it counts every re-poll of one waiting entry as a new
        # situation; only the kind of each reason (memory, cpu, byte floor, ...) separates situations.
        key = (r.get('id'), b['count'], b.get('band'), b.get('fits_if_class_aware_3') if policy == 'class-aware' else None,
               tuple(sorted({str(x).split(':', 1)[0] for x in b.get('resource_reasons') or ()})))
        if key not in counted:
            counted.add(key)
            if policy == 'class-aware' and not b['class_aware_eligible']:
                ineligible += 1   # set aside after the dedupe, so it counts distinct verdicts like the eligible ones
            else:
                verdicts.append(b)

    busy = _busy_hours([j for j in jobs if j['finished']], until)
    classes = {}
    for name in sorted({j['class'] for j in jobs + solo}):
        s_runs = [j['run_s'] for j in solo if j['class'] == name]
        o_runs = [j['run_s'] for j in overlapped if j['class'] == name]
        s_med, o_med = _median(s_runs), _median(o_runs)
        mine = [j for j in jobs if j['class'] == name and j['finished']]
        enough = len(s_runs) >= TRIAL_CRITERIA['jobs_per_class'] and len(o_runs) >= TRIAL_CRITERIA['jobs_per_class']
        classes[name] = {'solo_runs': len(s_runs), 'overlapped_runs': len(o_runs), 'solo_median_run_s': s_med,
                         'overlapped_median_run_s': o_med,
                         'slowdown': (o_med / s_med) if enough and s_med and o_med is not None else None,
                         'jobs_per_busy_hour': len(mine) / busy if mine and busy > 0 else None}
    q2c_base = {n: _median([j['q2c_s'] for j in solo if j['class'] == n and j['q2c_s'] is not None]) for n in classes}
    ratios = [j['q2c_s'] / q2c_base[j['class']] for j in overlapped
              if j['q2c_s'] is not None and q2c_base.get(j['class']) and classes[j['class']]['slowdown'] is not None]
    slowdowns = [c['slowdown'] for c in classes.values() if c['slowdown'] is not None]
    median_ratio = _median(ratios)
    # Every concurrent sample of every job counts here, whatever share of its life it was: a pressure reading must not escape by sitting in a
    # job that overlapped only briefly.
    overlap_lines = [ln for j in jobs for ln in j['lines'] if type(ln.get('concurrent')) is int and ln['concurrent'] > 1]
    pressure_known = [ln['pressure'] for ln in overlap_lines if type(ln.get('pressure')) is int]
    swaps = [(t, ln['swap_used_bytes']) for ln in in_window if type(ln.get('swap_used_bytes')) is int
             and (t := _trial_time(ln.get('ts'))) is not None]
    swaps.sort(key=lambda e: e[0])
    frees = [ln['free_bytes'] for ln in in_window if type(ln.get('free_bytes')) is int]
    # Disk is judged where concurrency could cause the shortfall: overlap samples, free minus what running jobs reserved. The
    # window-wide minimum is reported, not gated (shared-target growth lowers it with one job running).
    margins, margin_samples = [], 0
    for ln in in_window:
        t = _trial_time(ln.get('ts'))
        if type(ln.get('free_bytes')) is int and type(ln.get('concurrent')) is int and ln['concurrent'] >= 2:
            margin_samples += 1
            reserved = _reserved_at(jobs, t, until)
            if reserved is not None:
                margins.append(ln['free_bytes'] - reserved)
    # A sample without byte figures is missing data; the margin only passes when every overlap sample could be evaluated.
    margins_complete = bool(margins) and len(margins) == margin_samples
    low_line = min((ln for ln in in_window if type(ln.get('free_bytes')) is int), key=lambda ln: ln['free_bytes'], default=None)
    seen3 = [v['fits_if_class_aware_3' if policy == 'class-aware' else 'fits_if_cap_were_3'] for v in verdicts]
    c = TRIAL_CRITERIA

    def verdict(ok, have=True):
        return 'insufficient' if not have else ('PASS' if ok else 'FAIL')

    per_class = {}
    for j in at_stage:
        per_class[j['class']] = per_class.get(j['class'], 0) + 1
    n_classes = sum(1 for name, n in per_class.items() if name in WORKLOAD_CLASSES and n >= c['jobs_per_class'])
    hours = _overlap_hours([j for j in jobs if j['finished']], until, stage_n)
    growth = (max(v for _, v in swaps) - swaps[0][1]) if len(swaps) >= 2 else None
    floor_need = HEAVY_FLOOR + c['free_margin_bytes']
    pressured = sum(1 for p in pressure_known if p > 1)
    pressure_verdict = ('FAIL' if pressured else 'PASS' if pressure_known and len(pressure_known) == len(overlap_lines)
                        else 'insufficient')   # an overlap sample with no pressure reading is missing data, not a pass
    criteria = [
        # Too little evidence is a shortage of data, not a failing result.
        _criterion('overlapped_jobs', len(at_stage), 'PASS' if len(at_stage) >= c['overlapped_jobs'] else 'insufficient',
                   '>= %d finished jobs that ran with exactly %d at once' % (c['overlapped_jobs'], stage_n)),
        _criterion('overlapped_classes', n_classes, 'PASS' if n_classes >= c['classes'] else 'insufficient',
                   '>= %d declared classes with >= %d such jobs each' % (c['classes'], c['jobs_per_class'])),
        _criterion('overlap_hours', round(hours, 2), 'PASS' if hours >= c['overlap_hours'] else 'insufficient',
                   '>= %g h with exactly %d jobs running' % (c['overlap_hours'], stage_n)),
        _criterion('overlap_samples', len(margins), 'PASS' if len(margins) >= c['overlap_samples'] else 'insufficient',
                   '>= %d evaluable overlap samples (free and reserved bytes known; %d overlap samples in all)' % (
                       c['overlap_samples'], margin_samples)),
        _criterion('median_queue_to_completion_ratio', None if median_ratio is None else round(median_ratio, 3),
                   verdict(median_ratio is not None and median_ratio <= 1 - c['q2c_improvement'], median_ratio is not None),
                   '<= %.2f of the solo baseline' % (1 - c['q2c_improvement'])),
        _criterion('worst_class_slowdown', None if not slowdowns else round(max(slowdowns), 3),
                   verdict(bool(slowdowns) and max(slowdowns) <= c['slowdown'], bool(slowdowns)), '<= %g' % c['slowdown']),
        _criterion('pressure_samples_above_1_during_overlap', pressured if pressure_known else None, pressure_verdict, '== 0'),
        _criterion('swap_growth_bytes', growth, verdict(growth is not None and growth <= c['swap_growth_bytes'], growth is not None),
                   '<= %d' % c['swap_growth_bytes']),
        _criterion('min_free_bytes', min(margins) if margins else None, verdict(bool(margins) and min(margins) >= floor_need, margins_complete),
                   '>= %d (floor + 60 GiB) for free - reserved, over every overlap sample (%d of %d evaluable)' % (
                       floor_need, len(margins), margin_samples)),
        _criterion('fits_if_class_aware_3_share' if policy == 'class-aware' else 'fits_if_cap_were_3_share',
                   None if len(seen3) < c['min_verdicts'] else round(sum(seen3) / len(seen3), 3),
                   verdict(bool(seen3) and sum(seen3) / len(seen3) >= c['fits_share'], len(seen3) >= c['min_verdicts']),
                   '>= %g of %s' % (c['fits_share'], ('verdicts of a light or build-crate request made with %d jobs running (%d verdicts of other '
                                                      'classes set aside, %d counted)' % (stage_n, ineligible, len(seen3)))
                                    if policy == 'class-aware' else 'verdicts made with a job running')),
    ]
    verdicts_all = [x['verdict'] for x in criteria]
    out.update(
        jobs=[{'id': j['id'], 'label': j['label'], 'class': j['class'], 'overlapped': j['overlapped'], 'finished': j['finished'],
               'wait_s': j['wait_s'], 'run_s_upper_bound': j['run_s'], 'run_s_lower_bound': j['run_lower_s'],
               'queue_to_completion_s_upper_bound': j['q2c_s']} for j in jobs],
        classes=classes, peak_concurrent=_peak_concurrent(jobs, until) if jobs else None,
        peak_pressure=max([ln['pressure'] for ln in in_window if type(ln.get('pressure')) is int], default=None),
        solo_baseline_jobs=len(solo), overlapped_jobs=len(overlapped), stage_n=stage_n,
        window_min_free_bytes=None if low_line is None else low_line['free_bytes'],
        window_min_free_at=None if low_line is None else low_line.get('ts'), criteria=criteria, policy=policy,
        verdict='FAIL' if 'FAIL' in verdicts_all else ('PASS' if all(v == 'PASS' for v in verdicts_all) else 'INSUFFICIENT'),
        note='run and queue-to-completion use the release time, an upper bound (a release is recorded when a queue-aware command next '
             'runs); run_s_lower_bound is the last sample of the job. Missing data is insufficient, never a pass.')
    return out


def format_trial_report(report):
    if not report.get('ok'):
        return 'trial report unavailable: %s' % report.get('reason')
    rows = ['trial window %s .. %s: %d job(s), %d overlapped finished, %d solo baseline, peak concurrent %s, peak pressure %s' % (
        report['since'], report['until'], len(report['jobs']), report['overlapped_jobs'], report['solo_baseline_jobs'],
        report['peak_concurrent'], report['peak_pressure'])]
    if report.get('window_min_free_bytes') is not None:
        rows.append('  window minimum free disk %.1f GiB at %s (reported, not gated)' % (report['window_min_free_bytes'] / GIB, report['window_min_free_at']))
    for name, c in report['classes'].items():
        rows.append('  %-22s solo=%d overlapped=%d slowdown=%s jobs/busy-hour=%s' % (
            name, c['solo_runs'], c['overlapped_runs'], None if c['slowdown'] is None else '%.2f' % c['slowdown'],
            None if c['jobs_per_busy_hour'] is None else '%.2f' % c['jobs_per_busy_hour']))
    rows += ['  %-44s %-13s value=%s needed %s' % (x['name'], x['verdict'], x['value'], x['needed']) for x in report['criteria']]
    return '\n'.join(rows + ['verdict: %s' % report['verdict'], 'note: ' + report['note']])


def queue_release(state_path, qid, now=None, session_id=None, token_fn=process_token, table_fn=None, confirm_ended=False,
                  free_fn=measure_free_bytes):
    """_queue_release, then the run-end measurement outside the lock (an owner release is not seen by queue_advance's release pass)."""
    out = _queue_release(state_path, qid, now, session_id, token_fn, table_fn, confirm_ended)
    if out.get('ok'):
        _end_released_runs(state_path, [qid], _free_or_none(free_fn), now or datetime.now(timezone.utc))
    return out


def _queue_release(state_path, qid, now=None, session_id=None, token_fn=process_token, table_fn=None, confirm_ended=False):
    """Owner's explicit release of a CLAIMED entry whose holder is unresolved (or already exited). Never signals a process.

    The only way out for a job that cannot be proved finished (an invisible detached workload, a job that ended before any
    inspection, a truncated record). Refused while the wrapper is alive and running (stop the job; advance records that),
    for another user's entry, when the holder or process table cannot be inspected (fail closed), and unless the caller
    proves ownership with the entry's own session id or states `confirm_ended` (the owner verified the workload ended).
    It also removes the entry's reservation file.
    """
    now = now or datetime.now(timezone.utc)
    if not (isinstance(qid, str) and QUEUE_ID_RE.fullmatch(qid)):
        return {'ok': False, 'reason': 'invalid-request: bad queue id'}
    if session_id is None and not confirm_ended:
        return {'ok': False, 'reason': 'refused: give --session-id (the entry\'s own session) or --confirm-ended (you verified '
                                       'the workload has ended); a same-user process alone is not enough'}
    try:
        with state_lock(state_path):
            entries, problems = _queue_entries(state_path)
            if problems:
                return {'ok': False, 'reason': problems[0]}
            entry = next((e for e in entries if e['id'] == qid), None)
            if entry is None:
                return {'ok': False, 'reason': 'no queue entry %s' % qid}
            if entry['state'] != 'CLAIMED':
                return {'ok': False, 'reason': '%s is %s; only a claimed entry is released here' % (qid, entry['state'])}
            if entry.get('owner_uid') != os.getuid():
                return {'ok': False, 'reason': '%s belongs to another user' % qid}
            if session_id is not None and entry.get('session_id') != session_id:
                return {'ok': False, 'reason': '%s belongs to another session' % qid}
            holder = entry['holder']
            status = holder_status(holder['pid'], holder['start_token'], holder.get('workload'), token_fn, table_fn)
            if status.failed:
                return {'ok': False, 'reason': '%s: cannot inspect the holder (%s); refusing to release what cannot be '
                                               'checked' % (qid, status.reason)}
            if status.state == 'alive':
                return {'ok': False, 'reason': '%s: its wrapper (pid %d) is still running; stop the job, then queue advance '
                                               'records the release' % (qid, holder['pid'])}
            path = reservations_dir(state_path) / (entry['label'] + '.json')
            _refuse_symlinks(path)
            try:
                record = _read_reservation(path)
            except FileNotFoundError:
                record = None
            except (OSError, ValueError) as exc:
                return {'ok': False, 'reason': 'reservation-unreadable: %s' % exc}
            if record is not None and (record.get('queue_id') != qid or record['pid'] != holder['pid']):
                return {'ok': False, 'reason': 'label %s is held by another reservation' % entry['label']}
            if record is not None:
                path.unlink()
            evidence = 'owner-release'
            entry['state'] = 'RELEASED'
            entry['release'] = {'at': iso_utc(now), 'evidence': evidence, 'holder_alive': status.state == 'unresolved',
                                'was': status.state, 'reason': status.reason[:200]}
            _write_queue_entry(state_path, entry)
            receipt_ok = _queue_receipt(state_path, 'released', entry, now, evidence=evidence, holder_alive=status.state == 'unresolved')
            return {'ok': True, 'receipt_ok': receipt_ok, 'label': entry['label'], 'holder_pid': holder['pid'],
                    'was': status.state, 'detail': status.reason[:200],
                    'reason': 'released %s (label %s, holder pid %d, was %s)' % (qid, entry['label'], holder['pid'], status.state)}
    except StateError as exc:
        return {'ok': False, 'reason': '%s: %s' % (exc.kind, exc)}
    except OSError as exc:
        return {'ok': False, 'reason': 'state-unwritable: %s' % exc}


def queue_cancel(state_path, qid, now=None, session_id=None):
    """Cancel a waiting or unclaimed-granted entry. Never signals a process."""
    now = now or datetime.now(timezone.utc)
    if not (isinstance(qid, str) and QUEUE_ID_RE.fullmatch(qid)):
        return {'ok': False, 'reason': 'invalid-request: bad queue id'}
    try:
        with state_lock(state_path):
            entries, problems = _queue_entries(state_path)
            if problems:
                return {'ok': False, 'reason': problems[0]}
            for entry in entries:
                if entry['id'] != qid:
                    continue
                if entry['state'] not in WAITING_STATES:
                    return {'ok': False, 'reason': '%s is %s; cancel never stops a running job%s' % (
                        qid, entry['state'], ' (stop the job itself, then queue advance records the release)'
                        if entry['state'] == 'CLAIMED' else '')}
                if session_id is not None and entry.get('session_id') != session_id:
                    return {'ok': False, 'reason': '%s belongs to another session' % qid}
                was = entry['state']
                entry['state'] = 'CANCELLED'
                _write_queue_entry(state_path, entry)
                _drop_marker(state_path, qid)
                receipt_ok = _queue_receipt(state_path, 'cancelled', entry, now, was=was)
                return {'ok': True, 'receipt_ok': receipt_ok, 'reason': 'cancelled %s' % qid}
            return {'ok': False, 'reason': 'no queue entry %s' % qid}
    except StateError as exc:
        return {'ok': False, 'reason': '%s: %s' % (exc.kind, exc)}
    except OSError as exc:
        return {'ok': False, 'reason': 'state-unwritable: %s' % exc}


# ---------------------------------------------------------------------------------------------------------------------
# Resource budget (SPE-150 PR4, enforced for lanes 2 and up by SPE-160). At the three lane sites (reserve, queue advance, queue
# claim) the budget below is computed and recorded beside the decision (a `budget` key in the result, a receipts line, the
# snapshot and status `budget` sections). The first heavy lane is still decided by the disk rules alone: it never reads the
# budget, so a failed host sample cannot stop a lone job. A lane beside a running job also needs the budget to pass (_budget_
# refusal): a sample, status ok, would_admit under the tier's cap and band GREEN; a missing sample means an effective cap of one.
# It persists nothing but receipts lines, and any failure to sample the host only marks the budget `unavailable`.
#
# Arithmetic, under the existing flock and over reservation records (host memory is never sampled inside the lock; a
# windowed host sample is taken BEFORE it):
#   projected = host_used + sum_r max(0, est_mem_r - measured_rss_r) + unmanaged_trees * UNMANAGED_ALLOWANCE + est_mem_new
# measured_rss_r (the holder's process subtree in the sample) counts only when the sample is newer than the record's
# `created`; an older or undated record is charged in full. A running heavy tree that no record accounts for is UNMANAGED: it
# adds the allowance (its own usage is already in host_used) and is never a refusal by itself. A legacy record (no class and
# no declared estimate) costs the whole memory budget and all cores; a legacy REQUEST needs the whole host, so it fits only
# beside no other workload. Who counts: live reservations (also past their TTL or unresolved), claimed orphans and unclaimed,
# unlapsed GRANTED queue entries, each at its recorded class cost.
# All numbers are guesses to be calibrated from `disk-admission.py measurements`; headroom is whole percent so a boundary
# comparison is exact.
SHADOW_NOTE = 'enforced for lanes 2+ only'
UNMANAGED_ALLOWANCE = 8 * GIB
HEADROOM_PERCENT = {'GREEN': 30, 'AMBER': 40}        # memory kept free: 0.30 / 0.40 of RAM
CPU_BUDGET_PERCENT = 100                              # cpu_slots may sum to cores x 1.0
SHADOW_DEADLINE_S = 3.0                              # overall wall-time cap on one host sample, ps rounds included
SHADOW_WINDOW_S = 2.0                                 # host sample window; memory-admission's own check uses 10 s
BAND_RANK = {'GREEN': 0, 'AMBER': 1, 'RED': 2}
REFERENCE_CLASS = 'build-crate'                       # the snapshot's "would a typical job fit" probe


def _legacy(record):
    return not any(key in record for key in ('class', 'mem_bytes', 'cpu_slots'))


def _created_time(text):
    try:
        return _parse_time(text) if isinstance(text, str) else None
    except ValueError:
        return None


def budget_holder(kind, record, created=None, pid=None, workload=None, granted_jobs=None):
    """Normalised cost record of one thing that occupies the budget. `created` is when its reservation began (None: charge in
    full); pid is None for a grant nobody has claimed yet (nothing runs, nothing is measured). A running Cargo-class holder with no
    recorded `granted_jobs` was started without a job limit, so it may use every core: `uncapped`."""
    return {'kind': kind, 'label': record['label'], 'class': record.get('class'), 'legacy': _legacy(record),
            'granted_jobs': granted_jobs, 'uncapped': kind != 'granted' and record.get('class') in GRANT_ENV and not granted_jobs,
            'mem_bytes': record.get('mem_bytes') or 0, 'cpu_slots': record.get('cpu_slots') or 0,
            'excl_keys': list(record.get('excl_keys') or []), 'excl_ids': [excl_identity(k) for k in record.get('excl_keys') or []],
            'created': _created_time(created), 'pid': pid,
            'members': [m['pid'] for m in (workload or {}).get('members', [])],
            'flags': [flag for flag in ('past_ttl', 'unresolved') if record.get(flag)]}


def budget_request(record, nbytes, label):
    return {'label': label, 'bytes': nbytes, 'class': record.get('class'), 'legacy': _legacy(record),
            'mem_bytes': record.get('mem_bytes') or 0, 'cpu_slots': record.get('cpu_slots') or 0,
            'test_threads': record.get('test_threads') or 0, 'excl_keys': list(record.get('excl_keys') or []),
            'excl_ids': [excl_identity(k) for k in record.get('excl_keys') or []]}


def _excl_ids(record):
    """One token list per key (excl_identity); a record built without them compares its keys as written."""
    ids = record.get('excl_ids')
    return ids if isinstance(ids, list) and len(ids) == len(record['excl_keys']) else [[k] for k in record['excl_keys']]


def budget_holders(live, orphans, entries, now, skip_id=None):
    """Holders for the budget from lane-site data: live reservations, claimed orphans (judged from their claim time) and the
    unlapsed GRANTED entries other than skip_id (the grant being claimed does not count against itself)."""
    holders = [budget_holder('reservation', r, r.get('created'), r['pid'], r.get('workload'), r.get('granted_jobs')) for r in live]
    holders += [budget_holder('orphan', e, e['holder'].get('claimed_at'), e['holder']['pid'], e['holder'].get('workload'),
                              e['holder'].get('granted_jobs')) for e in orphans]
    holders += [budget_holder('granted', e, None) for e in entries
                if e['state'] == 'GRANTED' and e['id'] != skip_id and not _entry_lapsed(e, now)]
    return holders


def _subtree_pids(rows, roots):
    """Every pid at or below any of `roots` in {pid: (ppid, rss_kib, cpu_s)}."""
    children = {}
    for pid, (ppid, _, _) in rows.items():
        children.setdefault(ppid, []).append(pid)
    seen, stack = set(), [r for r in roots if r in rows]
    while stack:
        pid = stack.pop()
        if pid not in seen:
            seen.add(pid)
            stack.extend(children.get(pid, ()))
    return seen


def _gib(value):
    return '%.1f GiB' % (value / GIB)


def _resource_reasons(projected, limit, headroom, cpu_used, cpu_need, cpu_limit):
    reasons = []
    if projected > limit:
        reasons.append('memory: projected %s > %s (RAM x (1 - %d%%))' % (_gib(projected), _gib(limit), headroom))
    if cpu_used + cpu_need > cpu_limit:
        reasons.append('cpu: %d slots in use + %d requested > %d cores' % (cpu_used, cpu_need, cpu_limit))
    return reasons


def class_aware_grant(request):
    """(mem_bytes, cpu_slots) a third lane would charge `request`, or None when its class is not one a third lane could admit.
    A build-crate is cut to its class min_jobs; a request already raised above the class default is not cut and not eligible,
    because an estimate may be raised and never lowered."""
    if request.get('legacy') or request.get('class') not in THIRD_LANE_CLASSES:
        return None
    spec = WORKLOAD_CLASSES[request['class']]
    if not spec.get('jobs'):
        return (request['mem_bytes'], request['cpu_slots']) if not request['mem_bytes'] and not request['cpu_slots'] else None
    default_mem = (spec['mem_base_mib'] + spec['mem_per_job_mib'] * spec['jobs']) * MIB
    if request['mem_bytes'] > default_mem or request['cpu_slots'] > spec['jobs']:
        return None
    return (spec['mem_base_mib'] + spec['mem_per_job_mib'] * spec['min_jobs']) * MIB, spec['min_jobs']


def budget_decision(host, reservations, request, caps):
    """Pure. What the resource budget WOULD decide for `request` beside `reservations` (shadow: not enforced).

    host: {'ram','used','cores','load1','time' (aware datetime),'window_s','rows','rows_prev','workloads','band' or
    'band_fn'(corrected load per core -> (band, reasons))} or None/{'error':..}. request: budget_request() or None for state
    only. caps: {'max_concurrent','free_bytes','reserved_bytes','floor'}. Returns a JSON-safe dict; `would_admit` honours the
    concurrency cap, `fits_if_cap_were_2` / `fits_if_cap_were_3` are the same verdict with the cap raised to 2 / 3, `resource_reasons` explains every
    non-cap refusal and `cap_reason` the cap.
    """
    out = {'shadow': SHADOW_NOTE, 'status': 'ok'}
    if not host or host.get('error') or any(host.get(k) is None for k in ('ram', 'used', 'cores')):
        return dict(out, status='unavailable', reason=(host or {}).get('error') or 'no host sample')
    ram, cores, rows, prev = host['ram'], host['cores'], host.get('rows') or {}, host.get('rows_prev') or {}
    sampled, window = host.get('time'), host.get('window_s') or 0
    managed, holders, residual, measured_cpu, load_credit, legacy = set(), [], 0, 0.0, 0.0, 0
    for h in reservations:
        pids = _subtree_pids(rows, ([h['pid']] if h['pid'] is not None else []) + h['members'])
        managed |= pids
        fresh = sampled is not None and h['created'] is not None and sampled > h['created']
        rss = sum(rows[p][1] for p in pids) * 1024 if fresh else 0
        rate = sum(max(0.0, rows[p][2] - prev[p][2]) for p in pids if p in prev) / window if fresh and window > 0 else 0.0
        slots = cores if h['legacy'] or h['uncapped'] else min(h['cpu_slots'], h['granted_jobs'] or h['cpu_slots'])
        load_credit += min(slots, rate)
        measured_cpu += rate
        legacy += h['legacy']
        charge = None if h['legacy'] else max(0, h['mem_bytes'] - rss)   # a legacy record is charged the whole budget below
        residual += charge or 0
        holders.append({'label': h['label'], 'kind': h['kind'], 'class': h['class'], 'legacy': h['legacy'], 'est_mem_bytes': h['mem_bytes'],
                        'measured_rss_bytes': rss, 'charge_bytes': charge, 'cpu_slots': slots, 'measured_cpu': round(rate, 2),
                        'counted_measurement': bool(fresh), 'flags': h['flags'], 'granted_jobs': h['granted_jobs']})
    unmanaged = [w for w in host.get('workloads') or []
                 if w.get('root_pid') is None or (w['root_pid'] not in managed and not managed & set(w.get('members') or []))]
    lpc = None
    if host.get('load1') is not None:
        lpc = max(0.0, host['load1'] - load_credit) / cores
    if host.get('band_fn'):
        band, band_reasons = host['band_fn'](lpc)
    else:
        band, band_reasons = host.get('band', 'GREEN'), host.get('band_reasons', [])
    headroom = HEADROOM_PERCENT['GREEN' if band == 'GREEN' else 'AMBER']
    limit = ram * (100 - headroom) // 100
    for entry in holders:
        if entry['legacy']:
            entry['charge_bytes'] = limit
    residual += limit * legacy
    allowance = len(unmanaged) * UNMANAGED_ALLOWANCE
    cpu_used = sum(e['cpu_slots'] for e in holders)
    cpu_limit = cores * CPU_BUDGET_PERCENT // 100
    count = sum(1 for h in reservations if not _is_normal(h))   # SPE-615: a Normal job is charged to memory and cpu, not to the heavy cap
    out.update(band=band, band_reasons=list(band_reasons), headroom_percent=headroom, ram_bytes=ram, host_used_bytes=host['used'],
               limit_bytes=limit, residual_bytes=residual, unmanaged_trees=len(unmanaged), unmanaged_allowance_bytes=allowance,
               cpu_slots_used=cpu_used, cpu_limit=cpu_limit, corrected_load_per_core=None if lpc is None else round(lpc, 2),
               count=count, holders=holders)
    base = host['used'] + residual + allowance
    out['projected_bytes'] = base
    cap = caps.get('max_concurrent', 0)
    out['max_concurrent'] = cap
    if request is None:
        return out
    reasons = []
    if band == 'RED':
        reasons.append('band RED: %s' % ('; '.join(band_reasons) or 'memory-admission refuses'))
    if request['legacy']:
        # No declared estimate means the legacy meaning: the whole budget and all cores, so only a free host fits it.
        if count or unmanaged:
            reasons.append('legacy request needs the whole budget and all cores: %d workload(s) and %d unmanaged tree(s) hold some'
                           % (count, len(unmanaged)))
        out['projected_bytes'] = base + limit
        cpu_need = cores
    else:
        out['projected_bytes'] = base + request['mem_bytes']
        cpu_need = request['cpu_slots']
        reasons += _resource_reasons(base + request['mem_bytes'], limit, headroom, cpu_used, cpu_need, cpu_limit)
    # Keys are compared by identity tokens (excl_identity, computed by budget_holder / budget_request at decision time): two keys clash
    # when they share any token, so two spellings of one directory clash and no clash of the raw strings is ever lost. The request's own
    # spelling is what a reason or receipt shows.
    taken = {}
    for tokens, key in zip(_excl_ids(request), request['excl_keys']):
        for token in tokens:
            taken.setdefault(token, set()).add(key)

    def held(h):
        return {token for tokens in _excl_ids(h) for token in tokens}
    shared = [(h, sorted({k for token in set(taken) & held(h) for k in taken[token]})) for h in reservations]
    shared = [(h, keys) for h, keys in shared if keys]
    clash = sorted({h['label'] for h, _ in shared})
    if clash:
        reasons.append('excl_key overlap with %s' % ', '.join(clash))
    # One row per clashing holder with its kind (no dedupe by label), so bounded backfill can tell a running claimed job from an unclaimed
    # grant or an orphan and fail closed on anything but the first.
    out['excl_clash'] = [{'label': h['label'], 'kind': h['kind'], 'keys': keys} for h, keys in shared]
    if caps.get('free_bytes') is not None and caps['free_bytes'] - caps.get('reserved_bytes', 0) - request['bytes'] < caps.get('floor', 0):
        reasons.append('byte floor: %s free - %s reserved - %s requested < %s' % (
            _gib(caps['free_bytes']), _gib(caps.get('reserved_bytes', 0)), _gib(request['bytes']), _gib(caps['floor'])))

    def fits(limit_count):
        return not reasons and count + 1 <= limit_count

    grant = class_aware_grant(request)
    if grant is None:
        aware = False
    else:   # the same refusals, with the request cut to the class-aware grant: only memory and cpu depend on it
        mem_need, slots_need = grant
        aware = not [r for r in reasons if r.split(':', 1)[0] not in ('memory', 'cpu')] and not _resource_reasons(
            base + mem_need, limit, headroom, cpu_used, slots_need, cpu_limit) and count + 1 <= 3

    out.update(resource_reasons=reasons, would_admit=fits(cap), fits_if_cap_were_2=fits(2 if cap > 0 else 0),
               fits_if_cap_were_3=fits(3 if cap > 0 else 0), fits_if_cap_were_4=fits(FOUR_LANE_CEILING if cap > 0 else 0),
               class_aware_eligible=grant is not None, class_aware_jobs=None if grant is None else grant[1],
               fits_if_class_aware_3=aware and cap > 0,
               cap_reason=None if count + 1 <= cap else 'cap: %d running + 1 > max concurrent %d' % (count, cap))
    jobs, threads = request['cpu_slots'], request['test_threads']
    floor_jobs = WORKLOAD_CLASSES.get(request['class'], {}).get('min_jobs') or 1
    if band == 'AMBER' and jobs:
        out['granted_jobs'], out['granted_test_threads'] = min(jobs, max(floor_jobs, jobs // 2)), max(1, threads // 2)
    elif band == 'GREEN':
        out['granted_jobs'], out['granted_test_threads'] = jobs, threads
    else:
        out['granted_jobs'] = out['granted_test_threads'] = 0
    return out


# Banded per-job caps (SPE-150 PR6, SPE-160). The one place the budget touches a job: a declared Cargo class gets its granted jobs and
# test threads exported to the child (class minimum when RED, declared figures when the budget is unavailable).
# Which variables a class exports is "what the class says": build classes cap Cargo and libtest; the workspace classes also cap
# nextest. VITEST_MAX_WORKERS rides with the test threads so an admitted `pnpm test` cannot fan out to the CPU count (SPE-581). Classes without an entry (light, remote, container-suite) export nothing, and so do legacy runs (no class).
GRANT_ENV = {
    'build-crate': ('CARGO_BUILD_JOBS', ('RUST_TEST_THREADS', 'VITEST_MAX_WORKERS')),
    'build-workspace': ('CARGO_BUILD_JOBS', ('RUST_TEST_THREADS', 'NEXTEST_TEST_THREADS', 'VITEST_MAX_WORKERS')),
    'build-cold-isolated': ('CARGO_BUILD_JOBS', ('RUST_TEST_THREADS', 'NEXTEST_TEST_THREADS', 'VITEST_MAX_WORKERS')),
}


def _lowered(existing, grant):
    """The value to export, or None to leave the job's own setting alone. Unset or empty takes the grant; a positive integer is
    lowered to the grant if above it; anything else (0, negative, 'default', 'num-cpus-2', garbage) has a meaning only the tool
    knows and is never touched."""
    if existing is None or not existing.strip():
        return grant
    text = existing.strip()
    if not (text.isascii() and text.isdigit()):
        return None
    digits = text.lstrip('0')
    if not digits:
        return None
    if len(digits) > 6:
        return grant   # int() raises past 4300 digits; any value this long is above every grant anyway
    return min(int(digits), grant)


def grant_env(budget, declared, environ):
    """{variable: value} to export to a job. Empty unless a Cargo class was declared. A budget that is status ok grants its band's
    jobs and threads (RED grants the class minimum, not nothing: a lane-1 job must not claim the whole machine); a budget that is
    present but unavailable falls back to what the job declared. No budget at all (sampling not requested) changes nothing. Never
    raises a variable the job already set above the grant."""
    spec = GRANT_ENV.get((declared or {}).get('class'))
    if not spec or not budget:
        return {}
    if budget.get('status') == 'ok':
        if 'granted_jobs' not in budget:
            return {}
        jobs, threads = budget.get('granted_jobs'), budget.get('granted_test_threads')
        if budget.get('band') == 'RED':
            jobs = threads = WORKLOAD_CLASSES[declared['class']].get('min_jobs')
    elif 'status' in budget:
        jobs, threads = declared.get('cpu_slots'), declared.get('test_threads')
    else:
        return {}
    out = {}
    wanted = ([(spec[0], jobs)] if type(jobs) is int and jobs > 0 else []) + (
        [(name, threads) for name in spec[1]] if type(threads) is int and threads > 0 else [])
    for name, grant in wanted:
        value = _lowered(environ.get(name), grant)
        if value is not None:
            out[name] = str(value)
    return out


def _granted_jobs(budget, declared, environ):
    """The CARGO_BUILD_JOBS value this job will actually run with, or None when it gets no limit (no budget, a class without Cargo
    variables, or a setting of its own that is not a positive integer).

    environ None means nothing is exec'd by this process: the `reserve` CLI and the non-exec `queue claim` CLI (SPE-171). The job
    is started later by a supervisor, so the limit recorded is the one the claim WOULD have exported (the band grant, or the declared
    slots when the budget is absent or unavailable) and the supervisor must export it as CARGO_BUILD_JOBS. Without a record the holder
    would be charged every core, which closed the second lane for a job that never asked for them. A holder with no declared Cargo
    class still records nothing and keeps the whole-budget legacy charge."""
    non_exec = environ is None
    # Deliberately {}: a lower CARGO_BUILD_JOBS in the claiming shell is not the supervisor's environment, so it is ignored and the
    # charge stays at the full band grant (conservative).
    try:
        value = grant_env(budget, declared, {} if non_exec else environ).get('CARGO_BUILD_JOBS')
        if not value and non_exec and (declared or {}).get('class') in GRANT_ENV:
            value = (declared or {}).get('cpu_slots')
        return int(value) if value else None
    except Exception:
        return None


# Class-level Cargo settings that do not depend on the budget (SPE-161). A build-cold-isolated job is a one-shot build in its own
# target directory: incremental compilation cannot be reused by a later run and was the largest measured source of target growth
# (357 GiB of session directories in the shared target, ADR 0017 / SPE-109). Warm classes keep Cargo's default. Only an unset
# variable is filled; a job that chose its own value keeps it, and no profile or toolchain setting is touched.
CLASS_ENV = {
    'build-cold-isolated': {'CARGO_INCREMENTAL': '0'},
}


def class_env(declared, environ):
    """{variable: value} the declared class implies, for variables the job left unset. Empty for other classes and legacy runs."""
    name = declared.get('class') if isinstance(declared, dict) else None
    defaults = CLASS_ENV.get(name) if isinstance(name, str) else None
    return {var: value for var, value in (defaults or {}).items() if var not in environ}


def apply_grant_env(budget, declared):
    """Export the grant and the class defaults into this process's environment, which the exec'd job inherits. Never raises."""
    for exports in (class_env, lambda d, e: grant_env(budget, d, e)):   # independent: one failing never skips the other
        try:
            os.environ.update(exports(declared, os.environ))
        except Exception:
            pass


HOLDER_ENV = 'CAE_ADMISSION_HOLDER'   # "<label>:<pid>" of the reservation the exec'd job runs under (SPE-174)


def export_holder_marker(label, pid):
    """Tell the exec'd job it already runs under a lane reservation, so a nested heavy wrapper (la-cargo) does not charge a second
    one. exec keeps the pid, so a nested wrapper accepts the marker only when pid is itself or one of its ancestors: a marker
    inherited by a process that outlived the job proves nothing. Never raises."""
    try:
        os.environ[HOLDER_ENV] = '%s:%d' % (label, pid)
    except Exception:
        pass


OWNER_RECEIPT = '.ca-owner.json'   # read by resource-lifecycle.py, which promotes a receipted idle private target to class A


def write_target_receipt(class_name, session_id, environ, home=None):
    """Record that this session created the isolated Cargo target the job will build into (SPE-163). Returns 'written' or
    'skipped:<why>'; never raises, never blocks the job.

    Ownership is claimed by creation only: the receipt is written when CARGO_TARGET_DIR is set explicitly and names a directory this
    call creates, so a job pointed at another session's target (even an empty one) cannot claim it. The machine-wide shared target
    (compared case-folded), anything inside it and anything containing it are refused, a symlink anywhere on the path is refused, and
    an existing receipt is never overwritten."""
    try:
        if class_name != 'build-cold-isolated':
            return 'skipped:class'
        if not (isinstance(session_id, str) and SESSION_RE.fullmatch(session_id)):
            return 'skipped:no-session'
        raw = environ.get('CARGO_TARGET_DIR')
        if not isinstance(raw, str) or not raw or '\0' in raw or not os.path.isabs(raw):
            return 'skipped:no-explicit-target'
        target = os.path.normpath(raw)
        real = os.path.realpath(target)
        if real != target:
            return 'skipped:symlink'      # any symlinked ancestor or leaf: the lexical and the real location must agree
        shared = os.path.realpath(os.path.join(str(home if home is not None else account_home()), '.cargo/shared-target'))
        # APFS is case-insensitive and realpath does not fold case: compare folded.
        fold = lambda text: unicodedata.normalize('NFC', text).casefold()
        a, b = fold(real).rstrip(os.sep), fold(shared).rstrip(os.sep)
        if a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep):
            return 'skipped:shared-target'
        os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
        try:
            os.mkdir(target, 0o700)       # ownership by creation: a directory that already exists is never claimed
        except FileExistsError:
            return 'skipped:not-created-here'
        fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                return 'skipped:not-private'
            receipt = os.open(OWNER_RECEIPT, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            with os.fdopen(receipt, 'w') as handle:
                json.dump({'schema': 1, 'session_id': session_id, 'reproducible': True, 'private': True,
                           'class': class_name, 'created': iso_utc(datetime.now(timezone.utc)),
                           'written_by': 'disk-admission'}, handle, sort_keys=True)
            return 'written'
        finally:
            os.close(fd)
    except Exception:
        return 'skipped:error'


def budget_line(budget):
    """One human line; always carries the shadow note."""
    if budget.get('status') != 'ok':
        return 'budget (%s): unavailable: %s' % (SHADOW_NOTE, budget.get('reason'))
    if 'would_admit' not in budget:
        return 'budget (%s): band %s, projected %s of %s, %d/%d cpu slots' % (
            SHADOW_NOTE, budget['band'], _gib(budget['projected_bytes']), _gib(budget['limit_bytes']), budget['cpu_slots_used'],
            budget['cpu_limit'])
    why = budget['resource_reasons'] + ([budget['cap_reason']] if budget['cap_reason'] else [])
    return 'budget (%s): would %s%s; fits_if_cap_were_2=%s; fits_if_cap_were_3=%s; fits_if_cap_were_4=%s; band %s; projected %s of %s; %d/%d cpu slots; lane check decided %s' % (
        SHADOW_NOTE, 'admit' if budget['would_admit'] else 'refuse', ' (%s)' % '; '.join(why) if why else '',
        str(budget['fits_if_cap_were_2']).lower(), str(budget['fits_if_cap_were_3']).lower(), str(budget.get('fits_if_cap_were_4')).lower(), budget['band'], _gib(budget['projected_bytes']), _gib(budget['limit_bytes']),
        budget['cpu_slots_used'] + budget.get('request_cpu_slots', 0), budget['cpu_limit'], budget.get('enforced', 'n/a'))


def _memory_module():
    from importlib.util import module_from_spec, spec_from_file_location
    spec = spec_from_file_location('memory_admission', Path(__file__).with_name('memory-admission.py'))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_host_sample(window_s=SHADOW_WINDOW_S, sleep=time.sleep, sample_fn=None, rows_fn=None, memory=None,
                     deadline_s=SHADOW_DEADLINE_S):
    """Windowed host sample for the shadow budget, taken OUTSIDE the admission lock, within an overall wall-time deadline
    (the window plus every ps/vm_stat/lsof round). Never raises: a failure or a missed deadline returns {'error': ...}; the
    abandoned worker thread is a daemon that only reads and cannot affect any decision."""
    import threading
    box = {}

    def work():
        box['sample'] = _read_host_sample(window_s, sleep, sample_fn, rows_fn, memory)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(deadline_s)
    return box.get('sample') or {'error': 'host-sample-timeout: no sample within %g s' % deadline_s}


def _read_host_sample(window_s, sleep, sample_fn, rows_fn, memory):
    try:
        memory = memory or _memory_module()
        sample_fn, rows_fn = sample_fn or memory.take_sample, rows_fn or _process_rows
        first, rows_prev = sample_fn(), rows_fn()
        sleep(window_s)
        second, rows = sample_fn(), rows_fn()
        view = memory.budget_view(first, second)
        if rows is None or rows_prev is None:
            return {'error': 'process table unreadable'}
        return {'ram': view['ram'], 'used': view['used_bytes'], 'cores': view['cores'], 'load1': view['load1'],
                'time': datetime.fromtimestamp(second['time'], timezone.utc), 'window_s': max(0.0, second['time'] - first['time']),
                'rows': rows, 'rows_prev': rows_prev, 'workloads': view['workloads'],
                'band_fn': lambda load_per_core: memory.budget_band(view['m'], load_per_core)}
    except Exception as exc:   # observation must never change an admission outcome
        return {'error': 'host-sample-unavailable: %s' % type(exc).__name__}


def _host_or_error(host_fn):
    if host_fn is None:
        return None
    try:
        return host_fn() or {'error': 'no host sample'}
    except Exception as exc:
        return {'error': 'host-sample-unavailable: %s' % type(exc).__name__}


def _shadow_site(host, site, label, build, tier, free_bytes, reserved, enforced_admit):
    """The budget record for one lane site. The lane check has already decided (`enforced_admit`); this only reports.

    `build()` returns (holders, request) and runs here, inside the guard: it runs under the admission lock on records that
    may be malformed, and a failure must only mark the budget unavailable, never change or abort the lane decision."""
    try:
        holders, request = build()
        caps = {'max_concurrent': heavy_lane_cap(tier), 'free_bytes': free_bytes, 'reserved_bytes': reserved, 'floor': HEAVY_FLOOR}
        budget = budget_decision(host, holders, request, caps)
        budget.update(site=site, label=label, enforced='admit' if enforced_admit else 'refuse')
        if request is not None:
            budget['request_cpu_slots'] = request['cpu_slots']
        return budget
    except Exception as exc:   # never BaseException: Ctrl-C and exit must still work
        return {'shadow': SHADOW_NOTE, 'status': 'unavailable', 'site': site, 'label': label,
                'reason': 'budget-computation-failed: %s' % type(exc).__name__}


def _compact_budget(budget):
    keys = ('shadow', 'status', 'reason', 'site', 'enforced', 'band', 'would_admit', 'fits_if_cap_were_2', 'fits_if_cap_were_3', 'fits_if_cap_were_4',
            'resource_reasons', 'cap_reason', 'class_aware_eligible', 'class_aware_jobs', 'fits_if_class_aware_3', 'projected_bytes',
            'limit_bytes', 'cpu_slots_used', 'cpu_limit', 'count', 'max_concurrent',
            'unmanaged_trees', 'granted_jobs', 'granted_test_threads')
    return {k: budget[k] for k in keys if k in budget}


def _budget_receipt(state_path, entry, now, budget):
    """Append the shadow verdict to the existing receipts log (the only thing the shadow budget persists). Under the lock."""
    try:
        if budget.get('status') == 'ok':
            _queue_receipt(state_path, 'shadow-budget', entry, now, budget=_compact_budget(budget))
    except Exception:   # a receipt is observation; it must never abort the lane decision
        pass


def _with_budget(result, budget):
    return result if budget is None else dict(result, budget=budget)


def _mark_enforced(budget, admitted):
    """Record on the budget the verdict the lane site actually reached (it was computed before the verdict was known)."""
    if budget is not None and 'enforced' in budget:
        budget['enforced'] = 'admit' if admitted else 'refuse'


def _budget_refusal(budget, in_use):
    """Why the resource budget refuses one more heavy job beside `in_use` running ones, or None. Lane 1 (in_use 0) is admitted by
    the disk rules alone; every later lane needs a host sample, a budget that is ok, would_admit under the tier's cap and band
    GREEN. A missing or failed sample is a refusal: the effective cap is then one lane."""
    if in_use == 0:
        return None
    if not budget:
        return 'budget: no host sample, so a heavy lane beside a running job is not admitted'
    if budget.get('status') != 'ok':
        return 'budget: unavailable (%s), so a heavy lane beside a running job is not admitted' % budget.get('reason')
    why = list(budget.get('resource_reasons') or [])
    if budget.get('band') != 'GREEN' and not any(r.startswith('band RED') for r in why):
        why.append('band %s: a heavy lane beside a running job needs GREEN' % budget.get('band'))
    if not why and not budget.get('would_admit'):
        why.append(budget.get('cap_reason') or 'budget would not admit')
    return 'budget: ' + '; '.join(why) if why else None


def _fourth_lane_refusal(budget, in_use, free, reserved, nbytes):
    """Why a fourth lane (in_use == 3, four-lane mode on) is refused, or None. Every condition of the lane-2+ budget still applies;
    on top of them lane 4 needs measured capacity: the free space left after all reservations and this request stays at or above
    FOURTH_LANE_MARGIN, no unmanaged process tree, and no holder past its time limit or unresolved. Pure: no I/O, no latch."""
    if not _four_lane_mode() or in_use != 3:
        return None
    unmet = []
    base = _budget_refusal(budget, in_use)
    if base:
        unmet.append(base[len('budget: '):])
    left = free - reserved - nbytes
    if left < FOURTH_LANE_MARGIN:
        unmet.append('%.1f GiB free after all reservations and this request, %.0f GiB required' % (left / GIB, FOURTH_LANE_MARGIN / GIB))
    if budget and budget.get('status') == 'ok':
        if budget.get('unmanaged_trees'):
            unmet.append('%d unmanaged process tree(s) running' % budget['unmanaged_trees'])
        flagged = sorted(h.get('label', '?') for h in budget.get('holders') or [] if h.get('flags'))
        if flagged:
            unmet.append('holder(s) past their time limit or unresolved: %s' % ', '.join(flagged))
    return 'budget: lane 4 needs ' + '; '.join(unmet) if unmet else None


def _third_lane_refusal(lane, free, reserved, nbytes):
    """Why lane 3 is refused for want of disk margin, or None: the free space left after every reservation and this request must stay
    at or above HEAVY_FLOOR + THIRD_LANE_MARGIN. Any other lane is None. Pure: no I/O, no latch, independent of the host sample."""
    if lane != 3:
        return None
    left, need = free - reserved - nbytes, HEAVY_FLOOR + THIRD_LANE_MARGIN
    if left >= need:
        return None
    return 'budget: lane 3 needs %.1f GiB free after all reservations and this request, %.0f GiB required' % (left / GIB, need / GIB)


def _fourth_lane_margin_refusal(lane, free, reserved, nbytes):
    """Why lane 4 is refused for want of disk margin, or None: with four-lane mode on, the free space left after every reservation and
    this request must stay at or above FOURTH_LANE_MARGIN. Any other lane, or four-lane mode off, is None. Pure: no I/O, no latch,
    independent of the host sample. Head protection uses it for the head's own lane, mirroring _third_lane_refusal."""
    if lane != 4 or not _four_lane_mode():
        return None
    left = free - reserved - nbytes
    if left >= FOURTH_LANE_MARGIN:
        return None
    return 'budget: lane 4 needs %.1f GiB free after all reservations and this request, %.0f GiB required' % (left / GIB, FOURTH_LANE_MARGIN / GIB)


def _lane_refusal(budget, in_use, free, reserved, nbytes, entry=None, running=None):
    """The one budget-side refusal at a lane site. With four-lane mode on, lanes 3 and 4 are given only to a stamped queue entry
    (an unstamped head blocks the queue: first in, first out beats utilisation); lane 4 also needs _fourth_lane_refusal's capacity.
    Lane 3 needs _third_lane_refusal's disk margin in every mode. Otherwise exactly _budget_refusal."""
    if _four_lane_mode() and entry is not None and in_use >= 2 and not _stamped(entry):
        return 'budget: lane %d needs a stamped runner (head %s)' % (in_use + 1, entry.get('id', '?'))
    return (_fourth_lane_refusal(budget, in_use, free, reserved, nbytes) or _third_lane_refusal(in_use + 1, free, reserved, nbytes)
            or _budget_refusal(budget, in_use if running is None else running))   # `running`: any holder, Normal ones included (SPE-615)


# The closed set of `blocker_why` values: why _excl_only_blockers refused a head whose only refusal is an exclusion key.
BLOCKER_DISQUALIFIED_WHY = ('past-ttl', 'unresolved', 'orphan', 'unclaimed-grant', 'queue-id-mismatch', 'no-keys', 'holder-unknown')


def _excl_only_blockers(budget, in_use, lanes, floor_ok, free, reserved, entry, live, entries):
    """(blockers, why): the jobs whose exclusion keys alone refuse `entry`, or (None, why). Pure. The pivot must have a free lane, the
    disk floor, an ok budget in band GREEN within the cap, and no refusal but the excl_key overlap (the same budget without it must pass
    _lane_refusal); otherwise (None, None). Every clashing holder must be a live reservation, not past its time limit nor unresolved,
    with keys: one with a queue id must match a CLAIMED queue entry (label and pid); one without a queue id was made outside the queue
    and is a blocker of kind 'outside-queue' (SPE-613: live_reservations already dropped a dead or reused holder). An orphan, an unclaimed
    grant or anything else has no known release path and disqualifies backfill (fail closed); `why` is a BLOCKER_DISQUALIFIED_WHY value."""
    if in_use >= lanes or not floor_ok or not budget or budget.get('status') != 'ok' or budget.get('band') != 'GREEN':
        return None, None
    clash, reasons = budget.get('excl_clash') or [], list(budget.get('resource_reasons') or [])
    if budget.get('cap_reason') or not clash or len(reasons) != 1 or not reasons[0].startswith('excl_key overlap with '):
        return None, None
    if _lane_refusal(dict(budget, resource_reasons=[], would_admit=True), in_use, free, reserved, entry['bytes'], entry):
        return None, None
    claimed = {e['id']: e for e in entries if e['state'] == 'CLAIMED'}
    by_label = {r['label']: r for r in live}
    blockers = []
    for row in clash:
        kind, record = row.get('kind'), by_label.get(row.get('label'))
        if kind != 'reservation':
            return None, 'orphan' if kind == 'orphan' else 'unclaimed-grant' if kind == 'granted' else 'holder-unknown'
        if record is None:
            return None, 'holder-unknown'
        if record.get('past_ttl'):
            return None, 'past-ttl'
        if record.get('unresolved'):
            return None, 'unresolved'
        if not row.get('keys'):
            return None, 'no-keys'
        expires = iso_utc(record['expires_at']) if isinstance(record.get('expires_at'), datetime) else record.get('expires')
        queue_id = record.get('queue_id')
        if queue_id is None:
            blockers.append({'id': 'res:%s' % record['label'], 'kind': 'outside-queue', 'label': record['label'], 'pid': record['pid'],
                             'keys': list(row['keys']), 'expires': expires})
            continue
        holder = claimed.get(queue_id)
        if holder is None or holder['label'] != record['label'] or holder['holder']['pid'] != record['pid']:
            return None, 'queue-id-mismatch'
        blockers.append({'id': holder['id'], 'kind': 'queue', 'label': record['label'], 'pid': record['pid'], 'keys': list(row['keys']),
                         'expires': expires})
    return blockers, None


def _floor_only_blockers(budget, in_use, lanes, floor_ok, free, entry):
    """[] when `entry` (the oldest waiting head) is refused by the disk floor alone and could not start even with nothing reserved, else
    None. Pure. The head must have a free lane and a host budget with no exclusion clash; beside a running job (in_use > 0) that budget must also be ok,
    band GREEN, within the cap, with the byte floor as its only resource reason (on lane 1 the budget enforces nothing, so its band and
    memory reasons are ignored); and free - entry bytes must already be below HEAVY_FLOOR. Its wait then ends only when free space grows from
    outside the queue, so a small later job's declared bytes cannot delay it: the head would be refused with or without that job. As
    soon as the head would fit on an empty queue (free - bytes >= HEAVY_FLOOR) this returns None and the pass drains instead, so
    backfill can never keep a head from a disk that has become large enough (SPE-188). An empty list means no job's release is awaited."""
    if floor_ok or in_use >= lanes or free - entry['bytes'] >= HEAVY_FLOOR:
        return None
    if in_use == 0:
        # Lane 1 is admitted by the disk rules alone (_budget_refusal): its shadow budget enforces nothing, so a band other than GREEN or
        # a projected-memory reason cannot be why the head waits. Requiring them to be clean hid a floor-only head for 6 h on 2026-12-07
        # (AMBER, 'memory: projected ...'): no later entry was evaluated and no backfill-decision was written. An exclusion clash is
        # still another refusal. Lane 2+ keeps the strict check below.
        if not budget or budget.get('excl_clash'):
            return None   # no host sample at all: the candidate check below needs one, so fail closed as before
    else:
        if not budget or budget.get('status') != 'ok' or budget.get('band') != 'GREEN' or budget.get('cap_reason'):
            return None
        reasons = list(budget.get('resource_reasons') or [])
        if budget.get('excl_clash') or len(reasons) != 1 or not reasons[0].startswith('byte floor:'):
            return None   # exactly the disk-floor reason: memory, CPU or an exclusion key are other refusals
    if _lane_refusal(dict(budget, resource_reasons=[], would_admit=True), in_use, free, 0, 0, entry):
        return None
    return []


def _loss_baseline_path(state_path):
    return queue_dir(state_path) / BACKFILL_BASELINE_FILE


def _read_loss_baseline(state_path):
    """The persisted {head_id, baseline_free_bytes, first_seen} record, or None when missing, unreadable or not exactly that shape. The file
    is three fixed keys (well under 300 bytes), so it cannot grow; a malformed one is treated as absent and rewritten under the lock."""
    try:
        record = _read_small_json(_loss_baseline_path(state_path), limit=512)
    except (OSError, ValueError):
        return None
    if (not isinstance(record, dict) or set(record) != {'head_id', 'baseline_free_bytes', 'first_seen'}
            or not isinstance(record['head_id'], str) or not QUEUE_ID_RE.fullmatch(record['head_id'])
            or type(record['baseline_free_bytes']) is not int or not 0 <= record['baseline_free_bytes'] < 1 << 50
            or not isinstance(record['first_seen'], str) or len(record['first_seen']) > 40):
        return None
    return record


def _drop_loss_baseline(state_path, head_id=None):
    """Remove the baseline (only when it belongs to `head_id`, if one is given). Under the state lock; a missing file is fine."""
    if head_id is not None:
        record = _read_loss_baseline(state_path)
        if record is not None and record['head_id'] != head_id:
            return
    try:
        _loss_baseline_path(state_path).unlink()
    except OSError:
        pass   # absent, or not removable: a stale record names another head and is ignored and rewritten on the next floor-blocked pass


def _loss_baseline_sync(state_path, head, free, reserved, now):
    """Keep the free-space baseline of the waiting head in step with what this pass sees, and return it (bytes) or None. Under the lock.

    The head is floor-blocked when it could not start even on an empty queue (free - bytes < HEAVY_FLOOR). The first pass that sees that
    records free - reserved (usable space once every declared reservation is counted, the same figure the floor check uses) with the
    head's id. The same head keeps its baseline however long it waits (a transient lane or key refusal is not a reset); a different
    head, or a head that now fits on an empty queue, discards it. None when the head is not floor-blocked or the record cannot be written
    (fail closed: no floor-only backfill without a baseline)."""
    blocked = free - head['bytes'] < HEAVY_FLOOR
    record = _read_loss_baseline(state_path)
    if record is not None and (record['head_id'] != head['id'] or not blocked):
        _drop_loss_baseline(state_path)
        record = None
    if not blocked:
        return None
    if record is not None:
        return record['baseline_free_bytes']
    baseline = max(0, free - reserved)
    try:
        write_json_atomic(_loss_baseline_path(state_path), {'head_id': head['id'], 'baseline_free_bytes': baseline,
                                                           'first_seen': iso_utc(now)})
    except OSError:
        return None
    return baseline


def _loss_after(baseline, free, reserved, cand_bytes):
    """Usable space the waiting head has lost since its baseline, if a candidate of `cand_bytes` were admitted and kept all it declared.
    Never negative: space reclaimed beyond the baseline gives no credit beyond zero loss (and the baseline never moves up)."""
    return max(0, baseline - (free - reserved - cand_bytes))


def _per_pass_memo(fn):
    """`fn` answering once per argument tuple for the length of one queue pass: bounds the `ps` forks a pass makes without changing what
    any check sees. An exception is not cached, so every caller still fails closed on its own."""
    cache = {}

    def memo(*args):
        if args not in cache:
            cache[args] = fn(*args)
        return cache[args]
    return memo


def _excl_id_set(entry):
    """Every identity token of the entry's keys: two such sets intersect exactly when some pair of keys clashes."""
    return {token for k in entry.get('excl_keys') or [] for token in excl_identity(k)}


def _protects_head(host, head, cand, blockers, live, orphans, granted, now, lane_tier, free, reserved, in_use, lanes, latch=False,
                   hysteresis=0, mem_hysteresis=0):
    """(ok, math): would `head` still be admitted once its blockers release, with `cand` granted beside everything else? Pure.

    Declared reservations only: the disk check counts every current reservation, the blockers included (a release is not credited
    before it happens), plus the candidate and the head. The lane check frees only the blockers' lanes, against the lane cap of the tier
    the measured free space falls to once every reservation and the candidate are written (free - reserved - candidate, with the disk
    latch carried), so a candidate that would shrink the tier below the lanes the head needs is refused. Memory and CPU run the budget
    for the head with the blockers removed (their load credit too) and the candidate as an unclaimed grant charged its full declared
    size, on the same host sample; it must give no refusal, band GREEN and fit the cap. No helper projects the SPE-117 memory latch
    (pressure, swap, compressor) from declared bytes, so the projection used is that budget: band GREEN and the projected memory, the
    candidate and the head included, under the GREEN limit. The blockers' measured memory stays in the sample: conservative.

    `hysteresis` (bytes) is extra disk headroom required above HEAVY_FLOOR. A new grant passes BACKFILL_HYSTERESIS so free-space jitter
    between grant and claim cannot revoke it; the claim-time recheck keeps the default 0 (the plain floor). It only ever refuses more.
    math['hysteresis_refused'] is True when that margin was the sole reason for the refusal.

    `mem_hysteresis` (bytes) is the same margin for memory: the head's projected bytes must sit at least that far under its limit. It is
    reported through the same hysteresis_refused flag, with math['mem_margin'] holding limit minus projection."""
    projected_free = free - reserved - cand['bytes']
    tier_after = tier(projected_free)
    lanes_after = heavy_lane_cap(tier_after, next_latch(projected_free, {'latch': latch}))
    math = {'free': free, 'reserved': reserved, 'cand_bytes': cand['bytes'], 'head_bytes': head['bytes'], 'floor': HEAVY_FLOOR,
            'disk_left': free - reserved - cand['bytes'] - head['bytes'], 'in_use': in_use, 'lanes': lanes,
            'tier_after': tier_after, 'lanes_after': lanes_after, 'hysteresis': hysteresis, 'mem_hysteresis': mem_hysteresis, 'mem_margin': None, 'hysteresis_refused': False, 'head_stamped': _stamped(head), 'cap': None, 'band_after': None,
            'head_projected': None, 'head_limit': None, 'head_cpu': None, 'cpu_limit': None}
    cap = math['cap'] = min(lanes, lanes_after, heavy_lane_cap(lane_tier, latch))
    ok = math['disk_left'] >= HEAVY_FLOOR and in_use + 1 - len(blockers) < cap
    # The head takes the lane after the candidate's, once the blockers have released: the same lane-3 disk margin must hold for it,
    # or a candidate could be judged protective and the head then refused at lane 3 (starvation).
    ok = ok and not _third_lane_refusal(in_use + 2 - len(blockers), free, reserved + cand['bytes'], head['bytes'])
    # Lane 4 has the same starvation shape: a candidate must not use up the 200 GiB margin the head will need once it is the fourth job.
    ok = ok and not _fourth_lane_margin_refusal(in_use + 2 - len(blockers), free, reserved + cand['bytes'], head['bytes'])
    # With four-lane mode on, an unstamped entry is refused lanes 3 and 4 (_lane_refusal): a candidate must not push an unstamped head there.
    ok = ok and not (_four_lane_mode() and in_use + 2 - len(blockers) >= 3 and not _stamped(head))
    try:
        gone = {b['label'] for b in blockers}
        holders = [h for h in budget_holders(live, orphans, granted, now) if not (h['kind'] == 'reservation' and h['label'] in gone)]
        holders.append(budget_holder('granted', cand))
        caps = {'max_concurrent': cap, 'free_bytes': free, 'reserved_bytes': reserved + cand['bytes'], 'floor': HEAVY_FLOOR}
        verdict = budget_decision(host, holders, budget_request(head, head['bytes'], head['label']), caps)
    except Exception:   # malformed records under the lock: no backfill, never an aborted advance
        return False, math
    if verdict.get('status') != 'ok':
        return False, math
    math.update(head_projected=verdict['projected_bytes'], head_limit=verdict['limit_bytes'],
                head_cpu=verdict['cpu_slots_used'] + (head.get('cpu_slots') or 0),
                cpu_limit=verdict['cpu_limit'], band_after=verdict['band'])
    ok = ok and not verdict['resource_reasons'] and verdict['band'] == 'GREEN' and not verdict['cap_reason']
    math['mem_margin'] = verdict['limit_bytes'] - verdict['projected_bytes']
    # A legacy head (no class, mem_bytes or cpu_slots) projects past its limit with a GREEN band; that margin is not a sliver, so only a
    # non-negative margin under the requested one counts, and the claim-time default of 0 never refuses.
    mem_sliver = mem_hysteresis > 0 and 0 <= math['mem_margin'] < mem_hysteresis
    if ok and (math['disk_left'] < HEAVY_FLOOR + hysteresis or mem_sliver):
        math['hysteresis_refused'] = True
        ok = False
    return ok, math


def _overtaken_head(entries, entry, now):
    """The oldest unlapsed waiting entry queued before `entry`, or None. A GRANTED entry with one is a backfilled grant: an in-order
    pass grants the head first and stops at the first entry that does not fit (the same durable rule the in-flight count uses, so a
    rotated receipt log cannot hide it)."""
    earlier = [e for e in entries if e['state'] in ('QUEUED', 'ELIGIBLE') and _queue_order(e) < _queue_order(entry)
               and not _entry_lapsed(e, now) and not _queued_after_grant(e, entry) and not _is_maintenance(e)]
    return min(earlier, key=_queue_order) if earlier else None


def _backfill_protection_lost(host, entry, entries, live, orphans, now, result, reserved, in_use, lanes, state_path=None):
    """None, or (kind, head id) when `entry` is a backfilled grant whose head protection no longer holds at claim time. The head must be
    admitted outright or refused solely by the exclusion key of claimed running jobs (_excl_only_blockers), and _protects_head must hold
    with this grant charged beside everything else. Without a host sample nothing can be shown: ('no-host-sample', head id)."""
    head = _overtaken_head(entries, entry, now)
    if head is None:
        return None
    if host is None or host.get('error'):
        return ('no-host-sample', head['id'])
    others = [e for e in entries if e['id'] != entry['id']]
    granted = [e for e in others if e['state'] == 'GRANTED' and not _entry_lapsed(e, now)]
    held = in_use + sum(1 for e in granted if not _is_maintenance(e))
    reserved_all = reserved + sum(e['bytes'] for e in granted)
    free = result['free_bytes']
    floor_ok = free - reserved_all - head['bytes'] >= HEAVY_FLOOR
    budget = _shadow_site(host, 'claim-backfill', head['label'], lambda: (budget_holders(live, orphans, others, now),
                          budget_request(head, head['bytes'], head['label'])), result['tier'], free, reserved_all, True)
    if held < lanes and floor_ok and not _lane_refusal(budget, held, free, reserved_all, head['bytes'], head):
        blockers = []
    else:
        blockers, _ = _excl_only_blockers(budget, held, lanes, floor_ok, free, reserved_all, head, live, entries)
        if blockers is None and _floor_only_blockers(budget, held, lanes, floor_ok, free, head) is not None:
            # SPE-188: the head waits for free space alone and would be refused without this grant too; the grant's own disk fit was
            # judged at grant time and is rechecked by the claim path's plain floor, so it cannot delay the head. The cumulative-loss cap
            # (SPE-188) is judged again here against the same persisted baseline: space the head's wait has lost since then, including
            # this grant's declared bytes, must still be within BACKFILL_LOSS_CAP. A grant made before the baseline existed is left alone.
            baseline = _read_loss_baseline(state_path) if state_path is not None else None
            if (baseline is not None and baseline['head_id'] == head['id']
                    and _loss_after(baseline['baseline_free_bytes'], free, reserved_all, entry['bytes']) > BACKFILL_LOSS_CAP):
                return ('loss-cap', head['id'])
            return None
        if blockers is None:
            return ('head-not-excl-only', head['id'])
    ok, _ = _protects_head(host, head, entry, blockers, live, orphans, granted, now, result['tier'], free, reserved_all, held, lanes,
                           result['latch'])
    return None if ok else ('head-unprotected', head['id'])


def _waiter_proven_alive(entry, token_fn):
    """True only when the entry's declared waiter is positively alive (same start token). No waiter, a gone or reused pid and an
    uninspectable one are all False: a waiter-less hand-off is never backfilled, because nobody may be there to claim the lane."""
    waiter = entry.get('waiter')
    if not waiter:
        return False
    try:
        current = token_fn(waiter['pid'])
    except Exception:
        return False
    return current is not None and current == waiter['start_token']


def _backfill_candidate(state_path, cand, backfill, host, result, live, orphans, granted, entries, now, in_use, reserved, lanes, waiter_fn):
    """One later entry in candidate mode: 'stop' (no lane left), None (refused; its keys join the skipped set, so a later entry can never
    overtake it on a shared key) or the receipt fields of a qualifying candidate. Every lane check of the head applies to it."""
    keys = _excl_id_set(cand)
    free = result['free_bytes']
    if in_use >= lanes:
        return 'stop'
    reason = None   # the first refusal in the order the checks run: a closed BACKFILL_DECISION_REASONS value
    if keys & backfill['keys']:
        reason = 'key-overlap-pivot' if keys & _excl_id_set(backfill['head']) else 'key-overlap-skipped'
    elif not _waiter_proven_alive(cand, waiter_fn):
        reason = 'waiter-not-alive'
    elif free - reserved - cand['bytes'] < HEAVY_FLOOR:
        reason = 'disk-floor'
    else:
        budget = None
        if host is not None:
            budget = _shadow_site(host, 'backfill', cand['label'], lambda: (
                budget_holders(live, orphans, granted, now), budget_request(cand, cand['bytes'], cand['label'])), result['tier'], free, reserved, True)
        if _lane_refusal(budget, in_use, free, reserved, cand['bytes'], cand):
            reason = 'lane-refusal'
        else:
            if backfill.get('floor_only'):
                # The head waits for free space alone (_floor_only_blockers): the candidate must fit by itself with the grant-time margin.
                math = {'free': free, 'reserved': reserved, 'cand_bytes': cand['bytes'], 'head_bytes': backfill['head']['bytes'],
                        'floor': HEAVY_FLOOR, 'hysteresis': BACKFILL_HYSTERESIS, 'disk_left': free - reserved - cand['bytes']}
                baseline = backfill.get('loss_baseline')
                math.update(loss_baseline=baseline, loss_cap=BACKFILL_LOSS_CAP,
                            loss_after=None if baseline is None else _loss_after(baseline, free, reserved, cand['bytes']))
                if math['disk_left'] < HEAVY_FLOOR + BACKFILL_HYSTERESIS:
                    reason = 'head-unprotected-hysteresis'
                elif baseline is None or math['loss_after'] > BACKFILL_LOSS_CAP:
                    reason = 'cumulative-loss-cap'   # SPE-188: no baseline to count from, or the head would end up too far from fitting
            else:
                ok, math = _protects_head(host, backfill['head'], cand, backfill['blockers'], live, orphans, granted, now, result['tier'],
                                          free, reserved, in_use, lanes, result['latch'], BACKFILL_HYSTERESIS, BACKFILL_MEM_HYSTERESIS)
                if not ok:
                    reason = _head_unprotected_part(math, backfill['blockers'])
    if reason:
        backfill['keys'] |= keys
        _log_backfill_decision(state_path, backfill, cand, now, 'refused', reason,
                               {key: math.get(key) for key in ('loss_baseline', 'loss_after', 'loss_cap')}
                               if reason == 'cumulative-loss-cap' else None)
        return None
    if backfill.get('floor_only'):
        verdict = {'blocked_id': backfill['pivot'], 'blockers': [], 'reason': 'head-floor-only', 'math': math,
                   'in_flight': backfill['in_flight'] + backfill['taken'], 'cap': BACKFILL_MAX, 'priority': _priority_rank(cand)}
    else:
        blocker = backfill['blockers'][0]   # the first stays in blocker_id / blocker_label / excl_key for older readers
        verdict = {'blocked_id': backfill['pivot'], 'blocker_id': blocker['id'], 'blocker_label': blocker['label'], 'excl_key': blocker['keys'][0],
                   'blockers': [{'id': b['id'], 'kind': b.get('kind'), 'label': b['label'], 'pid': b.get('pid'), 'keys': list(b['keys']),
                                 'expires': b.get('expires')} for b in backfill['blockers']],
                   'reason': 'head-excl-only', 'math': math, 'in_flight': backfill['in_flight'] + backfill['taken'], 'cap': BACKFILL_MAX,
                   'priority': _priority_rank(cand)}
    if cand.get('requeue_capable') is not True:
        # SPE-176: a waiter started before the re-queue logic (or a wrapper that cannot reach a runner with it) would exit 77 on a revoke
        # and lose the job's place. Such an entry is never backfilled, ON or OFF; it is skipped like any refused candidate, so its keys
        # still hold every later same-key entry behind it. One shadow receipt per (pivot, candidate) per window says why.
        backfill['keys'] |= keys
        if not _recent_backfill_shadow(queue_dir(state_path) / 'receipts.jsonl', backfill['pivot'], cand['id'], now):
            _queue_receipt(state_path, 'backfill-shadow', cand, now, memory_gate='not-asked', skipped='no-requeue-capability', **verdict)
        _log_backfill_decision(state_path, backfill, cand, now, 'refused', 'no-requeue-capability')
        return None
    return verdict


# The closed vocabulary of `backfill-decision` reasons, one per refusal site of a backfill candidate (SPE-176 decision log). `qualified`
# is the grant; `memory-gate`, `in-flight-cap`, `blocker-disqualified` (logged against the head) and `outranked` (a qualifier that lost
# the SPE-613 priority pick) are the refusals made by advance itself rather than by _backfill_candidate.
BACKFILL_DECISION_REASONS = ('qualified', 'key-overlap-pivot', 'key-overlap-skipped', 'no-requeue-capability', 'waiter-not-alive', 'disk-floor',
                             'lane-refusal', 'head-unprotected-disk', 'head-unprotected-lanes', 'head-unprotected-lane3-margin', 'head-unprotected-lane4-margin', 'head-unprotected-budget',
                             'head-unprotected-hysteresis', 'cumulative-loss-cap', 'memory-gate', 'in-flight-cap', 'blocker-disqualified', 'outranked',
                             'other')


def _head_unprotected_part(math, blockers):
    """Which part of _protects_head refused, from the figures it returns: disk first, then lanes, then the lane-3 margin, then the lane-4 margin, then the grant-time hysteresis (only when every other part passed), else the budget (memory, CPU, band)."""
    if math['disk_left'] < HEAVY_FLOOR:
        return 'head-unprotected-disk'
    if math['in_use'] + 1 - len(blockers) >= math['cap']:
        return 'head-unprotected-lanes'
    if _third_lane_refusal(math['in_use'] + 2 - len(blockers), math['free'], math['reserved'] + math['cand_bytes'], math['head_bytes']):
        return 'head-unprotected-lane3-margin'
    if _fourth_lane_margin_refusal(math['in_use'] + 2 - len(blockers), math['free'], math['reserved'] + math['cand_bytes'], math['head_bytes']):
        return 'head-unprotected-lane4-margin'
    if _four_lane_mode() and math['in_use'] + 2 - len(blockers) >= 3 and not math.get('head_stamped', True):
        return 'head-unprotected-lanes'
    if math.get('hysteresis_refused'):
        return 'head-unprotected-hysteresis'
    return 'head-unprotected-budget'


def _backfill_decisions(path, head, now):
    """{candidate id: newest `backfill-decision` line inside the window} for one head (tail of the log only, same read as the shadow limiter)."""
    found = {}
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, 'rb') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return found
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - RECEIPT_ROTATE_BYTES))
            raw = handle.read(RECEIPT_ROTATE_BYTES + 1).decode('utf-8', 'replace')
    except OSError:
        return found
    for text in reversed(raw.splitlines()):
        try:
            line = json.loads(text)
            if (line.get('event') == 'backfill-decision' and line.get('blocked_id') == head and line['id'] not in found
                    and (now - _parse_time(line['ts'])).total_seconds() < BACKFILL_SHADOW_WINDOW_S):
                found[line['id']] = line
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return found


def _log_backfill_decision(state_path, backfill, cand, now, outcome, reason, extra=None):
    """One `backfill-decision` receipt: the head (blocked_id), its blockers, the candidate (id, label) and why it was granted or refused.

    Only while BACKFILL_ENABLED (the OFF path keeps its shadow receipts). Written only when (head, candidate, outcome, reason, blocker set)
    differs from the newest line inside BACKFILL_SHADOW_WINDOW_S, so an unchanged refusal is logged once per window rather than once per
    poll. Pure logging: it reads the receipt tail and appends one line, no admission decision depends on either, and any failure of
    either is swallowed so the decision it describes is never affected."""
    try:
        if not BACKFILL_ENABLED:
            return
        reason = reason if reason in BACKFILL_DECISION_REASONS else 'other'
        blockers = sorted(b['id'] for b in backfill['blockers'])
        seen = backfill.setdefault('decisions', {})
        if 'loaded' not in seen:   # one tail read per pass, and the lines this pass writes are added below
            seen['loaded'] = _backfill_decisions(queue_dir(state_path) / 'receipts.jsonl', backfill['pivot'], now)
        last = seen['loaded'].get(cand['id'])
        if last and ((last.get('outcome'), last.get('reason'), last.get('blocker_ids'), last.get('blocker_why'))
                     == (outcome, reason, blockers, (extra or {}).get('blocker_why'))):
            return
        fields = {'blocked_id': backfill['pivot'], 'blocker_id': backfill['blockers'][0]['id'] if backfill['blockers'] else None,
                  'blocker_ids': blockers, 'outcome': outcome,
                  'reason': reason, 'in_flight': backfill['in_flight'] + backfill['taken'], 'cap': BACKFILL_MAX,
                  'priority': _priority_rank(cand)}
        if extra:
            fields.update(extra)   # SPE-188: loss_baseline / loss_after / loss_cap, byte counts only
        if _queue_receipt(state_path, 'backfill-decision', cand, now, **fields):
            seen['loaded'][cand['id']] = dict(fields, id=cand['id'], ts=iso_utc(now))
    except Exception as failure:   # logging only: a failure here must never abort or change an advance (queue_advance catches only StateError, OSError)
        _report_backfill_log_failure(failure)


_BACKFILL_LOG_FAILURES_REPORTED = set()


def _report_backfill_log_failure(failure):
    """Debug aid for the swallowed failure above: with ADMISSION_DEBUG set, one stderr line per exception type per process; silent by default.
    It touches no admission state and never raises, so it cannot change a decision."""
    try:
        kind = type(failure).__name__
        if not os.environ.get('ADMISSION_DEBUG') or kind in _BACKFILL_LOG_FAILURES_REPORTED:
            return
        _BACKFILL_LOG_FAILURES_REPORTED.add(kind)
        sys.stderr.write('disk-admission: backfill-decision log failed (%s): %s\n' % (kind, str(failure)[:200]))
    except Exception:
        return


def _recent_backfill_shadow(path, pivot, cand, now):
    """True when the newest backfill-shadow line for this (pivot, candidate) pair is inside the window (tail of the log only)."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, 'rb') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return False
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - RECEIPT_ROTATE_BYTES))
            raw = handle.read(RECEIPT_ROTATE_BYTES + 1).decode('utf-8', 'replace')
    except OSError:
        return False
    for text in reversed(raw.splitlines()):
        try:
            line = json.loads(text)
            if line.get('event') == 'backfill-shadow' and line.get('id') == cand and line.get('blocked_id') == pivot:
                return (now - _parse_time(line['ts'])).total_seconds() < BACKFILL_SHADOW_WINDOW_S
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return False


def _budget_allows(budget, in_use):
    return _budget_refusal(budget, in_use) is None


def _state_budget(host, state_path, now, tier, free_bytes, live, entries, orphans):
    """Budget section for snapshot and status: the occupied budget plus a probe with the reference class."""
    try:
        reserved = sum(r['bytes'] for r in live) + sum(e['bytes'] for e in orphans)
    except Exception:
        reserved = 0
    holders = []

    def build(request=None):
        holders[:] = budget_holders(live, orphans, entries, now)
        return holders, request

    state = _shadow_site(host, 'state', None, build, tier, free_bytes, reserved, True)
    if state['status'] == 'ok':
        spec = WORKLOAD_CLASSES[REFERENCE_CLASS]
        probe = budget_request({'class': REFERENCE_CLASS, 'mem_bytes': (spec['mem_base_mib'] + spec['mem_per_job_mib'] * spec['jobs']) * MIB,
                                'cpu_slots': spec['jobs'], 'test_threads': spec['jobs']}, spec['disk_gib'] * GIB, 'reference')
        verdict = _shadow_site(host, 'state', None, lambda: (holders, probe), tier, free_bytes, reserved, True)
        if verdict['status'] == 'ok':
            state['reference'] = dict({'class': REFERENCE_CLASS}, **{k: verdict[k] for k in (
                'would_admit', 'fits_if_cap_were_2', 'fits_if_cap_were_3', 'fits_if_cap_were_4', 'resource_reasons', 'cap_reason',
                'granted_jobs', 'granted_test_threads')})
    state.pop('enforced', None)
    return state


def declared_summary(records):
    """One row per reservation that declared a class or estimate; empty for legacy reservations. Read-only display."""
    return [dict({'label': r['label'], 'pid': r['pid']}, **_declared_fields(r)) for r in records if any(_declared(r))]


SNAPSHOT_SCHEMA = 1
SNAPSHOT_NAME = 'snapshot.json'
STALE_AFTER_S = 120
# Flip only once an installed, operator-enabled gate has been proven end to end.
GATE_PROVEN_WIRED = False


def snapshot_age_s(record, now=None):
    """Seconds since the snapshot's ts; consumers must treat > 120 as stale."""
    stamp = datetime.fromisoformat(record['ts'].replace('Z', '+00:00'))
    return ((now or datetime.now(timezone.utc)) - stamp).total_seconds()


def snapshot_is_fresh(record, now=None, max_age=STALE_AFTER_S):
    """False for stale, future-dated (beyond 5s of skew) or malformed snapshots."""
    try:
        return -5 <= snapshot_age_s(record, now) <= max_age
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def read_snapshot(state_path):
    """The published snapshot; StateError when missing, unreadable or not this schema. Read-only."""
    path = state_path.with_name(SNAPSHOT_NAME)
    _refuse_symlinks(path)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError as exc:
        raise StateError('snapshot unreadable: %s' % exc, 'snapshot-unreadable')
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise StateError('snapshot is not a regular file', 'snapshot-unreadable')
        try:
            record = json.loads(handle.read(65536))
        except (OSError, ValueError) as exc:
            raise StateError('snapshot unreadable: %s' % exc, 'snapshot-unreadable')
    if not isinstance(record, dict) or record.get('schema') != SNAPSHOT_SCHEMA or not isinstance(record.get('ts'), str):
        raise StateError('snapshot has the wrong schema', 'snapshot-unreadable')
    return record


def snapshot(state_path, source_fn=measure_with_source, now=None, token_fn=process_token, table_fn=None, host_fn=None):
    """Publish the host resource snapshot, then sample each reservation holder outside the lock. host_fn adds the SHADOW
    `budget` section (sampled before the lock)."""
    now = now or datetime.now(timezone.utc)
    record = _snapshot(state_path, source_fn, now, token_fn, table_fn, _host_or_error(host_fn))
    if 'error' not in record:
        _measure(state_path, 'snapshot', record.get('free_bytes'), now)
    return record


def _snapshot(state_path, source_fn, now, token_fn, table_fn=None, host=None):
    """Refresh state and publish the host resource snapshot next to it."""
    seen = {}

    def free():
        value, seen['source'] = source_fn()
        return value

    try:
        with state_lock(state_path):
            result = _evaluate_locked(None, state_path, free, now)
            live, problems = live_reservations(state_path, now, token_fn, table_fn)
            blockers = list(problems)
            blockers += ['reservation-unresolved: %s (pid %d) keeps its lane and %d bytes: %s' % (
                r['label'], r['pid'], r['bytes'], r['unresolved']) for r in live
                if r.get('unresolved') and not r['unresolved'].startswith(('holder-uninspectable', 'process-table-unreadable'))]
            blockers += ['reservation-past-ttl-holder-alive: %s (pid %d) is past its time limit but still running; '
                         'its lane stays occupied until it exits or is released' % (r['label'], r['pid'])
                         for r in live if r.get('past_ttl')]
            if result['tier'] is None:
                blockers.insert(0, result['reason'])
            elif result['latch']:
                blockers.insert(0, 'latched until free space reaches 50 GiB')
            elif heavy_lane_cap(result['tier']) == 0:
                blockers.insert(0, 'tier %s is below stable' % result['tier'])
            lanes = heavy_lane_cap(result['tier'], result['latch'])
            record = {'schema': SNAPSHOT_SCHEMA, 'ts': iso_utc(now),
                      'free_bytes': result['free_bytes'], 'tier': result['tier'], 'latch': result['latch'],
                      'heavy_lanes_allowed': lanes, 'active_heavy_jobs': len(live),
                      'reserved_bytes': sum(r['bytes'] for r in live),
                      'protection': 'wired' if GATE_PROVEN_WIRED else 'advisory-not-wired',
                      'blockers': blockers, 'source': seen.get('source')}
            if declared_summary(live):
                record['workloads'] = declared_summary(live)   # display only: no decision reads it
            if host is not None and result['tier'] is not None:
                try:
                    entries, queue_problems = _queue_entries(state_path)
                    entries = [] if queue_problems else entries
                    record['budget'] = _state_budget(host, state_path, now, result['tier'], result['free_bytes'], live, entries,
                                                     _claimed_orphans(entries, live, token_fn, table_fn, state_path))
                except (StateError, OSError, ReservationError, ValueError) as exc:   # the shadow section never fails a snapshot
                    record['budget'] = {'shadow': SHADOW_NOTE, 'status': 'unavailable', 'reason': 'records unreadable: %s' % exc}
            write_json_atomic(state_path.with_name(SNAPSHOT_NAME), record)
            return record
    except StateError as exc:
        return {'error': '%s: %s' % (exc.kind, exc)}
    except OSError as exc:
        return {'error': 'state-unwritable: %s' % exc}


def status_budget(state_path, result, host_fn, now=None):
    """Read-only `budget` section for `status`: unlocked reads of the records, no verification writes. Shadow: not enforced."""
    now = now or datetime.now(timezone.utc)
    host = _host_or_error(host_fn)
    try:
        live = _reservation_holders(state_path)
        entries, problems = _queue_entries(state_path)
        entries = [] if problems else entries
        orphans = _claimed_orphans(entries, live, process_token, None, None)
        return _state_budget(host, state_path, now, result['tier'], result['free_bytes'], live, entries, orphans)
    except (StateError, OSError, ReservationError) as exc:
        return {'shadow': SHADOW_NOTE, 'status': 'unavailable', 'reason': 'records unreadable: %s' % exc}


REFUSED_EXIT = 77
REFRESH_LABEL = 'com.coding-agent-environment.admission-snapshot'
REFRESH_INTERVAL_S = 60  # well inside STALE_AFTER_S, so a missed run does not make consumers refuse at once


def build_refresher_plist(python, script):
    """launchd user agent that republishes the snapshot. No KeepAlive; output goes nowhere because the published
    record is the product (a stale snapshot is what `snapshot --check-fresh` reports), so no log can grow."""
    return plistlib.dumps({
        'Label': REFRESH_LABEL,
        'ProgramArguments': [python, script, 'snapshot', '--json'],
        'StartInterval': REFRESH_INTERVAL_S,
        'RunAtLoad': True,
        'EnvironmentVariables': {'HOME': str(account_home()), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'},
        'StandardOutPath': '/dev/null',
        'StandardErrorPath': '/dev/null',
    }).decode()


def _exec_job(program, args):
    """exec the job with default signal dispositions: Python ignores SIGPIPE and SIGXFSZ and exec inherits that,
    which would make `sh -c 'yes | head -1'` behave differently under the wrapper than without it."""
    for name in ('SIGPIPE', 'SIGXFSZ'):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_DFL)
    os.execvp(program, args)


def run_reserved(label, nbytes, argv, state_path, free_fn=measure_free_bytes, ttl=DEFAULT_TTL, allow_long=False,
                 exec_fn=_exec_job, declared=None, host_fn=None):
    """Reserve for this very process, then exec the job: nothing runs before admission.

    execv keeps the pid and the start time, so the reservation is held by the job itself and ends with it
    (lazy reaping handles exit and pid reuse; a live holder keeps its lane past its TTL). A refusal never execs and returns 77; a failed exec
    releases the reservation and returns 127. Every message goes to stderr; the exit code is the contract,
    and it is authoritative only until the job starts (after exec the exit code is the job's own).
    """
    # Only the program must be non-empty: `git commit -m ''` and `sh -c ''` are legitimate jobs.
    if not argv or not all(isinstance(part, str) and '\0' not in part for part in argv) or not argv[0]:
        print('refused: invalid-request: a command is required after --', file=sys.stderr)
        return REFUSED_EXIT
    result = reserve(label, nbytes, os.getpid(), state_path, free_fn, ttl=ttl, allow_long=allow_long, declared=declared, host_fn=host_fn,
                     grant_environ=os.environ)
    if not result['admit']:
        print(result['reason'], file=sys.stderr)
        if result.get('budget'):
            print(budget_line(result['budget']), file=sys.stderr)
        return REFUSED_EXIT
    if sys.stderr.isatty():
        print(result['reason'], file=sys.stderr)  # never injected into a captured job stderr
        if result.get('budget'):
            print(budget_line(result['budget']), file=sys.stderr)
    apply_grant_env(result.get('budget'), declared)
    try:
        write_target_receipt((declared or {}).get('class'), ((declared or {}).get('owner') or {}).get('session_id'), os.environ)
    except Exception:
        pass   # a receipt problem never fails or delays the job
    export_holder_marker(label, os.getpid())
    try:
        exec_fn(argv[0], argv)
    except OSError as exc:
        release(label, state_path)
        print('exec failed: %s' % exc, file=sys.stderr)
        return 127
    return 0  # only reachable with an injected exec_fn


def _add_workload_args(parser):
    parser.add_argument('--class', dest='workload_class', help='declared workload class (%s); recorded, not yet used to admit' %
                        ', '.join(sorted(WORKLOAD_CLASSES)))
    parser.add_argument('--mem-gib', type=float, dest='mem_gib', help='declared memory estimate; may raise the class default, never lower it')
    parser.add_argument('--cpus', type=int, dest='cpus', help='declared CPU slots; may raise the class default, never lower it')
    parser.add_argument('--external-enrolment', dest='external_enrolment', metavar='FILE',
                        help='opt-in: the volume enrolment (mount path and stable volume UUID) the proof is checked against, read fresh')
    parser.add_argument('--external-proof', dest='external_proof', metavar='FILE',
                        help='opt-in: a JSON proof file written by the external-target route (mount identity, free space, charge). With it the '
                             'internal disk is charged the class residual instead of the class default; refused when stale or mismatched')
    parser.add_argument('--no-cargo-target', action='store_true', dest='no_cargo_target',
                        help='the job runs no Cargo build (a pure-Python gate): the class takes no Cargo-target exclusion. Memory, CPU and disk '
                             'are still charged; never declare it for a job that can invoke cargo')


def _declared_from_args(args, nbytes, session_id=None, ticket=None, argv=None):
    """(fields, error) for the CLI: resolves the declared class and estimates without executing anything."""
    external, ext_fields = None, {}
    proof = getattr(args, 'external_proof', None)
    enrol_path = getattr(args, 'external_enrolment', None)
    if proof or enrol_path:
        if not (proof and enrol_path):
            return None, 'invalid-request: external target refused: --external-proof and --external-enrolment go together'
        proof_doc, why = load_external_proof(proof)
        enrolment, why2 = load_external_proof(enrol_path)
        if why or why2:
            return None, 'invalid-request: external target refused: ' + (why or why2)
        job_target = _cargo_target_dir(os.environ, account_home(), os.getcwd(), argv)
        external, ext_fields, why = verify_external_target(proof_doc, enrolment, job_target, datetime.now(timezone.utc).timestamp(),
                                                           external_dev_of('/System/Volumes/Data'), label=getattr(args, 'label', None))
        if why:
            return None, 'invalid-request: external target refused: ' + why
    fields, error = resolve_workload(args.workload_class, args.mem_gib, args.cpus, nbytes, session_id=session_id, ticket=ticket, argv=argv,
                                     cargo_target=not getattr(args, 'no_cargo_target', False), external=external)
    if fields is not None and ext_fields and not error:
        fields = dict(fields, **ext_fields)
    return fields, error


def build_parser():
    # No free-space or state-path flags: the measurement and its record must not be forgeable from argv.
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    check = commands.add_parser('check', allow_abbrev=False, help='exit 0 to admit, 77 to refuse')
    check.add_argument('--weight', choices=WEIGHTS, required=True)
    check.add_argument('--class', dest='workload_class', help='heavy only: the declared workload class; its reduced disk floor applies only when the '
                       'command after -- proves it (ADR 0017 revision 20), else the universal 100 GiB floor')
    check.add_argument('job', nargs=argparse.REMAINDER, help='-- COMMAND [ARG...], the job whose class is declared')
    status = commands.add_parser('status', allow_abbrev=False, help='report the current tier and latch')
    status.add_argument('--json', action='store_true', required=True)
    take = commands.add_parser('reserve', allow_abbrev=False, help='reserve bytes for one heavy job')
    take.add_argument('--bytes', type=int, required=True, dest='nbytes')
    take.add_argument('--pid', type=int, required=True)
    take.add_argument('--label', required=True)
    take.add_argument('--ttl-s', type=int, default=DEFAULT_TTL, dest='ttl', help='seconds, at most 4 h unless --max-hold')
    take.add_argument('--max-hold', action='store_true', dest='allow_long', help='allow a hold of up to 24 h')
    _add_workload_args(take)
    shot = commands.add_parser('snapshot', allow_abbrev=False, help='publish the host resource snapshot')
    mode = shot.add_mutually_exclusive_group(required=True)
    mode.add_argument('--json', action='store_true', help='write and print a fresh snapshot')
    mode.add_argument('--check-fresh', action='store_true', help='read-only: exit 0 when the snapshot is fresh, else 77')
    shot.add_argument('--max-age', type=int, default=STALE_AFTER_S, help='seconds, 1..120; with --check-fresh only')
    meas = commands.add_parser('measurements', allow_abbrev=False, help='read-only summary of the measured workload peaks')
    meas.add_argument('--json', action='store_true')
    commands.add_parser('refresher-plist', allow_abbrev=False, help='print the snapshot-refresher launchd agent; installs nothing')
    go = commands.add_parser('run', allow_abbrev=False, help='reserve bytes for this process, then exec the job')
    go.add_argument('--bytes', type=int, required=True, dest='nbytes')
    go.add_argument('--label', required=True)
    go.add_argument('--ttl-s', type=int, default=DEFAULT_TTL, dest='ttl', help='seconds, at most 4 h unless --max-hold')
    go.add_argument('--max-hold', action='store_true', dest='allow_long')
    _add_workload_args(go)
    go.add_argument('--queue-id', dest='queue_id', help='claim a granted heavy-lane queue entry (revalidated first)')
    go.add_argument('job', nargs=argparse.REMAINDER, help='-- COMMAND [ARG...]')
    drop = commands.add_parser('release', allow_abbrev=False, help='release a reservation by label')
    drop.add_argument('--label', required=True)
    queue = commands.add_parser('queue', allow_abbrev=False, help='heavy-lane queue: enqueue, advance, status, cancel, release')
    qcmds = queue.add_subparsers(dest='queue_command', required=True)
    enq = qcmds.add_parser('enqueue', allow_abbrev=False, help='queue a heavy job; argv is hashed, never stored')
    enq.add_argument('--label', required=True)
    enq.add_argument('--ticket', action='append', required=True, dest='tickets')
    enq.add_argument('--repo', required=True)
    enq.add_argument('--worktree', required=True)
    enq.add_argument('--harness', choices=HARNESSES, required=True)
    enq.add_argument('--session-id', required=True, dest='session_id')
    enq.add_argument('--bytes', type=int, required=True, dest='nbytes')
    enq.add_argument('--wait-s', type=int, default=QUEUE_WAIT_S, dest='wait_s')
    enq.add_argument('--again', action='store_true')
    enq.add_argument('--requeue-capable', action='store_true', dest='requeue_capable',
                     help='the waiter re-queues the job itself if a backfilled grant is revoked or lapses (SPE-176); only such entries '
                          'are ever backfilled')
    enq.add_argument('--requeue-of', dest='requeue_of', metavar='QID',
                     help='with --again: replace this EXPIRED entry of the same job, session and waiter whose backfilled grant was revoked '
                          'or lapsed unclaimed, keeping its FIFO position (SPE-176)')
    enq.add_argument('--waiter-pid', type=int, dest='waiter_pid',
                     help='the supervising wrapper (this command, its parent or an ancestor); if it exits, advance cancels the entry')
    _add_workload_args(enq)
    enq.add_argument('job', nargs=argparse.REMAINDER, help='-- COMMAND [ARG...]')
    adv = qcmds.add_parser('advance', allow_abbrev=False, help='expire lapsed entries and grant the first in line if a lane is free')
    adv.add_argument('--grant-s', type=int, default=QUEUE_GRANT_S, dest='grant_s')
    qst = qcmds.add_parser('status', allow_abbrev=False, help='read-only listing with the handoff commands')
    qst.add_argument('--json', action='store_true', required=True)
    qst.add_argument('--id', dest='qid', default=None,
                     help='read only this entry (its own file), not the whole queue listing; a waiter polls with it')
    clm = qcmds.add_parser('claim', allow_abbrev=False, help='claim a granted entry for a supervising --pid; does not exec')
    clm.add_argument('--id', required=True, dest='qid')
    clm.add_argument('--label', required=True)
    clm.add_argument('--bytes', type=int, required=True, dest='nbytes')
    clm.add_argument('--pid', type=int, required=True, help='the live process of this user that holds the lane until it exits')
    clm.add_argument('--ttl-s', type=int, default=DEFAULT_TTL, dest='ttl')
    clm.add_argument('--max-hold', action='store_true', dest='allow_long')
    _add_workload_args(clm)
    clm.add_argument('job', nargs=argparse.REMAINDER, help='-- COMMAND [ARG...] (the exact job the grant was queued for)')
    trial = qcmds.add_parser('trial-report', allow_abbrev=False, help='read-only evidence for a third heavy lane; writes nothing')
    trial.add_argument('--since', required=True, help='ISO time with timezone; jobs claimed from then on')
    trial.add_argument('--until', help='ISO time with timezone (default now)')
    trial.add_argument('--baseline-since', dest='baseline_since', help='ISO time: take the solo baseline from an earlier window')
    trial.add_argument('--baseline-until', dest='baseline_until')
    trial.add_argument('--policy', choices=('cap-3', 'class-aware'), default='cap-3',
                       help='which third-lane policy the fits criterion judges (default: a flat cap of 3)')
    trial.add_argument('--json', action='store_true')
    qcx = qcmds.add_parser('cancel', allow_abbrev=False, help='cancel a waiting or unclaimed entry')
    qcx.add_argument('--id', required=True, dest='qid')
    qcx.add_argument('--session-id', dest='session_id', help='refuse unless the entry belongs to this session')
    qrl = qcmds.add_parser('release', allow_abbrev=False, help='owner release of a claimed entry that cannot be proved finished')
    qrl.add_argument('--id', required=True, dest='qid')
    qrl.add_argument('--session-id', dest='session_id', help='the entry\'s own session id (proves ownership)')
    qrl.add_argument('--confirm-ended', action='store_true', dest='confirm_ended',
                     help='state that you verified the claimed job and everything it started has ended')
    return parser


def _is_strict_ancestor(pid, ppid_fn=None, limit=64):
    """True when pid is a strict ancestor of this process (this command exits right after claiming, so itself would
    consume the grant for nothing); unknown means False (fail closed). Name kept for the callers' readability."""
    def ppid_of(p):
        done = subprocess.run(['/bin/ps', '-o', 'ppid=', '-p', str(p)], capture_output=True, text=True, timeout=5,
                              stdin=subprocess.DEVNULL, env={'LC_ALL': 'C', 'PATH': '/bin:/usr/bin'})
        return int(done.stdout.strip()) if done.returncode == 0 and done.stdout.strip().isdigit() else None

    ppid_fn = ppid_fn or ppid_of
    current = os.getppid()
    for _ in range(limit):
        if current == pid:
            return True
        try:
            current = ppid_fn(current)
        except (OSError, subprocess.SubprocessError, ValueError):
            return False
        if current is None or current <= 1:
            return False
    return False


def _queue_cli(args, state_path, free_fn, host_fn=None):
    command = args.queue_command
    if command == 'enqueue':
        if args.job[:1] != ['--']:
            print('refused: invalid-request: put -- between the options and the command', file=sys.stderr)
            return REFUSED_EXIT
        declared, error = _declared_from_args(args, args.nbytes, args.session_id, args.tickets[0] if args.tickets else None, args.job[1:])
        if error:
            print(json.dumps({'ok': False, 'reason': error}))
            return REFUSED_EXIT
        out = queue_enqueue(state_path, args.label, args.tickets, args.repo, args.worktree, args.harness, args.session_id,
                            args.nbytes, args.job[1:], again=args.again, wait_s=args.wait_s, declared=declared,
                            waiter_pid=args.waiter_pid, requeue_of=args.requeue_of, requeue_capable=args.requeue_capable)
    elif command == 'advance':
        out = queue_advance(state_path, free_fn, grant_s=args.grant_s, host_fn=host_fn, memory_fn=_memory_precondition,
                            normal_memory_fn=_memory_precondition_normal)
        out['ok'] = out['reason'] in ('ok',) or bool(out['granted'] or out['expired'] or out['eligible']) or out['reason'] in (
            'lane occupied',) or out['reason'].startswith(('no heavy lane', 'budget:', 'memory-gate:', 'maintenance-drain:'))
    elif command == 'claim':
        if args.pid <= 0 or not _is_strict_ancestor(args.pid):
            print(json.dumps({'ok': False, 'reason': 'invalid-request: --pid must be a live ancestor of this command '
                                                     '(the supervising process that runs it), not an arbitrary process'}))
            return REFUSED_EXIT
        if args.job[:1] != ['--']:
            print(json.dumps({'ok': False, 'reason': 'invalid-request: put -- between the options and the command'}))
            return REFUSED_EXIT
        declared, error = _declared_from_args(args, args.nbytes, argv=args.job[1:])
        if error:
            print(json.dumps({'ok': False, 'reason': error}))
            return REFUSED_EXIT
        out = queue_claim(state_path, args.qid, args.label, args.nbytes, args.job[1:], os.getcwd(), free_fn, pid=args.pid,
                          ttl=args.ttl, allow_long=args.allow_long, memory_fn=lambda: _memory_precondition(), normal_memory_fn=_memory_precondition_normal,
                          exec_fn=lambda program, argv: None, declared=declared, host_fn=host_fn)
        out.pop('exit', None)
        jobs = _entry_granted_jobs(state_path, args.qid) if out.get('ok') else None
        if out.get('ok'):
            out['holder_marker'] = '%s:%d' % (args.label, args.pid)   # the supervisor exports it as HOLDER_ENV for the job it runs
        if jobs:
            out['cargo_build_jobs'] = jobs
            out['warning'] = ('the holder is charged %d cpu slots: the supervising process must run the job with CARGO_BUILD_JOBS=%d '
                              'or lower' % (jobs, jobs))
    elif command == 'trial-report':
        since, until = _trial_time(args.since), _trial_time(args.until) if args.until else None
        base_since, base_until = _trial_time(args.baseline_since), _trial_time(args.baseline_until)
        if since is None or (args.until and until is None) or bool(args.baseline_since) != bool(args.baseline_until) or (
                args.baseline_since and (base_since is None or base_until is None)):
            print(json.dumps({'ok': False, 'reason': 'invalid-request: times must be ISO 8601 with a timezone; '
                                                     'give both baseline bounds or neither'}))
            return REFUSED_EXIT
        report = trial_report(state_path, since, until, (base_since, base_until) if args.baseline_since else None, policy=args.policy)
        print(json.dumps(report, sort_keys=True) if args.json else format_trial_report(report))
        return 0 if report.get('ok') else REFUSED_EXIT
    elif command == 'cancel':
        out = queue_cancel(state_path, args.qid, session_id=args.session_id)
    elif command == 'release':
        out = queue_release(state_path, args.qid, session_id=args.session_id, confirm_ended=args.confirm_ended)
    else:
        out = dict(queue_status(state_path, qid=args.qid), ok=True)
    print(json.dumps(out, sort_keys=True))
    return 0 if out.get('ok') else REFUSED_EXIT


def main(argv=None, free_fn=measure_free_bytes, state_path=None, host_fn=None):
    state_path = state_path or default_state_path()
    if host_fn is None and free_fn is measure_free_bytes:
        host_fn = read_host_sample   # an injected free-space reading means a test or a caller that wants no host sampling
    args = build_parser().parse_args(argv)
    if args.command == 'refresher-plist':
        script = Path(__file__).resolve()
        if str(script).startswith(('/tmp/', '/private/tmp/', '/var/folders/', '/private/var/folders/')):
            print('warning: %s is scratch space; run refresher-plist from the stable merged checkout' % script,
                  file=sys.stderr)
        print(build_refresher_plist(sys.executable, str(script)), end='')
        return 0
    if args.command == 'run':
        if args.job[:1] != ['--']:
            print('refused: invalid-request: put -- between the options and the command', file=sys.stderr)
            return REFUSED_EXIT
        job = args.job[1:]
        declared, error = _declared_from_args(args, args.nbytes, argv=job)
        if error:
            print('refused: ' + error, file=sys.stderr)
            return REFUSED_EXIT
        if args.queue_id:
            out = queue_claim(state_path, args.queue_id, args.label, args.nbytes, job, os.getcwd(), free_fn, ttl=args.ttl,
                              allow_long=args.allow_long, declared=declared, host_fn=host_fn, grant_environ=os.environ)
            if not out['ok']:
                print(out['reason'], file=sys.stderr)
            return out['exit'] if not out['ok'] else 0
        return run_reserved(args.label, args.nbytes, job, state_path, free_fn, args.ttl, args.allow_long, declared=declared,
                            host_fn=host_fn)
    if args.command == 'measurements':
        summary = measurements_summary(state_path)
        print(json.dumps(summary, sort_keys=True) if args.json else format_measurements(summary))
        return 0
    if args.command == 'queue':
        return _queue_cli(args, state_path, free_fn, host_fn)
    if args.command in ('reserve', 'release'):
        declared, error = _declared_from_args(args, args.nbytes) if args.command == 'reserve' else ({}, None)
        if error:
            print('refused: ' + error)
            return REFUSED_EXIT
        result = (reserve(args.label, args.nbytes, args.pid, state_path, free_fn, ttl=args.ttl, allow_long=args.allow_long,
                          declared=declared, host_fn=host_fn)
                  if args.command == 'reserve' else release(args.label, state_path))
        print(result['reason'])
        if args.command == 'reserve' and result['admit']:
            jobs = _reserved_jobs(state_path, args.label)
            if jobs:
                print('cargo_build_jobs=%d: the holder is charged %d cpu slots; the supervising process must run the job with '
                      'CARGO_BUILD_JOBS=%d or lower' % (jobs, jobs, jobs))
        if result.get('budget') and sys.stderr.isatty():
            print(budget_line(result['budget']), file=sys.stderr)
        return 0 if result['admit'] else REFUSED_EXIT
    if args.command == 'snapshot' and args.check_fresh:
        if not 0 < args.max_age <= STALE_AFTER_S:
            # A caller may tighten the staleness rule but never relax it.
            print('refused: --max-age must be between 1 and %d seconds' % STALE_AFTER_S)
            return REFUSED_EXIT
        try:
            fresh = snapshot_is_fresh(read_snapshot(state_path), max_age=args.max_age)
            print('snapshot fresh' if fresh else 'snapshot stale: older than %d s or dated in the future' % args.max_age)
        except StateError as exc:
            fresh = False
            print('snapshot unusable: %s' % exc)
        return 0 if fresh else REFUSED_EXIT
    if args.command == 'snapshot':
        record = snapshot(state_path, (lambda: (free_fn(), 'injected')) if free_fn is not measure_free_bytes else measure_with_source,
                          host_fn=host_fn)
        print(json.dumps(record, sort_keys=True))
        return REFUSED_EXIT if 'error' in record else 0
    class_floor = None
    if args.command == 'check' and args.workload_class:
        if args.weight != 'heavy' or args.job[:1] != ['--']:
            print('refused: invalid-request: --class is for --weight heavy and needs -- COMMAND after the options')
            return REFUSED_EXIT
        declared, error = resolve_workload(args.workload_class, None, None, None, argv=args.job[1:])
        if error:
            print('refused: ' + error)
            return REFUSED_EXIT
        floor = record_floor(declared)
        class_floor = floor if floor < HEAVY_FLOOR else None
    elif args.command == 'check' and args.job:
        print('refused: invalid-request: a command after the options needs --class')
        return REFUSED_EXIT
    result = evaluate(args.weight if args.command == 'check' else None, state_path, free_fn, class_floor=class_floor)
    if args.command == 'status':
        keys = ('tier', 'free_bytes', 'latch', 'timestamp')
        shown = dict({key: result[key] for key in keys}, **({} if result['tier'] else {'error': result['reason']}))
        try:
            workloads = declared_summary(_reservation_holders(state_path))
        except OSError:
            workloads = []
        if workloads:
            shown['workloads'] = workloads
        if host_fn is not None and result['tier']:
            shown['budget'] = status_budget(state_path, result, host_fn)   # shadow: not enforced
        print(json.dumps(shown, sort_keys=True))
        return 0 if result['tier'] else REFUSED_EXIT
    free = 'unknown' if result['free_bytes'] is None else '%.1f GiB' % (result['free_bytes'] / GIB)
    exact = 'unknown' if result['free_bytes'] is None else result['free_bytes']
    print('%s; tier=%s free=%s bytes=%s' % (result['reason'], result['tier'] or 'unknown', free, exact))
    return 0 if result['admit'] else REFUSED_EXIT


def run(argv=None, **options):
    """main() with every unexpected failure turned into a refusal; options inject state_path or free_fn."""
    try:
        return main(argv, **options)
    except Exception as exc:
        print('refused: internal error: %s' % exc)
        return REFUSED_EXIT


if __name__ == '__main__':
    raise SystemExit(run())
