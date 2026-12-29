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
import stat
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
DECISIONS_ENV = 'CAE_EXTERNAL_DECISIONS'   # test / diagnostic override of the decision log path
DECISIONS_PATH = os.path.expanduser('~/.cache/coding-agent-environment/external-route/decisions.jsonl')
DECISIONS_MAX_BYTES = 1024 * 1024          # past this size the log stops growing (the routing itself is never affected)
VOLUME_ABSENT = 'volume-absent: '      # reason prefix: the enrolled volume is missing or is a different volume (the job waits; it never rebuilds on the SSD)
# Never mirrored: private/protected targets, QA or AASM evidence, anything that names a secret store, the website, or app data.
DENY_RE = re.compile(r'(private-target|rc8-evidence|evidence|fornax-cloud-final|secret|credential|keychain|\.ssh|\.gnupg|\.env\b|website|/Library/)', re.I)
LAUNCHERS = {'env', 'time', 'command', 'nohup', 'rtk', 'exec'}
SHELLS = {'bash', 'sh', 'zsh'}
OWN_TARGET_RE = re.compile(r'(CARGO_TARGET_DIR|CARGO_BUILD_TARGET_DIR|CARGO_BUILD_BUILD_DIR|--target-dir|build\.target-dir|build-dir|build\.build-dir|CARGO_HOME)')
SCRIPT_MAX = 256 * 1024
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
            data = handle.read(SCRIPT_MAX + 1)
    except OSError:
        return None
    return None if len(data) > SCRIPT_MAX else data.decode('utf-8', 'replace')   # a script longer than the bound is never judged by its first part


CHDIR_FLAGS = ('--manifest-path', '-C')
# Built-in cargo subcommands (and `cargo-nextest`, the one external subcommand the owner's builds use). A name outside this set could be a
# project alias that expands to --target-dir, so it is not routed; cargo itself refuses an alias that shadows a built-in.
CARGO_SUBCOMMANDS = {'build', 'b', 'check', 'c', 'test', 't', 'clippy', 'doc', 'd', 'bench', 'run', 'r', 'nextest', 'fetch', 'metadata', 'tree', 'fmt'}
SEPARATORS = {'&&', ';', '||'}


def _project_dirs(words):
    """Project paths a cargo command points at through --manifest-path or -C (relative ones against the cwd), or None when one cannot be read."""
    found = []
    for i, word in enumerate(words):
        for flag in CHDIR_FLAGS:
            if word == flag:
                if i + 1 >= len(words):
                    return None
                found.append(words[i + 1])
            elif word.startswith(flag + '=') or (flag == '-C' and word.startswith('-C') and len(word) > 2):
                found.append(word.split('=', 1)[1] if '=' in word else word[2:])
    return [os.path.realpath(os.path.join(os.getcwd(), v)) for v in found]


def _cargo_words_ok(words):
    """(True, None) when ONE command's final words (quotes already removed) are a plain built-in cargo invocation whose target is the wrapper's."""
    if not words:
        return False, 'an empty command'
    if any(OWN_TARGET_RE.search(w) for w in words) or any(w == '--config' or w.startswith('--config=') for w in words):
        return False, 'the command sets its own Cargo target, build directory, home or config'
    if any(DENY_RE.search(w) for w in words):
        return False, 'a command word names a protected or private location'
    head = strip_launchers(words)
    if not head or os.path.basename(head[0]) != 'cargo':
        return False, 'the command is not a direct cargo invocation'
    rest = head[1:]
    if rest and rest[0].startswith('+'):
        rest = rest[1:]            # a rustup toolchain selector may precede the subcommand; no other option may
    if not rest or rest[0] not in CARGO_SUBCOMMANDS:
        return False, 'the cargo subcommand is not first, or not a known built-in (it could be an alias or an option that sets a target)'
    for word in words:
        if ASSIGN_RE.match(word) and re.match(r'(CARGO_|RUSTC|RUSTFLAGS|RUSTDOC|LD_|DYLD_)', word):
            return False, 'the command sets a cargo or compiler environment variable'
    dirs = _project_dirs(words)
    if dirs is None or any(DENY_RE.search(d) for d in dirs):
        return False, 'the command builds in a project directory that is unknown or protected'
    return True, None


LITERAL_WORD = re.compile(r'[A-Za-z0-9_@%+=:,./-]+')


def _script_segments(text):
    """(list of word lists, None) or (None, why): one segment per `&&`, `;`, `||` or newline, words read with the shell's own quote removal
    (shlex, comments handled here, not by shlex). Anything the shell would EXPAND or reinterpret before cargo sees it refuses: a backslash
    anywhere, `#` other than a whole-line comment, and every word that is not a plain literal (no `$`, backtick, `~`, braces, globs, `!`) after
    quote removal; plus any pipe, redirection, background job, subshell or unbalanced quote."""
    import shlex
    if '\\' in text:
        return None, 'the script contains a backslash'
    segments = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if '#' in line:
            return None, 'the script has a comment character inside a line'
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            lexer.commenters = ''
            tokens = list(lexer)
        except ValueError:
            return None, 'the script has a line this check cannot read'
        current = []
        for token in tokens:
            if token in SEPARATORS:
                segments.append(current)
                current = []
            elif re.fullmatch(r'[();<>|&]+', token):
                return None, 'the script uses a pipe, redirection, background job or subshell'
            elif not LITERAL_WORD.fullmatch(token):
                return None, 'the script has a word that the shell could expand or that is not a plain literal'
            else:
                current.append(token)
        segments.append(current)
    segments = [seg for seg in segments if seg]
    return (segments, None) if segments else (None, 'the script runs nothing')


def target_is_ours(command):
    """(True, None) when the wrapper's CARGO_TARGET_DIR will be the job's target: a direct built-in cargo command, or a shell script in which
    EVERY command (after the shell's own quote removal) is such a command. Else (False, why). Nothing is executed or followed."""
    command = list(command)
    argv = strip_launchers(command)
    if not argv:
        return False, 'empty command'
    if any(OWN_TARGET_RE.search(w) for w in command) or any(w == '--config' or w.startswith('--config=') for w in command) or any(DENY_RE.search(w) for w in command):
        return False, 'a command word sets its own Cargo target, build directory, home or config, or names a protected location'
    if os.path.basename(argv[0]) == 'cargo':
        return _cargo_words_ok(command)
    text = script_text(argv)
    if text is None:
        return False, 'not a direct cargo command or a readable shell script'
    if DENY_RE.search(text):
        return False, 'the script mentions a protected or private location'
    segments, why = _script_segments(text)
    if why:
        return False, why
    for words in segments:
        ok, why = _cargo_words_ok(words)
        if not ok:
            return False, 'in the script: ' + why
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
        return None, VOLUME_ABSENT + 'enrolled volume is not mounted or its UUID changed'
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
            str(max(1, -(-int(charge_bytes) // GIB))), '--owner-pid', str(owner_pid), '--proof-out', proof_path]
    code, doc = _call(hdd_route, argv, da)
    if code != 0 or doc.get('verdict') != 'ALLOW':
        _unlink(proof_path)
        return None, 'external reservation %s: %s' % (doc.get('verdict', 'REFUSE'), doc.get('reason', 'unknown'))
    _base = signature(target)
    return {'target': target, 'proof': proof_path, 'enrolment': enrolment_path, 'label': label, 'owner_pid': owner_pid,
            'mount': mount, 'uuid': enrol['uuid'], 'da': da, 'original': os.path.realpath(original_target), 'class': workload_class,
            'residual_bytes': OFFERED_RESIDUAL_GIB[workload_class] * GIB, 'baseline': _base[0], 'baseline_complete': _base[1],
            'internal_bytes': internal_charge(workload_class, charge_bytes, da)}, None


def internal_charge(workload_class, declared_bytes, da):
    """Internal-disk charge for a routed job: the class residual, plus any part of an explicit estimate ABOVE the class default. Only the class-default
    share of the estimate is treated as target output that moves to the volume; an explicit larger estimate is never silently reduced (the extra
    stays charged to the internal disk, which is the conservative reading of it)."""
    default = int(da.WORKLOAD_CLASSES[workload_class]['disk_gib']) * GIB
    # Legacy admission never charges below the class default (heavy-run raises a smaller estimate to it; a direct declaration below it is refused), so a
    # smaller estimate counts as the default here: the charge is never lower than legacy would have made it for the part that stays on the SSD.
    return OFFERED_RESIDUAL_GIB[workload_class] * GIB + max(0, int(declared_bytes) - default)


def volume_present(plan_, da):
    current = da.external_uuid_of(plan_['mount'])
    return current is not None and current.lower() == plan_['uuid'].lower()


REASON_CODES = (   # (pattern, stable code): a record never carries the free-text reason, which can embed caller or enrolment strings
    (r'^pending-timeout', 'pending-timeout'), (r'^volume-absent', 'volume-absent'), (r'^disabled for this invocation', 'disabled'),
    (r'^external routing is M3', 'not-m3'), (r'^class .* is not offered', 'class-not-offered'), (r'^no resolvable Cargo target', 'no-target'),
    (r'^target or working directory is protected', 'protected-target'), (r'^no usable enrolment', 'enrolment-unusable'),
    (r'^enrolment is disabled', 'enrolment-disabled'), (r'^enrolment is incomplete', 'enrolment-incomplete'),
    (r'^the target is already on the external volume', 'target-on-volume'), (r'^cannot prepare the external target', 'cannot-prepare-target'),
    (r'^the external target resolved outside', 'target-outside-root'), (r'^external reservation', 'reservation-refused'),
    (r'^(an empty|empty command|the command|a command word|the script|in the script|not a direct|the cargo subcommand)', 'ineligible-command'))


def reason_code(why):
    for pattern, code in REASON_CODES:
        if re.match(pattern, str(why)):
            return code
    return 'other'


def opaque_id(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:16]


def _append(env, row):
    """Best effort and bounded: O_APPEND, mode 0600, O_NOFOLLOW, a non-blocking exclusive flock around the size check and the write, and the
    SERIALISED line plus the current length must stay within DECISIONS_MAX_BYTES. The opened descriptor must be a regular file owned by this user
    with no group or other permission bits (an existing file is never trusted just because open succeeded); otherwise the record is skipped. Contention, a full log, or any error skips the record; it never
    waits and never changes a build."""
    try:
        import fcntl
        env = os.environ if env is None else env
        path = env.get(DECISIONS_ENV) or os.environ.get(DECISIONS_ENV) or DECISIONS_PATH   # the process override also applies to a caller-built env dict (test isolation)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            meta = os.fstat(fd)
            if not (stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid() and meta.st_mode & 0o077 == 0):
                return   # an existing file that is not a regular, user-owned, owner-only file: skip observability; never repair it, never block the job
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            row['ts'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            line = (json.dumps(row, sort_keys=True) + '\n').encode()
            if os.fstat(fd).st_size + len(line) > DECISIONS_MAX_BYTES:
                return
            os.write(fd, line)
        finally:
            os.close(fd)   # closing releases the lock
    except Exception:  # noqa: BLE001 - observability only (includes a busy lock)
        pass


def record_decision(label, workload_class, routed, why, original_target, env=None):
    """Append one line saying whether this job was ROUTED (the route choice, not what the build wrote) and, if not, a stable reason CODE. The label
    and the original target appear only as opaque 16-hex ids; no command, argv, environment, path or free-text reason is stored."""
    _append(env, {'kind': 'route', 'label_id': opaque_id(label), 'class': workload_class if workload_class in OFFERED_RESIDUAL_GIB else 'other',
                  'routed': bool(routed), 'reason_code': None if routed else reason_code(why),
                  'target_id': opaque_id(original_target) if original_target else None})


def record_output(plan_, observation_, env=None):
    """Append what was OBSERVED in the mirrored target after the job (changed | unknown | none), separately from the route choice."""
    _append(env, {'kind': 'output', 'label_id': opaque_id(plan_.get('label')), 'class': plan_.get('class') if plan_.get('class') in OFFERED_RESIDUAL_GIB else 'other',
                  'observation': observation_ if observation_ in ('changed', 'unknown', 'none') else 'unknown'})


def begin(command, workload_class, enrolment_path, original_target, label, owner_pid, charge_bytes, da, env=None, host=None, hdd_route=None,
          wait_s=3600, poll_s=15, notify=None, sleep=time.sleep, clock=time.monotonic):
    """(plan, None) | (None, why) | (None, 'pending-timeout: ...'). Like plan(), except that an eligible job on an enrolled host whose volume is
    absent or is a different volume WAITS (bounded by wait_s, polling poll_s) instead of falling back: nothing is reserved while it waits, and a timeout
    returns pending-timeout so the caller reports that the command was NOT started. Every other refusal returns at once (legacy path)."""
    notify = notify or (lambda m: print('heavy-run: ' + m, file=sys.stderr))
    deadline, last = clock() + wait_s, None
    while True:
        p, why = plan(command, workload_class, enrolment_path, original_target, label, owner_pid, charge_bytes, da, env=env, host=host, hdd_route=hdd_route)
        if p is not None or not str(why).startswith(VOLUME_ABSENT):
            record_decision(label, workload_class, p is not None, why, original_target, env)
            return p, why
        if clock() >= deadline:
            record_decision(label, workload_class, False, 'pending-timeout: ' + why, original_target, env)
            return None, 'pending-timeout: ' + why
        if last is None or clock() - last >= 300:
            notify('PENDING: %s; waiting for the enrolled volume (at most %d s), not rebuilding on the internal disk.' % (why[len(VOLUME_ABSENT):], wait_s))
            last = clock()
        sleep(poll_s)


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
    except SystemExit as exc:
        if getattr(exc, 'cae_termination', False):
            raise   # the wrapper's SIGTERM/SIGHUP handler raised this: the stop request passes through the writer call untouched
        return 2, {'verdict': 'REFUSE', 'reason': 'writer-error'}   # a writer that exits on its own is a failed writer, not a stop
    except (ValueError, OSError):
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


def descendants(root_pid, ps=None, min_depth=1):
    """pids below root_pid from one `ps -A -o pid=,ppid=` read (no command lines) that are at least min_depth levels down (1 = children)."""
    out = ps() if ps else subprocess.run(['/bin/ps', '-A', '-o', 'pid=,ppid='], capture_output=True, text=True, timeout=10).stdout
    kids = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            kids.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, todo = [], [(root_pid, 0)]
    while todo:
        node, depth = todo.pop()
        for child in kids.get(node, []):
            if all(child != f for f, _ in found):
                found.append((child, depth + 1))
                todo.append((child, depth + 1))
    return [pid for pid, depth in found if depth >= min_depth]


class MountWatch:
    """While a job builds on the external volume: when the volume's UUID is no longer the enrolled one, SIGSTOP this job's own descendant
    processes (never another session's), and SIGCONT them once the same volume is back. Everything is logged to stderr. The watch only
    pauses and resumes work heavy-run itself started; it never kills, cleans or touches the volume. It acts only once the job has started
    (`armed()`), and only on processes two or more levels below heavy-run: the admission runner and its helpers are children of heavy-run and
    are never signalled, so a stopped process can never hold the admission lock or the queue."""

    def __init__(self, mount, uuid, root_pid, da, interval=5.0, kill=os.kill, ps=None, log=None, armed=None):
        self.mount, self.uuid, self.root, self.da = mount, uuid, root_pid, da
        self.armed = armed or (lambda: True)
        self.interval, self.kill, self.ps = interval, kill, ps
        self.log = log or (lambda m: print('heavy-run: ' + m, file=sys.stderr))
        self.stopped, self.paused, self._halt, self._thread = [], False, threading.Event(), None
        self._lock = threading.RLock()
        self.events = []

    def present(self):
        current = self.da.external_uuid_of(self.mount)
        return current is not None and current.lower() == self.uuid.lower()

    def step(self):
        with self._lock:
            self._step()

    def _step(self):
        here = self.present()
        if not here and not self.paused:
            if not self.armed():
                return          # no job has started yet: nothing of ours to pause (the volume check is repeated)
            self.stopped = []
            for pid in descendants(self.root, self.ps, min_depth=2):
                try:
                    self.kill(pid, signal.SIGSTOP)
                    self.stopped.append(pid)
                except OSError:
                    continue
            self.paused = True
            self.events.append('paused')
            self.log('external volume %s is not present: paused %d build process(es); they resume when the same volume returns.' % (self.mount, len(self.stopped)))
        elif not here and self.paused:
            for pid in descendants(self.root, self.ps, min_depth=2):   # a process started or re-parented under the job after the pause is stopped too
                if pid not in self.stopped:
                    try:
                        self.kill(pid, signal.SIGSTOP)
                        self.stopped.append(pid)
                    except OSError:
                        continue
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
        """Stops the watch and continues anything it paused. A SIGKILL of heavy-run itself cannot run this: the stopped build processes then stay
        stopped until someone continues them (documented residual; the reservation is reaped separately)."""
        self._halt.set()
        if self._thread:
            self._thread.join(self.interval + 5)
        with self._lock:
            if self.paused:   # never leave processes of a finished heavy-run stopped
                for pid in self.stopped:
                    try:
                        self.kill(pid, signal.SIGCONT)
                    except OSError:
                        pass
                self.paused = False


_SKIP_NAMES = {'.cargo-lock', '.cargo-build-lock', '.cargo-artifact-lock'}   # Cargo's own lock files: opening one is not output
_SIG_MAX = 512


def signature(target):
    """(entries, complete): a cheap, bounded fingerprint of a Cargo target directory. Entries map the names (files: with mtime; directories: name only)
    of the target's entries, and the name and mtime of each entry below a profile directory; it never descends into deps/, .fingerprint/ or incremental/
    (thousands of files), yet a build that writes there moves that directory's mtime. `complete` is False when enumeration stopped at the bound or any
    read failed, so an unreadable or truncated sample is never compared as if it were whole. Only a target that is absent when first opened is a complete, empty sample; a child or stat that disappears or fails during the walk makes the sample incomplete."""
    sig = {}
    try:
        top = os.scandir(target)
    except FileNotFoundError:
        return {}, True                                   # the ONLY complete-empty case: the target is absent when it is first opened
    except OSError:
        return sig, False
    try:
        with top:
            for e1 in top:
                if len(sig) >= _SIG_MAX:
                    return sig, False                     # stop enumerating at the bound
                if e1.name in _SKIP_NAMES:
                    continue
                is_dir = e1.is_dir(follow_symlinks=False)
                sig[e1.name] = 0 if is_dir else e1.stat(follow_symlinks=False).st_mtime_ns   # a profile directory's own mtime moves when a lock file appears
                if is_dir:
                    with os.scandir(e1.path) as sub:
                        for e2 in sub:
                            if len(sig) >= _SIG_MAX:
                                return sig, False
                            if e2.name not in _SKIP_NAMES:
                                sig[e1.name + '/' + e2.name] = e2.stat(follow_symlinks=False).st_mtime_ns
    except OSError:                                        # includes a child or a stat that disappeared during the walk: the sample is incomplete
        return sig, False
    return sig, True


def observation(p):
    """What the target shows now compared with the sample taken when the job was planned: 'changed' (an entry that is new or differs from that
    sample), 'none' (a complete sample that is empty) or 'unknown' (anything else: nothing changed, only removals, or an unreadable or truncated
    sample on either side). Only 'changed' is positive evidence, and it means the mirrored target changed between planning and the end of the job:
    it can include the queue wait and a concurrent build into the same mirror, so it does NOT prove this job wrote it. Content that was already there
    is never attributed to the job."""
    now, now_ok = signature(p['target'])
    if now_ok and not now:
        return 'none'
    before, before_ok = p.get('baseline'), p.get('baseline_complete', False)
    if not now_ok or before is None or not before_ok:
        return 'unknown'
    return 'changed' if any(k not in before or before[k] != v for k, v in now.items()) else 'unknown'


def honoured(p):
    """True only when the mirrored target shows a new or changed entry since planning (see observation(); not proof of attribution)."""
    return observation(p) == 'changed'
