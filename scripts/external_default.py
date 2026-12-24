#!/usr/bin/env python3
"""Default external Cargo-target routing for heavy-run (SPE-217). Imported by scripts/heavy-run; no CLI, no grant authority.

For a normal eligible build invocation this module decides, without any caller-supplied flag, whether the job's Cargo target is mirrored onto
the enrolled external volume, performs the reservation through the supported writer (hdd_route.py) and returns the plan heavy-run applies
(the job's CARGO_TARGET_DIR, the proof and enrolment for the unchanged declare-time verification in disk-admission.py, and the internal
class residual). Every failure returns (None, reason) and leaves nothing reserved: the caller then runs the legacy path, in which the
internal disk is charged the full class estimate. The internal gate (floor, lane caps, CPU, memory) is never bypassed or relaxed by this module.

Eligibility is conservative: only a rebuildable Cargo build whose target the wrapper controls. Anything that could hold secrets, QA
evidence, protected or private targets, or a command that sets its own target, stays on the internal disk.
"""
import hashlib
import io
import json
import os
import platform
import re
import signal
import subprocess
import sys
import threading
import time

GIB = 2**30
ENROLMENT_PATH = os.path.expanduser('~/.config/coding-agent-environment/local/external-enrolment.json')
OFF_ENV = 'CAE_EXTERNAL_TARGET'           # "off" disables the default routing for one invocation (the supported per-run rollback)
ENROLMENT_ENV = 'CAE_EXTERNAL_ENROLMENT'  # test / diagnostic override of the enrolment path
OFFERED_RESIDUAL_GIB = {'build-crate': 2, 'build-workspace': 6}   # must equal EXTERNAL_RESIDUAL_GIB in disk-admission.py (a test pins it)
BUILD_SUBDIR = 'ncc-build-outputs'
# Never mirrored: private/protected targets, QA or AASM evidence, anything that names a secret store, the website, or app data.
DENY_RE = re.compile(r'(private-target|rc8-evidence|evidence|fornax-cloud-final|secret|credential|keychain|\.ssh|\.gnupg|\.env\b|website|/Library/)', re.I)
LAUNCHERS = {'env', 'time', 'command', 'nohup', 'rtk', 'exec'}
SHELLS = {'bash', 'sh', 'zsh'}
OWN_TARGET_RE = re.compile(r'(CARGO_TARGET_DIR|CARGO_BUILD_TARGET_DIR|--target-dir|build\.target-dir|CARGO_HOME\s*=)')
ASSIGN_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*=')


def strip_launchers(argv):
    """argv without leading bare launchers (env/time/command/nohup/rtk/exec) and VAR=value words."""
    i = 0
    while i < len(argv) and (os.path.basename(argv[i]) in LAUNCHERS or ASSIGN_RE.match(argv[i])):
        i += 1
    return argv[i:]


def script_text(argv):
    """Top-level text of `sh|bash|zsh -c TEXT` or `sh|bash|zsh FILE`, else None (a nested script is not followed)."""
    if len(argv) < 2 or os.path.basename(argv[0]) not in SHELLS:
        return None
    if argv[1] == '-c':
        return argv[2] if len(argv) > 2 else None
    if argv[1].startswith('-'):
        return None
    try:
        with open(argv[1], 'rb') as handle:
            return handle.read(256 * 1024).decode('utf-8', 'replace')
    except OSError:
        return None


def target_is_ours(command):
    """(True, None) when the wrapper's CARGO_TARGET_DIR will be the job's target: a direct cargo command or a shell script whose own text
    never sets a target. Else (False, why)."""
    argv = strip_launchers(list(command))
    if not argv:
        return False, 'empty command'
    if any(a == '--target-dir' or a.startswith('--target-dir=') for a in command):
        return False, 'the command names its own --target-dir'
    if os.path.basename(argv[0]) == 'cargo':
        return True, None
    text = script_text(argv)
    if text is None:
        return False, 'not a direct cargo command or a readable shell script'
    if OWN_TARGET_RE.search(text):
        return False, 'the script sets its own Cargo target or home'
    return True, None


def external_target_for(original, build_root):
    """Mirror path for one original target. The hash keeps two different originals apart; the same original always maps to the same
    directory, so a warm incremental cache is reused across jobs exactly as the internal one was."""
    original = os.path.realpath(original)
    digest = hashlib.sha256(original.encode('utf-8')).hexdigest()[:16]
    name = re.sub(r'[^A-Za-z0-9._-]', '_', os.path.basename(os.path.dirname(original)) or 'root')[:40] or 'root'
    return os.path.join(build_root, 'targets', '%s-%s' % (name, digest), 'target')


def load_enrolment(path, reader):
    """(enrolment dict, None) or (None, why). `reader` is disk-admission.read_small_json_file."""
    doc, why = reader(path)
    if why:
        return None, 'no usable enrolment (%s)' % why
    if doc.get('enabled', True) is not True:
        return None, 'enrolment is disabled'
    mount, resdir, uuid = doc.get('mount'), doc.get('reservations'), doc.get('uuid')
    if not all(isinstance(v, str) and v for v in (mount, resdir, uuid)) or not os.path.isabs(mount) or not os.path.isabs(resdir):
        return None, 'enrolment is incomplete'
    return doc, None


def plan(command, workload_class, enrolment_path, original_target, label, owner_pid, charge_bytes, da, env=None, host=None, hdd_route=None):
    """(plan dict, None) or (None, reason). On success a reservation EXISTS and the caller must release it with release_plan().
    `da` is the loaded disk-admission module (live volume reads and the proof format), `hdd_route` the supported writer module."""
    env = os.environ if env is None else env
    host = host or (sys.platform, platform.machine())
    if str(env.get(OFF_ENV, '')).lower() in ('off', '0', 'false', 'no'):
        return None, 'disabled for this invocation (%s=off)' % OFF_ENV
    if host != ('darwin', 'arm64'):
        return None, 'external routing is M3 (darwin arm64) only'
    if workload_class not in OFFERED_RESIDUAL_GIB:
        return None, 'class %s is not offered' % workload_class
    if not original_target or not os.path.isabs(original_target):
        return None, 'no resolvable Cargo target'
    if DENY_RE.search(os.path.realpath(original_target)) or DENY_RE.search(os.getcwd()):
        return None, 'target or working directory is protected or may hold private data'
    ok, why = target_is_ours(command)
    if not ok:
        return None, why
    enrol, why = load_enrolment(enrolment_path, da.read_small_json_file)
    if why:
        return None, why
    mount = os.path.realpath(enrol['mount'])
    current = da.external_uuid_of(mount)
    if current is None or current.lower() != enrol['uuid'].lower():
        return None, 'enrolled volume is not mounted or its UUID changed'
    if os.path.realpath(original_target).startswith(mount.rstrip('/') + '/'):
        return None, 'the target is already on the external volume'
    build_root = os.path.join(mount, BUILD_SUBDIR)
    target = external_target_for(original_target, build_root)
    try:
        os.makedirs(target, exist_ok=True)
        target = os.path.realpath(target)
        proof_path = _proof_path()
    except OSError as exc:
        return None, 'cannot prepare the external target (%s)' % exc.__class__.__name__
    if not target.startswith(os.path.realpath(build_root).rstrip('/') + '/'):
        return None, 'the external target resolved outside the build root'
    _call(hdd_route, ['reap', '--enrolment', enrolment_path], da)   # drops only reservations whose owning pid is gone, so a crashed job never holds the cap
    argv = ['reserve', '--enrolment', enrolment_path, '--label', label, '--target', target, '--gib',
            '%g' % max(1.0, charge_bytes / GIB), '--owner-pid', str(owner_pid), '--proof-out', proof_path]
    code, doc = _call(hdd_route, argv, da)
    if code != 0 or doc.get('verdict') != 'ALLOW':
        _unlink(proof_path)
        return None, 'external reservation %s: %s' % (doc.get('verdict', 'REFUSE'), doc.get('reason', 'unknown'))
    return {'target': target, 'proof': proof_path, 'enrolment': enrolment_path, 'label': label, 'owner_pid': owner_pid,
            'mount': mount, 'uuid': enrol['uuid'], 'da': da, 'original': os.path.realpath(original_target), 'class': workload_class,
            'residual_bytes': OFFERED_RESIDUAL_GIB[workload_class] * GIB}, None


def _proof_path():
    import tempfile
    return os.path.join(tempfile.mkdtemp(prefix='ext-proof-'), 'proof.json')


def _unlink(path):
    try:
        os.unlink(path)
        os.rmdir(os.path.dirname(path))
    except OSError:
        pass


def _call(hdd_route, argv, da=None):
    buffer = io.StringIO()
    try:
        code = hdd_route.main(argv, da=da, out=buffer)
        doc = json.loads(buffer.getvalue().strip().splitlines()[-1]) if buffer.getvalue().strip() else {}
    except (ValueError, OSError, SystemExit):
        return 2, {'verdict': 'REFUSE', 'reason': 'writer-error'}
    return code, doc if isinstance(doc, dict) else {}


def refresh_plan(p, hdd_route):
    """Re-issue the proof (new timestamp) for the plan's own reservation, so a re-queue after a long wait still verifies. True on success."""
    _unlink(p['proof'])
    path = _proof_path()
    code, doc = _call(hdd_route, ['refresh', '--enrolment', p['enrolment'], '--label', p['label'], '--target', p['target'],
                                  '--owner-pid', str(p['owner_pid']), '--proof-out', path], p.get('da'))
    if code != 0:
        _unlink(path)
        return False
    p['proof'] = path
    return True


def release_plan(p, hdd_route):
    """Release the plan's reservation (owner-bound, under the writer's lock) and remove its proof. Never raises."""
    try:
        _call(hdd_route, ['release', '--enrolment', p['enrolment'], '--label', p['label'], '--owner-pid', str(p['owner_pid'])], p.get('da'))
    finally:
        _unlink(p.get('proof', ''))


def descendants(root_pid, ps=None):
    """pids below root_pid from one `ps -A -o pid=,ppid=` read (no command lines)."""
    out = ps() if ps else subprocess.run(['/bin/ps', '-A', '-o', 'pid=,ppid='], capture_output=True, text=True, timeout=10).stdout
    kids = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            kids.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, todo = [], [root_pid]
    while todo:
        for child in kids.get(todo.pop(), []):
            if child not in found:
                found.append(child)
                todo.append(child)
    return found


class MountWatch:
    """While a job builds on the external volume: when the volume's UUID is no longer the enrolled one, SIGSTOP this job's own descendant
    processes (never another session's), and SIGCONT them once the same volume is back. Everything is logged to stderr. The watch only
    pauses and resumes work heavy-run itself started; it never kills, cleans or touches the volume."""

    def __init__(self, mount, uuid, root_pid, da, interval=5.0, kill=os.kill, ps=None, log=None):
        self.mount, self.uuid, self.root, self.da = mount, uuid, root_pid, da
        self.interval, self.kill, self.ps = interval, kill, ps
        self.log = log or (lambda m: print('heavy-run: ' + m, file=sys.stderr))
        self.stopped, self.paused, self._halt, self._thread = [], False, threading.Event(), None
        self.events = []

    def present(self):
        current = self.da.external_uuid_of(self.mount)
        return current is not None and current.lower() == self.uuid.lower()

    def step(self):
        here = self.present()
        if not here and not self.paused:
            self.stopped = []
            for pid in descendants(self.root, self.ps):
                try:
                    self.kill(pid, signal.SIGSTOP)
                    self.stopped.append(pid)
                except OSError:
                    continue
            self.paused = True
            self.events.append('paused')
            self.log('external volume %s is not present: paused %d build process(es); they resume when the same volume returns.' % (self.mount, len(self.stopped)))
        elif here and self.paused:
            for pid in self.stopped:
                try:
                    self.kill(pid, signal.SIGCONT)
                except OSError:
                    continue
            self.paused = False
            self.events.append('resumed')
            self.log('external volume %s is back: resumed %d build process(es).' % (self.mount, len(self.stopped)))
            self.stopped = []

    def _run(self):
        while not self._halt.is_set():
            try:
                self.step()
            except Exception as exc:  # noqa: BLE001 - a watch error must never take the job down
                self.log('mount watch error (%s)' % exc.__class__.__name__)
            self._halt.wait(self.interval)

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._halt.set()
        if self._thread:
            self._thread.join(self.interval + 5)
        if self.paused:   # never leave processes of a finished heavy-run stopped
            for pid in self.stopped:
                try:
                    self.kill(pid, signal.SIGCONT)
                except OSError:
                    pass
            self.paused = False


def honoured(p):
    """True when the build wrote into the planned external target (a Cargo build leaves at least one entry there)."""
    try:
        return bool(os.listdir(p['target']))
    except OSError:
        return False
