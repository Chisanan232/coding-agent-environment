#!/usr/bin/env python3
"""Read-only detector for Claude Code sessions whose permission mode dropped below their known-good mode (SPE-614).

  session-mode-drift.py scan   [--json] [--active-hours H]   compare each live session's last mode with its known-good mode
  session-mode-drift.py record                               raise known-good to the current mode where it is higher
  session-mode-drift.py ack SESSION_PREFIX                   accept the current mode as known-good (a deliberate downgrade)

Why: on 2027-01-02 a host managed-settings file (permissionMode/defaultMode plan, permissions.disableBypassPermissionsMode disable)
was installed for about six seconds. Seven sessions that had been in bypassPermissions then sat in default mode, with Bash approval
prompts, until the owner switched them back by hand. Nothing noticed.

The only inputs are the session transcripts under ~/.claude/projects (the `permission-mode` records and the `permissionMode` field of
user records) and the host managed-settings file. Transcript text and tool output are never printed; of the managed file only its
sha256 and the three mode keys, each reduced to a known mode name, are printed. Nothing is written except the known-good state file, and
nothing is sent to a session: recovery is an alert and a guided instruction, because the owner switches modes in the UI and managed
policy wins over user and project settings (managed > user > project), so no tool may override it.

Known-good defaults to the highest mode anywhere in the session's transcript, so a long stay in a lower mode does not hide a drop.
`plan` is a deliberate read-only mode and is never reported as drift (a managed file that forces it is reported separately). Only the
managed file at the one host path is read, so `absent` is not proof that no other managed source (MDM, a drop-in directory) applies.

Exit status of `scan`: 0 no drift, 1 drift or a managed file that disables bypass mode, 2 unreadable or invalid input (missing
transcript directory, corrupt state or managed file)."""
import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

# Low to high. A drop in rank against the known-good mode is drift; a rise is not.
RANK = {'plan': 0, 'default': 1, 'acceptEdits': 2, 'auto': 3, 'bypassPermissions': 4}
ISO = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,6})?Z')
MANAGED_PATH = '/Library/Application Support/ClaudeCode/managed-settings.json'


class InputError(Exception):
    """Unreadable or invalid input; reported on stderr with exit status 2."""


def projects_dir():
    return Path(os.environ.get('CLAUDE_PROJECTS_DIR') or Path.home() / '.claude' / 'projects')


def default_state():
    return Path(os.environ.get('SESSION_MODE_STATE') or Path.home() / '.claude' / 'fleet' / 'session-mode-known-good.json')


def known_mode(value):
    return value if isinstance(value, str) and value in RANK else None


def stamp(value):
    """A transcript timestamp only if it has the UTC ISO shape, so no other transcript value can reach the output."""
    return value if isinstance(value, str) and ISO.fullmatch(value) else None


def session_modes(path):
    """Modes in file order as (timestamp or None, mode). Only the two mode-bearing record kinds are parsed."""
    out = []
    last_ts = None
    with open(path, errors='replace') as fh:
        for line in fh:
            if '"permissionMode"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get('type') not in ('permission-mode', 'user'):
                continue
            mode = known_mode(rec.get('permissionMode'))
            if mode is None:
                continue
            last_ts = stamp(rec.get('timestamp')) or last_ts
            out.append((last_ts, mode))
    return out


def live_sessions(root, active_hours, now):
    root = Path(root)
    if not root.is_dir():
        raise InputError(f'transcript directory not found: {root}')
    cutoff = now - active_hours * 3600
    for f in sorted(root.glob('*/*.jsonl')):
        try:
            if f.stat().st_mtime >= cutoff:
                yield f
        except OSError:
            continue


def label(path):
    return f'{path.parent.name[-30:]}/{path.stem[:8]}'


def managed_policy(path):
    """Presence, digest and the three mode-bearing keys of the host managed file; no other value is read out."""
    p = Path(path)
    if not p.is_file():
        return {'present': False}
    try:
        raw = p.read_bytes()
        doc = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise InputError(f'managed settings file unreadable: {type(exc).__name__}') from exc
    info = {'present': True, 'sha256': hashlib.sha256(raw).hexdigest()}
    if not isinstance(doc, dict):
        raise InputError('managed settings file is not a JSON object')
    perms = doc.get('permissions') if isinstance(doc.get('permissions'), dict) else {}
    info['permissionMode'] = known_mode(doc.get('permissionMode'))
    info['defaultMode'] = known_mode(perms.get('defaultMode'))
    info['disableBypassPermissionsMode'] = 'disable' if perms.get('disableBypassPermissionsMode') == 'disable' else None
    return info


def load_state(path):
    """Missing state is empty; corrupt state is an error, so a later `record` never overwrites it with an empty document."""
    try:
        text = Path(path).read_text()
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise InputError(f'state file unreadable: {type(exc).__name__}') from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise InputError(f'state file is corrupt; fix or remove {path}') from exc
    if not isinstance(data, dict) or not all(isinstance(v, dict) and known_mode(v.get('known_good')) for v in data.values()):
        raise InputError(f'state file has an invalid shape; fix or remove {path}')
    return data


def save_state(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.mode-known-good.')
    try:
        with os.fdopen(fd, 'w') as fh:
            json.dump(state, fh, indent=1, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def best_mode(modes):
    return max((m for _, m in modes), key=RANK.__getitem__)


def evaluate(root, state, active_hours, now):
    rows = []
    for f in live_sessions(root, active_hours, now):
        modes = session_modes(f)
        if not modes:
            continue
        sid = f.stem
        current_ts, current = modes[-1]
        entry = state.get(sid, {})
        seen = best_mode(modes)
        # A recorded mode never hides a higher one in the transcript; only an explicit `ack` lowers the bar.
        good = entry['known_good'] if entry.get('acked') else max(filter(None, (entry.get('known_good'), seen)), key=RANK.__getitem__)
        drift = current != 'plan' and RANK[current] < RANK[good]
        changed_at = None
        if drift:
            for ts, mode in reversed(modes):
                if RANK[mode] >= RANK[good]:
                    break
                changed_at = ts
        rows.append({'session': sid, 'label': label(f), 'current': current, 'known_good': good, 'drift': drift,
                     'first_seen_low_at': changed_at, 'last_observed_at': current_ts})
    return rows


def guidance(row):
    return (f"{row['label']}: mode is {row['current']}, known-good {row['known_good']}. Owner: switch this session back with "
            f"Shift+Tab in its UI, or run `session-mode-drift.py ack {row['session'][:8]}` if the downgrade was intended. "
            'No keys are sent and no setting is changed by this tool.')


def cmd_scan(args):
    rows = evaluate(projects_dir(), load_state(args.state), args.active_hours, time.time())
    managed = managed_policy(args.managed_path)
    managed_blocks_bypass = managed.get('disableBypassPermissionsMode') == 'disable'
    drifted = [r for r in rows if r['drift']]
    if args.json:
        print(json.dumps({'sessions': rows, 'managed': managed, 'drift': len(drifted), 'managed_blocks_bypass': managed_blocks_bypass}, indent=1))
    else:
        print(f"sessions {len(rows)}  drifted {len(drifted)}  managed-settings {'PRESENT' if managed['present'] else 'absent'}")
        if managed['present']:
            print(f"  managed file sha256 {managed['sha256'][:16]}  permissionMode={managed['permissionMode']}  "
                  f"defaultMode={managed['defaultMode']}  disableBypass={managed['disableBypassPermissionsMode']}")
        for r in drifted:
            print('  DRIFT ' + guidance(r))
    return 1 if drifted or managed_blocks_bypass else 0


def cmd_record(args):
    state = load_state(args.state)
    rows = evaluate(projects_dir(), state, args.active_hours, time.time())
    for r in rows:
        if RANK[r['current']] >= RANK[r['known_good']]:
            state[r['session']] = {'known_good': r['current'], 'label': r['label'], 'acked': False}
    save_state(args.state, state)
    print(f'recorded {len(rows)} sessions')
    return 0


def cmd_ack(args):
    if not args.session:
        raise InputError('ack needs a non-empty session prefix')
    rows = [r for r in evaluate(projects_dir(), load_state(args.state), args.active_hours, time.time())
            if r['session'].startswith(args.session)]
    if len(rows) != 1:
        raise InputError(f'ack needs exactly one live session, matched {len(rows)}')
    state = load_state(args.state)
    state[rows[0]['session']] = {'known_good': rows[0]['current'], 'label': rows[0]['label'], 'acked': True}
    save_state(args.state, state)
    print(f"acknowledged {rows[0]['label']} at {rows[0]['current']}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--state', default=str(default_state()))
    ap.add_argument('--managed-path', default=MANAGED_PATH)
    ap.add_argument('--active-hours', type=float, default=12)
    sub = ap.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('scan')
    s.add_argument('--json', action='store_true')
    s.set_defaults(fn=cmd_scan)
    sub.add_parser('record').set_defaults(fn=cmd_record)
    a = sub.add_parser('ack')
    a.add_argument('session')
    a.set_defaults(fn=cmd_ack)
    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except (InputError, OSError, UnicodeDecodeError) as exc:
        print(f'session-mode-drift: {exc if isinstance(exc, InputError) else type(exc).__name__}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
