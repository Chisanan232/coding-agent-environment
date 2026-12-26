#!/usr/bin/env python3
"""heavy-run against the REAL disk-admission.py (SPE-550, CE02-T04 and CE02-T05).

test-heavy-run.py drives heavy-run through a fake runner. These tests run the shipped wrapper as a subprocess against a copy of the shipped
runner whose only two changes are the state directory (CAE_TEST_STATE, so the host's admission state is never touched) and a fixed 400 GiB of
free space (so the result does not depend on this disk), plus the memory-gate precondition stubbed to admit (it reads host load, which would make
the queued test depend on how busy this machine is, and it writes shared memory-gate state; its own tests live elsewhere). HOME and the wrapper
registry directory point into the temp dir so nothing is written under the real home (reads of the real account home, such as cargo config, remain). Not covered here: the
exclusion-key conflict itself (the lane is held back for lack of a host sample), the memory gate, and external routing. The copy is made from the working tree each time, so a change to the runner's
arguments, exit codes or queue fields reaches these tests.
"""
import contextlib
import glob
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GIB = 2 ** 30
STATE_ANCHOR = "def default_state_path():\n    return account_home() / STATE_RELATIVE\n"
MAIN_ANCHOR = "if __name__ == '__main__':\n    raise SystemExit(run())"
MEMORY_ANCHOR = "def _memory_precondition():\n"


def _t(stamp):
    return datetime.strptime(stamp, '%Y-%m-%dT%H:%M:%SZ')


class RealAdmission(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.scripts, self.state, self.work = root / 'scripts', root / 'state', root / 'work'
        for path in (self.scripts, self.state, self.work):
            path.mkdir()
        for source in (ROOT / 'scripts').iterdir():
            if source.name not in ('heavy-run', 'disk-admission.py'):
                (self.scripts / source.name).symlink_to(source)
        shutil.copy2(ROOT / 'scripts/heavy-run', self.scripts / 'heavy-run')   # a copy, so the wrapper finds the patched runner next to it
        text = (ROOT / 'scripts/disk-admission.py').read_text()
        self.assertIn(STATE_ANCHOR, text, 'the runner no longer has the expected default_state_path shape; update this harness')
        self.assertTrue(text.rstrip().endswith(MAIN_ANCHOR), 'the runner no longer ends with the expected entry point; update this harness')
        self.assertIn(MEMORY_ANCHOR, text, 'the runner no longer has the expected _memory_precondition shape; update this harness')
        text = text.replace(MEMORY_ANCHOR, MEMORY_ANCHOR + "    return True, 'stubbed by tests/test-heavy-run-real-admission.py'\n")
        text = text.replace(STATE_ANCHOR, "def default_state_path():\n    return Path(os.environ['CAE_TEST_STATE']) / 'state.json'\n")
        text = text.rstrip()[:-len(MAIN_ANCHOR)] + "if __name__ == '__main__':\n    raise SystemExit(run(free_fn=lambda: 400 * GIB))\n"
        (self.scripts / 'disk-admission.py').write_text(text)
        (root / 'home').mkdir()
        (root / 'tmp').mkdir()
        self.env = dict(os.environ, CAE_TEST_STATE=str(self.state), CAE_EXTERNAL_ENROLMENT=str(root / 'no-enrolment'), HOME=str(root / 'home'),
                        ADMISSION_WRAPPERS_DIR=str(root / 'wrappers'), TMPDIR=str(root / 'tmp'),
                        PYTHONDONTWRITEBYTECODE='1')
        self.env.pop('CAE_ADMISSION_HOLDER', None)

    def heavy_run(self, label, job, *extra, **popen):
        argv = [sys.executable, str(self.scripts / 'heavy-run'), '--label', label, '--class', 'build-crate', '--bytes', str(10 * GIB), *extra,
                '--', sys.executable, '-c', job]
        proc = subprocess.Popen(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True, **popen)
        self.addCleanup(self._kill_group, proc)
        return proc

    @staticmethod
    def _kill_group(proc):
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=30)

    def entries(self):
        out = subprocess.run([sys.executable, str(self.scripts / 'disk-admission.py'), 'queue', 'status', '--json'], env=self.env,
                             capture_output=True, text=True, check=True).stdout
        return json.loads(out)['entries']

    def reservations(self):
        return [json.loads(Path(path).read_text()) for path in sorted(glob.glob(str(self.state / 'reservations/*.json')))]


class DirectStart(RealAdmission):
    def test_a_free_lane_runs_the_job_under_one_reservation_and_keeps_its_exit_code(self):
        job = ("import glob, json, os, sys\n"
               "seen = [json.load(open(p)) for p in glob.glob(%r)]\n"
               "open(%r, 'w').write(json.dumps({'pid': os.getpid(), 'reservations': [[r['pid'], r['label']] for r in seen]}))\n"
               "sys.exit(3)\n") % (str(self.state / 'reservations/*.json'), str(self.work / 'seen.json'))
        proc = self.heavy_run('real-direct', job, '--no-cargo-target', '--max-wait-s', '60')
        _, err = proc.communicate(timeout=120)
        self.assertEqual(proc.returncode, 3, err)
        seen = json.loads((self.work / 'seen.json').read_text())
        self.assertEqual(seen['reservations'], [[seen['pid'], 'real-direct']])
        self.assertEqual(self.reservations(), [])
        self.assertNotIn('queueing', err, 'a free lane must start the job directly')
        self.assertNotIn('unavailable', err.lower())
        self.assertNotIn('WARNING', err)


class QueuedStart(RealAdmission):
    def test_a_job_behind_a_running_one_waits_then_runs_once_and_its_entry_is_released(self):
        target = self.work / 'target'
        target.mkdir()
        occupant = self.heavy_run('real-occupant', (
            "import time\n"
            "open(%r, 'w').write('x')\n"
            "time.sleep(6)\n"
            "open(%r, 'w').write(repr(time.time()))\n") % (str(self.work / 'occupant-started'), str(self.work / 'occupant-ended')),
            '--cargo-target-dir', str(target))
        deadline = time.time() + 60
        while not (self.work / 'occupant-started').exists():
            self.assertLess(time.time(), deadline, 'the occupant never started')
            self.assertIsNone(occupant.poll(), occupant.communicate()[1] if occupant.poll() is not None else '')
            time.sleep(0.1)
        waiter = self.heavy_run('real-waiter', "import time\nopen(%r, 'a').write(repr(time.time()) + '\\n')\n" % str(self.work / 'ran'),
                                '--cargo-target-dir', str(target), '--max-wait-s', '120')
        _, err = waiter.communicate(timeout=180)
        occupant.communicate(timeout=60)
        self.assertEqual(waiter.returncode, 0, err)
        runs = (self.work / 'ran').read_text().split()
        self.assertEqual(len(runs), 1, 'the waiting job must run exactly once')
        self.assertGreater(float(runs[0]), float((self.work / 'occupant-ended').read_text()), 'it ran before the occupant finished')
        self.assertIn('queueing', err)
        self.assertNotIn('unavailable', err.lower())
        self.assertNotIn('WARNING', err)
        entry, = [e for e in self.entries() if e['label'] == 'real-waiter']
        self.assertEqual(entry['state'], 'RELEASED')
        self.assertLessEqual(_t(entry['created']), _t(entry['grant']['at']))
        self.assertLessEqual(_t(entry['grant']['at']), _t(entry['holder']['claimed_at']))
        self.assertLessEqual(_t(entry['holder']['claimed_at']), _t(entry['release']['at']))
        self.assertEqual(self.reservations(), [])


if __name__ == '__main__':
    unittest.main()
