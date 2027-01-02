#!/usr/bin/env python3
"""Read-only detector for Claude Code sessions whose permission mode dropped below their known-good mode (SPE-614).

  session-mode-drift.py scan   [--json] [--since ISO] [--active-hours H]   compare each live session's last mode with its known-good mode
  session-mode-drift.py record                                             raise known-good to the current mode where it is higher
  session-mode-drift.py ack SESSION_PREFIX                                 accept the current mode as known-good (a deliberate downgrade)

Why: on 2027-01-02 a host managed-settings file (permissionMode/defaultMode plan, permissions.disableBypassPermissionsMode disable)
was installed for about six seconds. Seven sessions that had been in bypassPermissions then sat in default mode, with Bash approval
prompts, until the owner switched them back by hand. Nothing noticed.

The only inputs are the session transcripts under ~/.claude/projects (the `permission-mode` records and the `permissionMode` field of
user records) and the presence of the host managed-settings file. Transcript text, tool output and settings VALUES other than the
three mode keys are never read or printed. Nothing is written except the known-good state file, and nothing is sent to a session:
recovery is an alert and a guided instruction, because the owner switches modes in the UI and managed policy wins over user and
project settings (managed > user > project), so no tool may override it.

Exit status of `scan`: 0 no drift, 1 drift or a managed policy that disables bypass mode, 2 usage or unreadable input."""
import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

# Low to high. A drop in rank against the known-good mode is drift; a rise is not.
RANK = {'plan': 0, 'default': 1, 'acceptEdits': 2, 'auto': 3, 'bypassPermissions': 4}
MANAGED_PATH = '/Library/Application Support/ClaudeCode/managed-settings.json'
HISTORY = 20  # modes looked at to infer a known-good mode the first time a session is seen


def projects_dir():
    return Path(os.environ.get('CLAUDE_PROJECTS_DIR') or Path.home() / '.claude' / 'projects')


def default_state():
    return Path(os.environ.get('SESSION_MODE_STATE') or Path.home() / '.claude' / 'fleet' / 'session-mode-known-good.json')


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
            mode = rec.get('permissionMode')
            if rec.get('type') not in ('permission-mode', 'user') or mode not in RANK:
                continue
            last_ts = rec.get('timestamp') or last_ts
            out.append((last_ts, mode))
    return out


def live_sessions(root, active_hours, now):
    cutoff = now - active_hours * 3600
    for f in sorted(Path(root).glob('*/*.jsonl')):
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
    raw = p.read_bytes()
    info = {'present': True, 'sha256': hashlib.sha256(raw).hexdigest()}
    try:
        doc = json.loads(raw)
    except ValueError:
        info['unparseable'] = True
        return info
    perms = doc.get('permissions') if isinstance(doc.get('permissions'), dict) else {}
    info['permissionMode'] = doc.get('permissionMode')
    info['defaultMode'] = perms.get('defaultMode')
    info['disableBypassPermissionsMode'] = perms.get('disableBypassPermissionsMode')
    return info


def load_state(path):
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.mode-known-good.')
    with os.fdopen(fd, 'w') as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def best_mode(modes):
    return max((m for _, m in modes[-HISTORY:]), key=RANK.__getitem__)


def evaluate(root, state, active_hours, now, since=None):
    rows = []
    for f in live_sessions(root, active_hours, now):
        modes = session_modes(f)
        if not modes:
            continue
        sid = f.stem
        current_ts, current = modes[-1]
        good = state.get(sid, {}).get('known_good') or best_mode(modes)
        drift = RANK[current] < RANK[good]
        changed_at = None
        if drift:
            for ts, mode in reversed(modes):
                if RANK[mode] >= RANK[good]:
                    break
                changed_at = ts
        rows.append({'session': sid, 'label': label(f), 'current': current, 'known_good': good, 'drift': drift,
                     'first_seen_low_at': changed_at, 'last_observed_at': current_ts})
    if since:
        rows = [r for r in rows if not r['drift'] or (r['first_seen_low_at'] or '') >= since]
    return rows


def guidance(row):
    return (f"{row['label']}: mode is {row['current']}, known-good {row['known_good']}. Owner: switch this session back with "
            f"Shift+Tab in its UI, or run `session-mode-drift.py ack {row['session'][:8]}` if the downgrade was intended. "
            'No keys are sent and no setting is changed by this tool.')


def cmd_scan(args):
    now = time.time()
    rows = evaluate(projects_dir(), load_state(args.state), args.active_hours, now, args.since)
    managed = managed_policy(args.managed_path)
    managed_blocks_bypass = managed.get('disableBypassPermissionsMode') == 'disable'
    drifted = [r for r in rows if r['drift']]
    if args.json:
        print(json.dumps({'sessions': rows, 'managed': managed, 'drift': len(drifted), 'managed_blocks_bypass': managed_blocks_bypass}, indent=1))
    else:
        print(f"sessions {len(rows)}  drifted {len(drifted)}  managed-settings {'PRESENT' if managed['present'] else 'absent'}")
        if managed['present']:
            print(f"  managed file sha256 {managed.get('sha256', '')[:16]}  permissionMode={managed.get('permissionMode')}  "
                  f"defaultMode={managed.get('defaultMode')}  disableBypass={managed.get('disableBypassPermissionsMode')}")
        for r in drifted:
            print('  DRIFT ' + guidance(r))
    return 1 if drifted or managed_blocks_bypass else 0


def cmd_record(args):
    state = load_state(args.state)
    rows = evaluate(projects_dir(), state, args.active_hours, time.time())
    for r in rows:
        if RANK[r['current']] >= RANK[r['known_good']]:
            state[r['session']] = {'known_good': r['current'], 'label': r['label']}
    save_state(args.state, state)
    print(f'recorded {len(rows)} sessions')
    return 0


def cmd_ack(args):
    rows = [r for r in evaluate(projects_dir(), load_state(args.state), args.active_hours, time.time())
            if r['session'].startswith(args.session)]
    if len(rows) != 1:
        print(f'ack needs exactly one session, matched {len(rows)}', file=sys.stderr)
        return 2
    state = load_state(args.state)
    state[rows[0]['session']] = {'known_good': rows[0]['current'], 'label': rows[0]['label']}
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
    s.add_argument('--since')
    s.set_defaults(fn=cmd_scan)
    sub.add_parser('record').set_defaults(fn=cmd_record)
    a = sub.add_parser('ack')
    a.add_argument('session')
    a.set_defaults(fn=cmd_ack)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == '__main__':
    sys.exit(main())
