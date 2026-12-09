#!/usr/bin/env python3
"""One-shot, founder-authorized (HORO-2679, 2026-12-08) reclaim of ~/.cargo/shared-target/debug/incremental.
Runs as the allowlisted `maintenance` class of scripts/disk-admission.py (SPE-217): it is granted only while no other job can use
the target. Runs inside a queue entry that holds cargo-target:<shared-target> exclusively, so no queued build can use the target meanwhile.
Refuses on any doubt; never touches anything outside the one exact path."""
import json, os, pwd, shutil, subprocess, sys, time
HOME = pwd.getpwuid(os.getuid()).pw_dir   # the account database, not $HOME: the same home the scheduler's allowlist key uses
TARGET = os.path.join(HOME, '.cargo/shared-target')
PATH = os.path.join(TARGET, 'debug/incremental')
OUT = os.path.join(HOME, '.cache/coding-agent-environment/reclaim/evidence-%s.json' % time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()))
rec = {'path': PATH, 'started': time.strftime('%FT%TZ', time.gmtime())}

def finish(code, why):
    rec.update(result=why, finished=time.strftime('%FT%TZ', time.gmtime()))
    os.makedirs(os.path.dirname(OUT), mode=0o700, exist_ok=True)
    json.dump(rec, open(OUT, 'w'), indent=1)
    print(json.dumps(rec)); sys.exit(code)

def free_kb():
    return int(subprocess.run(['/bin/df', '-k', '/System/Volumes/Data'], capture_output=True, text=True).stdout.split('\n')[1].split()[3])

if os.path.islink(PATH) or os.path.realpath(PATH) != PATH or not os.path.isdir(PATH):
    finish(2, 'REFUSED: path is not the exact real directory')
# open handles: any process holding a file under the target (bounded)
try:
    done = subprocess.run(['/usr/sbin/lsof', '-nP', '-Fn'], capture_output=True, text=True, timeout=240)
    holders = sorted({l[1:] for l in done.stdout.splitlines() if l.startswith('n') and l[1:].startswith(TARGET + '/')})
except Exception as exc:
    finish(3, 'REFUSED: handle check failed: %s' % type(exc).__name__)
if holders:
    rec['open_paths_sample'] = holders[:5]
    finish(4, 'REFUSED: %d open path(s) under the target' % len(holders))
rec['free_before_kb'] = free_kb()
du = subprocess.run(['/usr/bin/du', '-sk', PATH], capture_output=True, text=True, timeout=600)
rec['du_before_kb'] = int(du.stdout.split()[0])
shutil.rmtree(PATH)
os.makedirs(PATH)   # cargo recreates it anyway; keeps the directory present for tools that expect it
time.sleep(5)
rec['free_after_kb'] = free_kb()
rec['reclaimed_kb_by_df'] = rec['free_after_kb'] - rec['free_before_kb']
finish(0, 'DONE')
