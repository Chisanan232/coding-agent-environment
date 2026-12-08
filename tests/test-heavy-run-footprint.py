#!/usr/bin/env python3
"""heavy-run footprint writer (SPE-216 slice 3): one `footprint` line per job that ran, observation only.

The runner is the fake from test-heavy-run.py; the admission module and the probe are the real ones, pointed at a temp state
directory and a fake home, so no live admission state is touched.
"""
from importlib.util import module_from_spec, spec_from_file_location
from datetime import datetime, timedelta, timezone
from pathlib import Path
import contextlib
import io
import json
import os
import stat
import tempfile
import time
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]
GIB = 2 ** 30
ARGV_SENTINEL = 'sentinel-argv-3c9e1f'
ENV_SENTINEL = 'sentinel-env-value-77d2'


def load(name, file):
    spec = spec_from_file_location(name, ROOT / file)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


base = load('heavy_run_tests', 'tests/test-heavy-run.py')
hr, da = base.hr, base.da
probe = load('footprint_probe_under_test', 'scripts/footprint-probe.py')

WRITER = '''\
#!/usr/bin/env python3
import os, sys
open(os.path.join(os.environ['FAKE_DIR'], 'command.ran'), 'a').write('x')
if os.environ.get('FP_WRITE'):
    open(os.environ['FP_WRITE'], 'wb').write(b'x' * 200_000)
sys.exit(int(os.environ.get('FAKE_COMMAND_RC', '0')))
'''


def iso(offset_s=0):
    return da.iso_utc(datetime.now(timezone.utc) + timedelta(seconds=offset_s))


class Footprint(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name).resolve()
        for name, body in (('runner', base.FAKE_RUNNER), ('command', WRITER)):
            path = self.dir / name
            path.write_text(body)
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.home = self.dir / 'home'
        self.shared = self.home / 'shared-target'
        self.isolated = self.dir / 'iso-target'
        for directory in (self.home / '.cargo', self.shared, self.isolated):
            directory.mkdir(parents=True)
        (self.home / '.cargo/config.toml').write_text('[build]\ntarget-dir = "%s"\n' % self.shared)
        self.state = self.dir / 'admission' / 'state.json'
        self.state.parent.mkdir()
        self.mode('free')
        self.env = {'PATH': os.environ['PATH'], 'FAKE_DIR': str(self.dir), 'SENTINEL_TOKEN': ENV_SENTINEL}
        self.patch(hr, 'RUNNER', str(self.dir / 'runner'))
        self.patch(hr, 'RECOVERY_LIB', str(self.dir / 'absent-recovery.py'))
        self.patch(hr, '_footprint_libs', lambda: (da, probe))
        self.patch(hr, '_footprint_state_path', lambda admission: self.state)
        self.patch(da, 'account_home', lambda: self.home)
        self.patch(da, '_queue_entries', lambda state_path: ([], []))
        self.patch(da, '_reservation_holders', lambda state_path: [])

    def tearDown(self):
        """A job's footprint thread may outlive its test (a test can abandon it on purpose). Let it finish while this test's patches
        still point at a scratch state, so a late write never reaches the live measurement log."""
        import threading
        if getattr(self, 'release', None) is not None:
            self.release.set()
        for thread in threading.enumerate():
            if thread is not threading.current_thread() and thread.name == hr.FOOTPRINT_THREAD:
                thread.join(30)
                self.assertFalse(thread.is_alive(), 'footprint thread still running at teardown')

    def patch(self, target, name, value):
        patcher = unittest.mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def mode(self, value):
        (self.dir / 'mode').write_text(value)

    def invoke(self, target=None, write=True, rc=0, extra=('--class', 'build-workspace'), bytes_=40 * GIB):
        target = target or self.isolated
        self.env['CARGO_TARGET_DIR'] = str(target)
        self.env['FAKE_COMMAND_RC'] = str(rc)
        self.env.pop('FP_WRITE', None)
        if write:
            self.env['FP_WRITE'] = str(target / 'artifact.rlib')
        args = hr.parse(['--label', 'fp-job', '--bytes', str(bytes_), *extra, '--', str(self.dir / 'command'), ARGV_SENTINEL])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = hr.admitted(args, self.env, sleep=lambda s: None, clock=lambda: 0.0)
        return code, err.getvalue()

    def lines(self):
        return [ln for ln in da._read_measurement_lines(self.state)[0] if ln.get('event') == 'footprint']

    def ran(self):
        path = self.dir / 'command.ran'
        return len(path.read_text()) if path.exists() else 0

    def one_line(self):
        found = self.lines()
        self.assertEqual(len(found), 1)
        return found[0]

    @unittest.skipUnless(hasattr(os.stat_result, 'st_birthtime'), 'needs st_birthtime')
    def test_isolated_target_is_attributed_exclusively(self):
        code, _ = self.invoke()
        self.assertEqual(code, 0)
        line = self.one_line()
        self.assertEqual((line['attribution'], line['reason']), ('exclusive', 'ok'))
        self.assertEqual(line['resource'], {'key': da.CARGO_KEY + str(self.isolated), 'kind': 'cargo-isolated'})
        self.assertGreaterEqual(line['born_bytes'], 200_000)
        self.assertEqual((line['event'], line['fp_v'], line['v'], line['class'], line['label']), ('footprint', 1, 1, 'build-workspace', 'fp-job'))
        self.assertEqual(line['overlap'], {'clashing': 0, 'keyless': 0})
        self.assertFalse(line['walk']['truncated'])
        self.assertLessEqual(line['window']['start'], line['window']['end'])
        self.assertIs(line['rustc_wrapper_set'], False)
        self.assertNotIn('peak_born_bytes', line)
        self.assertTrue(line['host'] and line['machine'])

    @unittest.skipUnless(hasattr(os.stat_result, 'st_birthtime'), 'needs st_birthtime')
    def test_the_shared_target_is_labelled_shared_and_a_clashing_holder_makes_it_unknown(self):
        key = da.CARGO_KEY + str(self.shared)
        self.invoke(self.shared)
        self.assertEqual(self.one_line()['resource']['kind'], 'cargo-shared')
        self.assertEqual(self.one_line()['attribution'], 'exclusive')
        other = {'id': 'q000042', 'label': 'other', 'excl_keys': [key], 'holder': {'pid': 1234, 'start_token': 't', 'claimed_at': iso(-60)},
                 'release': {'at': iso(3600)}}
        self.patch(da, '_queue_entries', lambda state_path: ([other], []))
        self.invoke(self.shared)
        newest = self.lines()[-1]
        self.assertEqual((newest['attribution'], newest['reason']), ('unknown', 'clashing-holder'))
        self.assertEqual(newest['overlap'], {'clashing': 1, 'keyless': 0})

    def test_a_holder_on_another_target_is_not_a_clash_and_a_keyless_one_is(self):
        apart = {'id': 'q000043', 'label': 'apart', 'excl_keys': [da.CARGO_KEY + str(self.shared)],
                 'holder': {'pid': 1, 'start_token': 't', 'claimed_at': iso(-60)}}
        keyless = {'id': 'q000044', 'label': 'legacy', 'holder': {'pid': 2, 'start_token': 't', 'claimed_at': iso(-60)}}
        finished_before = {'id': 'q000045', 'label': 'old', 'holder': {'pid': 3, 'start_token': 't', 'claimed_at': '2020-01-01T00:00:00Z'},
                           'release': {'at': '2020-01-01T00:10:00Z'}}
        self.patch(da, '_queue_entries', lambda state_path: ([apart, keyless, finished_before], []))
        self.invoke()
        line = self.one_line()
        self.assertEqual(line['overlap'], {'clashing': 0, 'keyless': 1})
        self.assertEqual((line['attribution'], line['reason']), ('unknown', 'keyless-holder' if hasattr(os.stat_result, 'st_birthtime') else 'no-birthtime'))

    def test_a_run_only_the_measurement_log_remembers_counts_as_keyless(self):
        for offset, event in ((-60, 'reserve'), (3600, 'end')):    # started before the job and ended after it
            da._append_measurement(self.state, {'label': 'ghost', 'pid': 99, 'start_token': 'g', 'v': 1, 'ts': iso(offset), 'event': event})
        self.invoke()
        self.assertEqual(self.one_line()['overlap'], {'clashing': 0, 'keyless': 1})

    def test_the_runs_own_pid_and_token_come_from_the_measurement_log(self):
        da._append_measurement(self.state, {'label': 'fp-job', 'pid': 4242, 'start_token': 'tok', 'v': 1, 'ts': iso(), 'event': 'reserve'})
        self.invoke()
        line = self.one_line()
        self.assertEqual((line['label'], line['pid'], line['start_token']), ('fp-job', 4242, 'tok'))
        self.assertEqual(line['overlap']['keyless'], 0)   # its own start line is not another holder

    def test_a_queued_job_carries_its_queue_id(self):
        self.mode('queue')
        self.invoke()
        self.assertEqual(self.one_line()['queue_id'], 'q000900')
        self.assertEqual(self.ran(), 1)

    def test_docker_is_shared_with_no_byte_claim(self):
        code, _ = self.invoke(extra=('--class', 'container-suite'), bytes_=20 * GIB)
        self.assertEqual(code, 0)
        line = self.one_line()
        self.assertEqual((line['attribution'], line['reason'], line['resource']['kind']), ('shared', 'shared-daemon', 'docker'))
        self.assertNotIn('born_bytes', line)

    def test_no_line_for_a_job_without_an_exclusive_key(self):
        for extra in (('--class', 'build-workspace', '--no-cargo-target'), ()):
            with self.subTest(extra=extra):
                self.invoke(extra=extra)
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.ran(), 2)

    def test_a_walk_that_raises_is_recorded_unknown_and_the_exit_code_stays(self):
        self.patch(probe, 'walk', unittest.mock.Mock(side_effect=OSError('boom')))
        code, _ = self.invoke(rc=7)
        self.assertEqual(code, 7)
        self.assertEqual((self.one_line()['attribution'], self.one_line()['reason']), ('unknown', 'walk-error'))

    def test_a_missing_probe_module_changes_nothing_but_one_stderr_line(self):
        def loader(path, name):
            if path == hr.FOOTPRINT_LIB:
                raise FileNotFoundError(path)
            return da

        self.patch(hr, 'FOOTPRINT_LIB', str(self.dir / 'missing-probe.py'))
        self.patch(hr, '_footprint_libs', lambda: (hr._load_lib(str(self.dir / 'a'), 'a'), hr._load_lib(hr.FOOTPRINT_LIB, 'b')))
        self.patch(hr, '_load_lib', loader)
        code, err = self.invoke(rc=5)
        self.assertEqual((code, self.ran(), self.lines()), (5, 1, []))
        self.assertEqual(sum('footprint not recorded' in ln for ln in err.splitlines()), 1)

    def test_a_failing_append_never_changes_the_exit_code(self):
        self.patch(da, '_append_measurement', unittest.mock.Mock(side_effect=OSError('disk full')))
        code, err = self.invoke(rc=9)
        self.assertEqual((code, self.ran()), (9, 1))
        self.assertIn('footprint not recorded (OSError)', err)

    def test_a_termination_or_interrupt_while_waiting_never_changes_the_exit_code(self):
        for raised in (SystemExit(143), SystemExit(129), KeyboardInterrupt()):
            with self.subTest(raised=type(raised).__name__ + str(getattr(raised, 'code', ''))):
                with unittest.mock.patch.object(hr.threading.Thread if hasattr(hr, 'threading') else __import__('threading').Thread,
                                                'join', side_effect=raised):
                    code, err = self.invoke(rc=6)
                self.assertEqual((code, self.ran()), (6, self.ran()))
                self.assertIn('footprint not recorded', err)

    def test_a_walk_stuck_in_the_kernel_is_abandoned_at_the_deadline(self):
        import threading
        release = self.release = threading.Event()
        self.patch(hr, '_record_footprint', lambda *a, **k: release.wait(30))
        self.patch(hr, 'FOOTPRINT_DEADLINE_S', 0.05)
        started = time.monotonic()
        code, err = self.invoke(rc=4)
        self.assertEqual(code, 4)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn('footprint measurement abandoned (deadline)', err)

    def test_a_signal_death_still_maps_to_128_plus_n(self):
        self.env['FAKE_COMMAND_KILL'] = '15'
        (self.dir / 'command').write_text(base.COMMAND)
        code, _ = self.invoke(write=False)
        self.assertEqual(code, 128 + 15)

    def test_the_opt_out_env_skips_everything(self):
        self.env[hr.NO_FOOTPRINT_ENV] = '1'
        code, _ = self.invoke()
        self.assertEqual((code, self.ran(), self.lines()), (0, 1, []))

    def test_a_job_that_never_started_leaves_no_line(self):
        self.mode('broken')
        code, _ = self.invoke()
        self.assertEqual((code, self.ran(), self.lines()), (2, 0, []))

    def test_the_line_holds_no_argv_env_value_or_secret(self):
        self.env['RUSTC_WRAPPER'] = 'sccache-' + ENV_SENTINEL
        self.invoke()
        text = (self.state.parent / da.MEASUREMENTS_NAME).read_text()
        self.assertIn('"footprint"', text)
        for secret in (ARGV_SENTINEL, ENV_SENTINEL, 'sccache-'):
            self.assertNotIn(secret, text)
        self.assertIs(self.one_line()['rustc_wrapper_set'], True)

    def test_admission_calls_are_identical_with_and_without_the_footprint(self):
        def shape():
            path = self.dir / 'runner.jsonl'
            calls = [c['argv'] for c in map(json.loads, path.read_text().splitlines()) if 'argv' in c]
            path.unlink()
            (self.dir / 'polls').unlink(missing_ok=True)   # the fake runner's poll counter starts over
            return [[a for a in argv if not a.startswith('/') and 'heavy-run-' not in a] for argv in calls]

        self.mode('queue')
        self.invoke()
        with_footprint = shape()
        self.env[hr.NO_FOOTPRINT_ENV] = '1'
        self.invoke()
        self.assertEqual(with_footprint, shape())

    def test_the_footprint_runs_after_the_lane_is_released(self):
        order = []
        real_release = hr._release
        self.patch(hr, '_release', lambda cmd, env: (order.append('release'), real_release(cmd, env))[1])
        self.patch(hr, 'record_footprint', lambda *a, **k: order.append('footprint'))
        self.invoke()
        self.assertEqual(order, ['release', 'footprint'])


if __name__ == '__main__':
    unittest.main()
