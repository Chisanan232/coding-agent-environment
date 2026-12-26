#!/usr/bin/env python3
"""Banded per-job caps (SPE-150 PR6): granted jobs and test threads exported to a declared Cargo class, never above the job's own."""
from datetime import timedelta
from importlib.util import module_from_spec, spec_from_file_location
import os
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, file):
    spec = spec_from_file_location(name, ROOT / file)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


da = load('disk_admission', 'scripts/disk-admission.py')
shadow = load('shadow_budget_tests', 'tests/test-shadow-budget.py')
queue_tests = load('admission_queue_tests', 'tests/test-admission-queue.py')
GIB = 1024 ** 3
VARS = ('CARGO_BUILD_JOBS', 'RUST_TEST_THREADS', 'NEXTEST_TEST_THREADS', 'VITEST_MAX_WORKERS')


def fields(name='build-crate'):
    out, error = da.resolve_workload(name, None, None, None, env={}, home='/nonexistent-home', cwd='/work/wt')
    assert error is None
    return out


def budget(name='build-crate', band='GREEN', **kw):
    request = shadow.request(dict(fields(name), excl_keys=[]) if name else {})
    return da.budget_decision(shadow.host(band=band, **kw), [], request, shadow.CAPS)


class GrantEnv(unittest.TestCase):
    def test_green_exports_the_full_class_defaults(self):
        self.assertEqual(da.grant_env(budget(), fields(), {}), {'CARGO_BUILD_JOBS': '4', 'RUST_TEST_THREADS': '4', 'VITEST_MAX_WORKERS': '4'})
        self.assertEqual(da.grant_env(budget('build-workspace'), fields('build-workspace'), {}),
                         {'CARGO_BUILD_JOBS': '8', 'RUST_TEST_THREADS': '8', 'NEXTEST_TEST_THREADS': '8', 'VITEST_MAX_WORKERS': '8'})
        self.assertIn('NEXTEST_TEST_THREADS', da.grant_env(budget('build-cold-isolated'), fields('build-cold-isolated'), {}))

    def test_amber_reduces_to_the_class_minimum(self):
        self.assertEqual(da.grant_env(budget(band='AMBER'), fields(), {}), {'CARGO_BUILD_JOBS': '2', 'RUST_TEST_THREADS': '2', 'VITEST_MAX_WORKERS': '2'})
        self.assertEqual(da.grant_env(budget('build-workspace', 'AMBER'), fields('build-workspace'), {})['CARGO_BUILD_JOBS'], '4')

    def test_red_grants_the_class_minimum(self):
        self.assertEqual(da.grant_env(budget(band='RED'), fields(), {}), {'CARGO_BUILD_JOBS': '2', 'RUST_TEST_THREADS': '2', 'VITEST_MAX_WORKERS': '2'})
        self.assertEqual(da.grant_env(budget('build-workspace', 'RED'), fields('build-workspace'), {})['CARGO_BUILD_JOBS'], '4')

    def test_an_unavailable_budget_exports_the_declared_figures(self):
        down = da.budget_decision(None, [], None, shadow.CAPS)
        self.assertEqual(da.grant_env(down, fields(), {}), {'CARGO_BUILD_JOBS': '4', 'RUST_TEST_THREADS': '4', 'VITEST_MAX_WORKERS': '4'})
        self.assertEqual(da.grant_env({'status': 'unavailable'}, fields('build-workspace'), {'CARGO_BUILD_JOBS': '3'}),
                         {'CARGO_BUILD_JOBS': '3', 'RUST_TEST_THREADS': '8', 'NEXTEST_TEST_THREADS': '8', 'VITEST_MAX_WORKERS': '8'})
        self.assertEqual(da.grant_env(down, {}, {}), {})

    def test_no_budget_and_a_state_only_budget_change_nothing(self):
        state_only = da.budget_decision(shadow.host(), [], None, shadow.CAPS)
        for none in (None, {}, state_only):
            self.assertEqual(da.grant_env(none, fields(), {}), {})

    def test_no_class_or_a_class_without_an_entry_exports_nothing(self):
        self.assertEqual(da.grant_env(budget(), {}, {}), {})
        self.assertEqual(da.grant_env(budget(), None, {}), {})
        for name in ('light', 'remote', 'container-suite'):
            self.assertEqual(da.grant_env(budget(), fields(name), {}), {}, name)

    def test_an_explicit_setting_is_respected_and_only_ever_lowered(self):
        env = {'CARGO_BUILD_JOBS': '2', 'RUST_TEST_THREADS': '16', 'VITEST_MAX_WORKERS': '16'}
        self.assertEqual(da.grant_env(budget(), fields(), env), {'CARGO_BUILD_JOBS': '2', 'RUST_TEST_THREADS': '4', 'VITEST_MAX_WORKERS': '4'})
        self.assertEqual(da.grant_env(budget(), fields(), {'CARGO_BUILD_JOBS': '4'})['CARGO_BUILD_JOBS'], '4')

    def test_vitest_workers_follow_the_test_threads_and_are_only_ever_lowered(self):
        self.assertEqual(da.grant_env(budget(), fields(), {})['VITEST_MAX_WORKERS'], '4')
        self.assertEqual(da.grant_env(budget(), fields(), {'VITEST_MAX_WORKERS': '64'})['VITEST_MAX_WORKERS'], '4')
        self.assertNotEqual(da.grant_env(budget(), fields(), {'VITEST_MAX_WORKERS': '1'}).get('VITEST_MAX_WORKERS'), '4')
        self.assertEqual(da.grant_env(budget(band='RED'), fields(), {})['VITEST_MAX_WORKERS'], '2')

    def test_unset_and_empty_take_the_grant(self):
        for value in (None, '', '   '):
            env = {} if value is None else {'CARGO_BUILD_JOBS': value}
            self.assertEqual(da.grant_env(budget(), fields(), env)['CARGO_BUILD_JOBS'], '4', value)

    def test_a_setting_that_is_not_a_positive_integer_is_never_touched(self):
        for bad in ('0', '-1', 'default', 'num-cpus-2', 'abc', '2.5', '+3', '\u0663'):
            env = {'CARGO_BUILD_JOBS': bad, 'RUST_TEST_THREADS': bad, 'NEXTEST_TEST_THREADS': bad, 'VITEST_MAX_WORKERS': bad}
            self.assertEqual(da.grant_env(budget('build-workspace'), fields('build-workspace'), env), {}, bad)

    def test_an_oversized_integer_is_lowered_and_never_raises(self):
        for big in ('9' * 7, '1' + '0' * 5000, '9' * 4301):
            self.assertEqual(da.grant_env(budget(), fields(), {'CARGO_BUILD_JOBS': big})['CARGO_BUILD_JOBS'], '4', big[:8])
        self.assertEqual(da.grant_env(budget(), fields(), {'CARGO_BUILD_JOBS': '0000002'})['CARGO_BUILD_JOBS'], '2')
        self.assertNotIn('CARGO_BUILD_JOBS', da.grant_env(budget(), fields(), {'CARGO_BUILD_JOBS': '0' * 5000}))

    def test_only_the_unusable_variable_is_left_alone(self):
        out = da.grant_env(budget(), fields(), {'CARGO_BUILD_JOBS': '-1'})
        self.assertEqual(out, {'RUST_TEST_THREADS': '4', 'VITEST_MAX_WORKERS': '4'})

    def test_the_cap_is_two_lanes(self):
        self.assertEqual(da.HEAVY_LANES, {'emergency': 0, 'low': 0, 'stable': 2, 'wide': 2})


class RunEnv(queue_tests.QueueBase):
    def setUp(self):
        super().setUp()
        patcher = unittest.mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in VARS:
            os.environ.pop(name, None)
        self.seen = []

    def run_job(self, declared, host_fn, label='job'):
        def capture(program, args):
            self.seen.append({k: os.environ.get(k) for k in VARS})
        return da.run_reserved(label, 20 * GIB, ['true'], self.path, lambda: 400 * GIB, exec_fn=capture, declared=declared, host_fn=host_fn)

    def host_fn(self, **kw):
        return lambda: shadow.host(time=self.now + timedelta(days=3650), **kw)

    def test_green_and_amber_runs_export_their_band(self):
        self.assertEqual(self.run_job(fields(), self.host_fn()), 0)
        self.assertEqual(self.seen[-1], {'CARGO_BUILD_JOBS': '4', 'RUST_TEST_THREADS': '4', 'NEXTEST_TEST_THREADS': None, 'VITEST_MAX_WORKERS': '4'})
        da.release('job', self.path)
        for name in VARS:
            os.environ.pop(name, None)
        self.assertEqual(self.run_job(fields(), self.host_fn(band='AMBER')), 0)
        self.assertEqual(self.seen[-1]['CARGO_BUILD_JOBS'], '2')

    def test_red_and_unavailable_budgets_still_cap_the_job_and_no_budget_leaves_it_alone(self):
        def boom():
            raise OSError('no sample')
        for label, hf, jobs in (('red', self.host_fn(band='RED'), '2'), ('down', boom, '4'), ('none', None, None)):
            self.assertEqual(self.run_job(fields(), hf, label), 0)
            self.assertEqual(self.seen[-1]['CARGO_BUILD_JOBS'], jobs, label)
            da.release(label, self.path)
            os.environ.pop('CARGO_BUILD_JOBS', None)
            os.environ.pop('RUST_TEST_THREADS', None)

    def test_legacy_runs_are_untouched(self):
        self.assertEqual(self.run_job({}, self.host_fn()), 0)
        self.assertEqual(self.seen[-1], dict.fromkeys(VARS))

    def test_an_explicit_lower_setting_survives(self):
        os.environ['CARGO_BUILD_JOBS'] = '1'
        os.environ['RUST_TEST_THREADS'] = '32'
        self.run_job(fields(), self.host_fn())
        self.assertEqual((self.seen[-1]['CARGO_BUILD_JOBS'], self.seen[-1]['RUST_TEST_THREADS']), ('1', '4'))

    def test_a_refused_run_never_reaches_the_exec_or_the_environment(self):
        proc = self.holder('busy')
        self.assertEqual(self.run_job(fields(), self.host_fn()), 77)
        self.assertEqual(self.seen, [])
        self.assertIsNone(os.environ.get('CARGO_BUILD_JOBS'))
        del proc

    def test_queue_claim_takes_the_class_from_the_entry_not_the_caller(self):
        self.assertTrue(self.enqueue(declared=fields())['ok'])
        qid = da.queue_advance(self.path, lambda: 400 * GIB, now=self.now)['granted'][0]
        entry = self.entries()[qid]
        kw = dict(pid=os.getpid(), now=self.now, memory_fn=lambda: (True, 'ok'), exec_fn=lambda p, a: None, host_fn=self.host_fn())
        # A claim declaring another class is refused before any export (the entry keeps the grant) ...
        refused = da.queue_claim(self.path, qid, entry['label'], entry['bytes'], shadow.ARGV, str(self.worktree), lambda: 400 * GIB,
                                 declared=fields('container-suite'), **kw)
        self.assertFalse(refused['ok'])
        self.assertIsNone(os.environ.get('CARGO_BUILD_JOBS'))
        # ... and an accepted claim passes the entry's recorded fields to the exporter, whatever the caller held.
        with unittest.mock.patch.object(da, 'apply_grant_env') as exporter:
            ok = da.queue_claim(self.path, qid, entry['label'], entry['bytes'], shadow.ARGV, str(self.worktree), lambda: 400 * GIB,
                                declared=fields(), **kw)
        self.assertTrue(ok['ok'], ok)
        (_, used), _ = exporter.call_args
        self.assertEqual(used['class'], 'build-crate')
        self.assertEqual(used['cpu_slots'], entry['cpu_slots'])

    def test_queue_claim_exports_the_same_grant(self):
        self.assertTrue(self.enqueue(declared=fields())['ok'])
        qid = da.queue_advance(self.path, lambda: 400 * GIB, now=self.now)['granted'][0]
        entry = self.entries()[qid]
        out = da.queue_claim(self.path, qid, entry['label'], entry['bytes'], shadow.ARGV, str(self.worktree), lambda: 400 * GIB,
                             pid=os.getpid(), now=self.now, memory_fn=lambda: (True, 'ok'),
                             exec_fn=lambda p, a: self.seen.append({k: os.environ.get(k) for k in VARS}), declared=fields(),
                             host_fn=self.host_fn(band='AMBER'))
        self.assertTrue(out['ok'], out)
        self.assertEqual(self.seen[-1]['CARGO_BUILD_JOBS'], '2')
        self.assertEqual(out['budget']['granted_jobs'], 2)


if __name__ == '__main__':
    unittest.main()
