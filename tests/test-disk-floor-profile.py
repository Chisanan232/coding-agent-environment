#!/usr/bin/env python3
"""Workload-specific disk floors on a reviewed host profile (ADR 0017 revision 20). Synthetic hosts only: the host identity,
free space and processes are injected, and nothing here reads or changes the real machine's admission state."""
from importlib.util import module_from_spec, spec_from_file_location
from datetime import datetime, timedelta, timezone
import contextlib
import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location('disk_admission', ROOT / 'scripts/disk-admission.py')
da = module_from_spec(spec)
spec.loader.exec_module(da)
mspec = spec_from_file_location('memory_admission', ROOT / 'scripts/memory-admission.py')
ma = module_from_spec(mspec)
mspec.loader.exec_module(ma)
GIB = 1024 ** 3
INTEL = ('ECD84ABF-45B6-54BE-8248-3232D49343CB', 'x86_64')
SHIPPED_LAUNCHERS = copy.deepcopy(da.FLOOR_PROFILES[INTEL]['launchers'])
M3 = ('00000000-1111-2222-3333-444444444444', 'arm64')
SAME_UUID_OTHER_ARCH = ('ECD84ABF-45B6-54BE-8248-3232D49343CB', 'arm64')
NOW = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
GATE_ARGV = ['pytest']


class Base(unittest.TestCase):
    identity = INTEL

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.path = root / 'admission/state.json'
        self.worktree = root / 'wt'
        self.worktree.mkdir()
        self.launcher = root / 'ab-launcher.mjs'
        self.launcher.write_text('console.log("isolated chrome touch A/B")\n')
        self.digest = hashlib.sha256(self.launcher.read_bytes()).hexdigest()
        self.holders = []
        self.addCleanup(self.stop_holders)
        self.profiles = copy.deepcopy(da.FLOOR_PROFILES)
        self.profiles[INTEL]['launchers']['chrome-bench-isolated'] = {self.digest: 'test-launcher'}
        self.use(self.identity)

    def use(self, identity, profiles=None):
        patches = [unittest.mock.patch.object(da, 'FLOOR_PROFILES', profiles if profiles is not None else self.profiles),
                   unittest.mock.patch.object(da, 'HOST_IDENTITY_FN', lambda: identity)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        da.reset_floor_profile()
        self.addCleanup(da.reset_floor_profile)

    def stop_holders(self):
        for proc in self.holders:
            proc.kill()
            proc.wait()

    def chrome_argv(self):
        return ['node', str(self.launcher), '--ab', 'touch']

    def declare(self, name, argv=None, nbytes=None):
        fields, error = da.resolve_workload(name, None, None, nbytes, argv=argv, now=NOW)
        return fields, error

    def reserve(self, label, declared, nbytes, free, **options):
        proc = subprocess.Popen(['/bin/sleep', '300'], stdin=subprocess.DEVNULL)
        self.holders.append(proc)
        result = da.reserve(label, nbytes, proc.pid, self.path, lambda: free, now=NOW, declared=declared or None, **options)
        return result

    def seed(self, free=150):
        """A healthy history: without a state file, free space under 50 GiB counts as latched (unchanged rule)."""
        self.assertTrue(da.evaluate('light', self.path, lambda: free * GIB, NOW)['admit'])

    def chrome(self):
        fields, error = self.declare('chrome-bench-isolated', self.chrome_argv(), 2 * GIB)
        self.assertIsNone(error)
        return fields


class Profile(Base):
    def test_shipped_profile_is_valid_for_the_intel_host_only(self):
        da.reset_floor_profile()
        self.assertEqual(da.host_floor_profile()['floors_gib'], {'python-gate': 25, 'chrome-bench-isolated': 40})
        self.assertEqual(list(da.FLOOR_PROFILES), [INTEL])

    def test_every_shipped_floor_clears_the_emergency_tier_by_the_class_bytes_plus_a_margin(self):
        for name, gib in da.FLOOR_PROFILES[INTEL]['floors_gib'].items():
            self.assertGreaterEqual(gib, da.EMERGENCY_BELOW // GIB + da.FLOOR_MIN_HEADROOM_GIB + da.WORKLOAD_CLASSES[name]['disk_gib'], name)
            self.assertLess(gib, da.LOW_BELOW // GIB, name)
            self.assertNotEqual(da.WORKLOAD_CLASSES[name]['excl'], 'allowlist')

    def test_classes_without_evidence_stay_at_the_universal_floor(self):
        floors = da.FLOOR_PROFILES[INTEL]['floors_gib']
        for name in ('light', 'remote', 'build-crate', 'build-workspace', 'build-cold-isolated', 'container-suite', 'maintenance'):
            self.assertNotIn(name, floors)
            self.assertEqual(da.record_floor({'class': name, 'floor_proof': name}), da.HEAVY_FLOOR)

    def test_invalid_profiles_fail_safe_to_100_gib(self):
        broken = [{'floors_gib': {'chrome-bench-isolated': 15}}, {'floors_gib': {'chrome-bench-isolated': 100}},
                  {'floors_gib': {'chrome-bench-isolated': 40.5}}, {'floors_gib': {'chrome-bench-isolated': True}},
                  {'floors_gib': {'chrome-bench-isolated': 21}}, {'floors_gib': {'no-such-class': 40}},
                  {'floors_gib': {'maintenance': 40}}, {'floors_gib': 'x'}, {}, None, 7]
        for profile in broken:
            profiles = {INTEL: profile}
            with self.subTest(profile=profile):
                self.use(INTEL, profiles)
                self.assertIsNone(da.host_floor_profile())
                self.assertIsNone(da.profile_floor_bytes('chrome-bench-isolated'))
                self.assertEqual(da.record_floor({'class': 'chrome-bench-isolated', 'floor_proof': 'chrome-bench-isolated'}), da.HEAVY_FLOOR)

    def test_unreadable_identity_fails_safe(self):
        for reader in (lambda: None, lambda: (_ for _ in ()).throw(OSError('no ioreg')), lambda: 'ECD84ABF', lambda: (1, 2, 3)):
            with self.subTest(reader=reader):
                da.reset_floor_profile()
                with unittest.mock.patch.object(da, 'HOST_IDENTITY_FN', reader):
                    self.assertIsNone(da.host_floor_profile())
                    self.assertEqual(da.record_floor({'class': 'python-gate', 'floor_proof': 'python-gate'}), da.HEAVY_FLOOR)

    def test_identity_parser_reads_ioreg_and_refuses_anything_else(self):
        out = '  | {\n  |   "IOPlatformUUID" = "ecd84abf-45b6-54be-8248-3232d49343cb"\n  | }\n'
        done = subprocess.CompletedProcess([], 0, stdout=out, stderr='')
        with unittest.mock.patch.object(da.subprocess, 'run', return_value=done), unittest.mock.patch.object(da.os, 'uname') as uname:
            uname.return_value.machine = 'x86_64'
            self.assertEqual(da.read_host_identity(), INTEL)
        with unittest.mock.patch.object(da.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, stdout=out, stderr='')):
            self.assertIsNone(da.read_host_identity())
        with unittest.mock.patch.object(da.subprocess, 'run', side_effect=OSError('missing')):
            self.assertIsNone(da.read_host_identity())
        with unittest.mock.patch.object(da.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='nothing', stderr='')):
            self.assertIsNone(da.read_host_identity())


class UnprofiledHostsAreUnchanged(Base):
    """The M3, an unknown host and the right UUID on the wrong architecture keep the universal floor, byte for byte."""

    def each_host(self):
        for identity in (M3, SAME_UUID_OTHER_ARCH, None):
            self.use(identity)
            yield identity

    def test_heavy_stays_refused_at_89_gib_and_says_the_same_thing(self):
        for identity in self.each_host():
            with self.subTest(identity=identity):
                result = da.evaluate('heavy', self.path, lambda: 89 * GIB, NOW)
                self.assertFalse(result['admit'])
                self.assertEqual(result['reason'], 'heavy refused in tier low')
                fields, error = self.declare('chrome-bench-isolated', self.chrome_argv(), 2 * GIB)
                self.assertIsNone(error)
                self.assertNotIn('floor_proof', fields)
                self.assertEqual(self.reserve('m3-chrome', fields, 2 * GIB, 89 * GIB)['reason'], 'heavy refused in tier low')

    def test_over_capacity_text_and_threshold_are_the_old_ones(self):
        for identity in self.each_host():
            with self.subTest(identity=identity):
                fields, _ = self.declare('python-gate', GATE_ARGV, 4 * GIB)
                self.assertNotIn('floor_proof', fields)
                result = self.reserve('m3-gate-%s' % (identity or ('none',))[0][:4], fields, 4 * GIB, 103 * GIB)
                self.assertFalse(result['admit'])
                self.assertEqual(result['reason'], 'over-capacity: 103.0 GiB free, 0.0 GiB reserved, 4.0 GiB requested, floor 100 GiB')

    def test_no_new_keys_and_no_identity_read_for_a_class_no_profile_lists(self):
        reads = []
        self.use(M3)
        with unittest.mock.patch.object(da, 'HOST_IDENTITY_FN', lambda: reads.append(1) or M3):
            da.reset_floor_profile()
            fields, error = self.declare('build-crate', ['cargo', 'test', '-p', 'x'], 10 * GIB)
            self.assertIsNone(error)
            self.assertEqual(reads, [])
            self.assertNotIn('floor_proof', fields)
            result = da.evaluate('heavy', self.path, lambda: 150 * GIB, NOW)
            self.assertEqual(sorted(result), ['admit', 'free_bytes', 'latch', 'reason', 'tier', 'timestamp'])
            self.assertEqual(reads, [])

    def test_class_floor_argument_is_ignored_without_a_proven_record(self):
        # decide() only honours a floor the caller computed from record_floor(); the legacy call shape is untouched.
        self.assertEqual(da.decide('heavy', 89 * GIB, {})[2], 'heavy refused in tier low')
        self.assertEqual(da.decide('heavy', 150 * GIB, {})[2], 'heavy admitted in tier stable')
        self.assertFalse(da.decide('heavy', 89 * GIB, {}, 100 * GIB)[0])
        self.assertFalse(da.decide('heavy', 89 * GIB, {}, 5 * GIB)[0])   # below the emergency tier is never a floor
        self.assertFalse(da.decide('light', 15 * GIB, {}, 10 * GIB)[0])


class Classification(Base):
    def test_chrome_class_needs_the_pinned_launcher(self):
        fields, error = self.declare('chrome-bench-isolated', self.chrome_argv(), 2 * GIB)
        self.assertIsNone(error)
        self.assertEqual(fields['floor_proof'], 'chrome-bench-isolated')
        self.assertEqual(da.record_floor(fields), 40 * GIB)

    def test_chrome_class_is_refused_for_any_other_command(self):
        other = self.launcher.parent / 'other.mjs'
        other.write_text('process.exit(0)\n')
        for argv in (None, [], ['node', str(other)], ['node', '-e', 'x'], ['bash', str(self.launcher)], ['node', 'ab-launcher.mjs'],
                     ['cargo', 'test', '--workspace'], ['node', str(self.launcher.parent / 'missing.mjs')],
                     ['node', str(self.launcher.parent)]):
            with self.subTest(argv=argv):
                fields, error = self.declare('chrome-bench-isolated', argv, 2 * GIB)
                self.assertIsNone(fields)
                self.assertIn('invalid-request: class chrome-bench-isolated', error)

    def test_a_modified_launcher_loses_the_pin(self):
        self.launcher.write_text('console.log("changed")\n')
        fields, error = self.declare('chrome-bench-isolated', self.chrome_argv(), 2 * GIB)
        self.assertIsNone(fields)
        self.assertIn('not pinned', error)

    def test_heavy_run_wrapper_is_stripped_before_proof(self):
        wrapped = list(da.HEAVY_RUN_PROOF_PREFIX) + [str(self.launcher.parent / 'started')] + self.chrome_argv()
        fields, error = self.declare('chrome-bench-isolated', wrapped, 2 * GIB)
        self.assertIsNone(error)
        self.assertEqual(fields['floor_proof'], 'chrome-bench-isolated')

    def test_python_gate_takes_the_floor_only_for_a_whole_suite_pytest(self):
        for argv in (['pytest'], ['pytest', 'tests'], ['python3', '-m', 'pytest']):
            with self.subTest(argv=argv):
                fields, error = self.declare('python-gate', argv, 4 * GIB)
                self.assertIsNone(error)
                self.assertEqual(da.record_floor(fields), 25 * GIB)

    def test_misclassified_python_gate_keeps_100_gib_and_is_not_refused_by_the_classifier(self):
        for argv in (['cargo', 'test', '--workspace'], ['npm', 'run', 'build'], ['pytest', '--cov'], ['bash', '-c', 'pytest; rm x'],
                     ['pytest', '--', 'x'], None):
            with self.subTest(argv=argv):
                fields, error = self.declare('python-gate', argv, 4 * GIB)
                self.assertIsNone(error)
                self.assertNotIn('floor_proof', fields)
                self.assertEqual(da.record_floor(fields), da.HEAVY_FLOOR)

    def test_a_floor_proof_that_names_another_class_or_is_forged_for_a_class_the_profile_omits_is_ignored(self):
        self.assertEqual(da.record_floor({'class': 'build-crate', 'floor_proof': 'chrome-bench-isolated'}), da.HEAVY_FLOOR)
        self.assertEqual(da.record_floor({'class': 'build-crate', 'floor_proof': 'build-crate'}), da.HEAVY_FLOOR)
        self.assertEqual(da.record_floor({'floor_proof': 'python-gate'}), da.HEAVY_FLOOR)
        self.assertEqual(da.record_floor({}), da.HEAVY_FLOOR)
        self.assertEqual(da.record_floor(None), da.HEAVY_FLOOR)

    def test_the_byte_request_cannot_be_below_the_class_peak(self):
        fields, error = self.declare('chrome-bench-isolated', self.chrome_argv(), 1 * GIB)
        self.assertIsNone(fields)
        self.assertIn('below the chrome-bench-isolated default of 2 GiB', error)

    def test_a_malformed_floor_proof_makes_a_record_unreadable(self):
        self.assertFalse(da._valid_declared({'floor_proof': 5}))
        self.assertFalse(da._valid_declared({'floor_proof': 'BAD NAME'}))
        self.assertTrue(da._valid_declared({'floor_proof': 'chrome-bench-isolated'}))

    def test_reserve_cli_never_takes_a_reduced_floor_without_a_command(self):
        # `reserve` (no job argv) cannot prove a class: the chrome class is refused outright, python-gate keeps the full floor.
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = da.main(['reserve', '--label', 'x', '--pid', str(os.getpid()), '--bytes', str(2 * GIB), '--class', 'chrome-bench-isolated'],
                         free_fn=lambda: 89 * GIB, state_path=self.path)
        self.assertEqual(rc, da.REFUSED_EXIT)


class Reservations(Base):
    def test_chrome_job_is_admitted_at_89_gib_and_a_universal_job_is_not(self):
        result = self.reserve('cib-30-ab', self.chrome(), 2 * GIB, 89 * GIB)
        self.assertTrue(result['admit'], result)
        self.assertEqual(result['tier'], 'low')
        self.assertTrue(result['reason'].startswith('reserved 2.0 GiB for cib-30-ab (lane 1 of 1)'), result['reason'])
        other = self.reserve('cargo-job', None, 10 * GIB, 89 * GIB)
        self.assertFalse(other['admit'])

    def test_floor_is_free_minus_reserved_minus_requested(self):
        self.seed()
        refused = self.reserve('c', self.chrome(), 3 * GIB, 42 * GIB)         # 42 - 3 = 39 < 40
        self.assertFalse(refused['admit'])
        self.assertEqual(refused['reason'], 'over-capacity: 42.0 GiB free, 0.0 GiB reserved, 3.0 GiB requested, floor 40 GiB')
        self.assertTrue(self.reserve('a', self.chrome(), 2 * GIB, 42 * GIB)['admit'])   # 42 - 2 = 40

    def test_the_low_tier_offers_one_reduced_lane_and_reserved_bytes_count_against_the_floor(self):
        self.seed()
        first = self.reserve('a', self.chrome(), 2 * GIB, 45 * GIB)
        self.assertTrue(first['admit'], first)
        self.assertIn('lane 1 of 1', first['reason'])
        second = self.reserve('b', self.chrome(), 2 * GIB, 45 * GIB)          # floor math would pass (45 - 2 - 2 = 41): the lane cap refuses
        self.assertFalse(second['admit'])
        self.assertTrue(second['reason'].startswith('lane-cap: 1 of 1 heavy lanes in use'), second['reason'])
        self.path.parent.joinpath('reservations/a.json').unlink()
        big = self.chrome()
        self.assertFalse(self.reserve('c', big, 6 * GIB, 45 * GIB)['admit'])  # 45 - 6 = 39 < 40
        self.assertTrue(self.reserve('d', big, 5 * GIB, 45 * GIB)['admit'])   # 45 - 5 = 40

    def test_two_reduced_jobs_in_the_stable_tier_are_charged_against_one_floor(self):
        # Lane 2 needs the host budget (no sample, no second lane), so the floor sum is checked through the pure helper both sites use.
        first, second = self.chrome(), self.chrome()
        self.assertEqual(da.effective_floor(second, [first]), 40 * GIB)
        self.assertEqual(da.effective_floor(second, [first, {'class': 'build-crate'}]), da.HEAVY_FLOOR)
        self.assertEqual(da.effective_floor({}, [first]), da.HEAVY_FLOOR)

    def test_a_reduced_job_never_eats_the_margin_of_a_full_floor_holder(self):
        # A cargo job admitted at 150 GiB promised free - reserved >= 100. Free then falls to 105 and a chrome job asks for a lane.
        self.assertTrue(self.reserve('cargo', None, 20 * GIB, 150 * GIB)['admit'])
        beside = self.reserve('chrome', self.chrome(), 2 * GIB, 105 * GIB)   # 105 - 20 - 2 = 83 >= 40 but < 100
        self.assertFalse(beside['admit'])
        self.assertIn('floor 100 GiB', beside['reason'])

    def test_a_universal_job_cannot_use_a_reduced_neighbours_floor(self):
        self.assertTrue(self.reserve('chrome', self.chrome(), 2 * GIB, 89 * GIB)['admit'])
        self.assertFalse(self.reserve('cargo', None, 5 * GIB, 89 * GIB)['admit'])

    def test_a_refresh_keeps_the_recorded_proof_without_a_new_declaration(self):
        proc = subprocess.Popen(['/bin/sleep', '300'], stdin=subprocess.DEVNULL)
        self.holders.append(proc)
        first = da.reserve('keep', 2 * GIB, proc.pid, self.path, lambda: 89 * GIB, now=NOW, declared=self.chrome())
        self.assertTrue(first['admit'], first)
        again = da.reserve('keep', 2 * GIB, proc.pid, self.path, lambda: 80 * GIB, now=NOW + timedelta(minutes=5))
        self.assertTrue(again['admit'], again)

    def test_a_dead_holders_leftover_file_does_not_lend_its_floor_to_a_classless_reuse_of_the_label(self):
        self.seed()
        gate, _ = self.declare('python-gate', GATE_ARGV, 4 * GIB)
        proc = subprocess.Popen(['/bin/sleep', '300'], stdin=subprocess.DEVNULL)
        self.assertTrue(da.reserve('lbl', 4 * GIB, proc.pid, self.path, lambda: 45 * GIB, now=NOW, declared=gate)['admit'])
        self.assertTrue(da.reserve('lbl', 4 * GIB, proc.pid, self.path, lambda: 45 * GIB, now=NOW)['admit'])   # same process refresh keeps it
        proc.kill()
        proc.wait()
        leftover = self.path.parent / 'reservations/lbl.json'
        self.assertTrue(leftover.exists())
        reuse = self.reserve('lbl', None, 4 * GIB, 45 * GIB)       # new pid, no declaration, same label
        self.assertFalse(reuse['admit'], reuse)
        fresh = self.reserve('fresh-label', None, 4 * GIB, 45 * GIB)
        self.assertEqual(reuse['reason'], fresh['reason'])
        self.assertFalse(fresh['admit'])

    def test_a_leftover_file_with_this_pid_but_another_start_token_is_not_this_process(self):
        self.seed()
        gate, _ = self.declare('python-gate', GATE_ARGV, 4 * GIB)
        proc = subprocess.Popen(['/bin/sleep', '300'], stdin=subprocess.DEVNULL)
        self.holders.append(proc)
        self.assertTrue(da.reserve('lbl', 4 * GIB, proc.pid, self.path, lambda: 45 * GIB, now=NOW, declared=gate)['admit'])
        self.assertEqual(da._own_declaration(self.path, 'lbl', proc.pid, lambda pid: 'another start token'), {})
        self.assertEqual(da._own_declaration(self.path, 'lbl', proc.pid + 1, da.process_token), {})
        self.assertEqual(da._own_declaration(self.path, 'lbl', proc.pid, da.process_token)['class'], 'python-gate')

    def test_the_low_tier_lane_cap_applies_only_to_proven_candidates(self):
        self.assertEqual(da.lanes_for('low', False, self.chrome()), da.LOW_TIER_LANES)
        self.assertEqual(da.lanes_for('low', False, {}), 0)
        self.assertEqual(da.lanes_for('low', True, self.chrome()), 0)
        self.assertEqual(da.lanes_for('emergency', False, self.chrome()), 0)

    def test_exactly_the_floor_is_admitted_and_one_byte_less_is_not(self):
        self.seed()
        self.assertTrue(self.reserve('edge', self.chrome(), 2 * GIB, 42 * GIB)['admit'])
        self.path.parent.joinpath('reservations/edge.json').unlink()
        self.assertFalse(self.reserve('edge2', self.chrome(), 2 * GIB, 42 * GIB - 1)['admit'])


class LatchAndEmergency(Base):
    def test_emergency_tier_and_latch_are_unchanged_and_hysteresis_holds(self):
        chrome = self.chrome()
        # Below 20 GiB the latch sets and the class floor cannot help.
        down = self.reserve('e1', chrome, 2 * GIB, 19 * GIB)
        self.assertFalse(down['admit'])
        self.assertTrue(down['latch'])
        # Recovery: latched until 50 GiB, whatever the class floor (40) says.
        for free in (25, 41, 45, 49.9):
            held = self.reserve('e2', chrome, 2 * GIB, int(free * GIB))
            self.assertFalse(held['admit'], free)
            self.assertIn('latched until free space reaches 50 GiB', held['reason'])
        released = self.reserve('e3', chrome, 2 * GIB, 50 * GIB)
        self.assertTrue(released['admit'], released)
        self.assertFalse(released['latch'])

    def test_just_under_the_class_floor_is_refused_without_a_latch(self):
        self.seed()
        result = self.reserve('u', self.chrome(), 2 * GIB, 39 * GIB)
        self.assertFalse(result['admit'])
        self.assertFalse(result['latch'])
        self.assertEqual(result['reason'], 'heavy refused in tier low')

    def test_floor_never_sits_below_the_emergency_tier(self):
        self.assertFalse(da.decide('heavy', 19 * GIB, {}, 19 * GIB)[0])
        self.assertFalse(da.decide('heavy', 30 * GIB, {}, 19 * GIB)[0])
        self.assertFalse(da.decide('heavy', 30 * GIB, {'latch': True}, 25 * GIB)[0])
        self.assertTrue(da.decide('heavy', 30 * GIB, {'latch': False}, 25 * GIB)[0])


class QueueEndToEnd(Base):
    SESSION = '0b1d2e3f-aaaa-bbbb-cccc-1234567890ab'

    def enqueue(self, label, argv, declared, nbytes):
        return da.queue_enqueue(self.path, label=label, tickets=['SPE-109'], repo='coding-agent-environment', worktree=str(self.worktree),
                                harness='claude', session_id=self.SESSION, nbytes=nbytes, argv=argv, now=NOW, declared=declared)

    def claim(self, qid, label, argv, declared, nbytes, free, memory=(True, 'ok')):
        return da.queue_claim(self.path, qid, label, nbytes, argv, str(self.worktree), lambda: free, pid=os.getpid(), now=NOW,
                              memory_fn=lambda: memory, exec_fn=lambda program, args: None, declared=declared)

    def test_enqueue_advance_claim_at_89_gib(self):
        argv = self.chrome_argv()
        declared = self.chrome()
        qid = self.enqueue('cib-30-ab', argv, declared, 2 * GIB)['id']
        advance = da.queue_advance(self.path, lambda: 89 * GIB, now=NOW)
        self.assertEqual(advance['granted'], [qid], advance)
        out = self.claim(qid, 'cib-30-ab', argv, declared, 2 * GIB, 89 * GIB)
        self.assertTrue(out['ok'], out)

    def test_a_universal_head_still_waits_at_89_gib_and_nothing_is_granted(self):
        qid = self.enqueue('cargo', ['cargo', 'test', '-p', 'x'], None, 10 * GIB)['id']
        advance = da.queue_advance(self.path, lambda: 89 * GIB, now=NOW)
        self.assertEqual(advance['granted'], [])
        self.assertIn('no heavy lane at tier low', advance['reason'])

    def test_claim_with_a_different_proof_is_refused_and_keeps_the_grant(self):
        argv = self.chrome_argv()
        qid = self.enqueue('cib-30-ab', argv, self.chrome(), 2 * GIB)['id']
        da.queue_advance(self.path, lambda: 89 * GIB, now=NOW)
        unproven = dict(self.chrome())
        unproven.pop('floor_proof')
        refused = self.claim(qid, 'cib-30-ab', argv, unproven, 2 * GIB, 89 * GIB)
        self.assertFalse(refused['ok'])
        self.assertIn('different disk-floor proof', refused['reason'])
        self.assertTrue(self.claim(qid, 'cib-30-ab', argv, self.chrome(), 2 * GIB, 89 * GIB)['ok'])

    def test_claim_revalidates_the_class_floor_with_the_free_space_at_claim_time(self):
        argv = self.chrome_argv()
        qid = self.enqueue('cib-30-ab', argv, self.chrome(), 2 * GIB)['id']
        da.queue_advance(self.path, lambda: 89 * GIB, now=NOW)
        low = self.claim(qid, 'cib-30-ab', argv, self.chrome(), 2 * GIB, 41 * GIB)   # 41 - 2 < 40
        self.assertFalse(low['ok'])
        self.assertIn('over-capacity', low['reason'])
        self.assertTrue(low['reason'].endswith('floor 40 GiB'))

    def test_claim_still_obeys_the_memory_gate_with_ample_disk(self):
        argv = self.chrome_argv()
        qid = self.enqueue('cib-30-ab', argv, self.chrome(), 2 * GIB)['id']
        da.queue_advance(self.path, lambda: 89 * GIB, now=NOW)
        refused = self.claim(qid, 'cib-30-ab', argv, self.chrome(), 2 * GIB, 89 * GIB, memory=(False, 'swap nearly full and cannot grow'))
        self.assertFalse(refused['ok'])
        self.assertIn('memory-gate', refused['reason'])

    def test_a_queued_entry_with_a_forged_proof_on_an_unprofiled_host_waits(self):
        argv = self.chrome_argv()
        qid = self.enqueue('cib-30-ab', argv, self.chrome(), 2 * GIB)['id']
        self.use(M3)
        advance = da.queue_advance(self.path, lambda: 89 * GIB, now=NOW)
        self.assertEqual(advance['granted'], [])
        self.assertEqual(da.queue_status(self.path, now=NOW)['entries'][0]['id'], qid)


class CheckCommand(Base):
    def run_check(self, *argv, free=89):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = da.main(['check', '--weight', 'heavy', *argv], free_fn=lambda: free * GIB, state_path=self.path)
        return rc, out.getvalue()

    def test_check_with_a_proven_class_admits_at_89_gib(self):
        rc, text = self.run_check('--class', 'chrome-bench-isolated', '--', *self.chrome_argv())
        self.assertEqual(rc, 0, text)
        self.assertIn('under its 40 GiB class floor', text)

    def test_check_without_a_class_or_with_a_bad_proof_refuses(self):
        self.assertEqual(self.run_check()[0], da.REFUSED_EXIT)
        self.assertEqual(self.run_check('--class', 'chrome-bench-isolated', '--', 'node', '/etc/hosts')[0], da.REFUSED_EXIT)
        self.assertEqual(self.run_check('--class', 'chrome-bench-isolated')[0], da.REFUSED_EXIT)
        self.assertEqual(self.run_check('--', 'node', 'x')[0], da.REFUSED_EXIT)
        self.assertEqual(self.run_check('--class', 'python-gate', '--', 'cargo', 'test')[0], da.REFUSED_EXIT)   # keeps 100 GiB

    def test_check_on_an_unprofiled_host_is_the_old_answer(self):
        self.use(M3)
        rc, text = self.run_check('--class', 'chrome-bench-isolated', '--', *self.chrome_argv())
        self.assertEqual(rc, da.REFUSED_EXIT)
        self.assertEqual(text, 'heavy refused in tier low; tier=low free=89.0 GiB bytes=%d\n' % (89 * GIB))


class MemoryGateStillHolds(Base):
    def test_swap_nearly_full_and_unable_to_grow_still_refuses_with_a_satisfied_class_floor(self):
        import importlib.util
        mt = importlib.util.spec_from_file_location('mt', ROOT / 'tests/test-memory-admission.py')
        tests = importlib.util.module_from_spec(mt)
        mt.loader.exec_module(tests)
        swap = {'total': 7 * GIB, 'used': int(6.8 * GIB), 'free': int(0.2 * GIB)}
        m = tests.metrics(swap=swap, disk=60 * GIB)    # 60 GiB free: the chrome floor (40) is met, swap still cannot be trusted to grow
        self.assertTrue(ma.swap_cannot_grow(m))
        verdict, _ = ma.decide('heavy', m, None, 1000.0)
        self.assertFalse(verdict['admit'], verdict)
        self.assertEqual(ma.SWAP_GROWTH_DISK_FLOOR, 100 * GIB)

    def test_memory_pressure_still_refuses_with_ample_disk(self):
        import importlib.util
        mt = importlib.util.spec_from_file_location('mt2', ROOT / 'tests/test-memory-admission.py')
        tests = importlib.util.module_from_spec(mt)
        mt.loader.exec_module(tests)
        m = tests.metrics(level=4, disk=400 * GIB)
        verdict, _ = ma.decide('heavy', m, None, 1000.0)
        self.assertFalse(verdict['admit'], verdict)

    def test_the_memory_gate_forwards_the_class_and_job_to_the_disk_gate_only(self):
        seen = []

        def run(cmd, **kw):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout='heavy admitted in tier low under its 40 GiB class floor\n', stderr='')

        ok, _ = ma.disk_gate('heavy', run, job=['--class', 'chrome-bench-isolated', '--', 'node', '/x.mjs'])
        self.assertTrue(ok)
        self.assertEqual(seen[0][2:], ['check', '--weight', 'heavy', '--class', 'chrome-bench-isolated', '--', 'node', '/x.mjs'])
        seen.clear()
        ma.disk_gate('heavy', run)
        self.assertEqual(seen[0][2:], ['check', '--weight', 'heavy'])

    def test_memory_gate_cli_refuses_a_class_without_a_command(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = ma.main(['check', '--weight', 'heavy', '--class', 'chrome-bench-isolated'], {"sample": lambda: None})
        self.assertEqual(rc, ma.REFUSE_RC)

CIB_PIN = '8eedef5faaf8d14fd14587a58c69162197c4d3dbc9e74e49df9a90feee14eb85'
CIB_LAUNCHER = '/Users/bryantliu/lightning-dust-mite/cbx-CIB-30-ab/tools/chrome-e2e/storeQuotaRun.mjs'
CIB_ARGV = ['node', CIB_LAUNCHER, '--arm', 'all', '--out', '/tmp/cib-30-out.json']
CIB_42_PINS = {
    'phaseBoundaryRun.mjs': 'f4722e3ba72c5602cc140a8fb19046e9997618b365aebab70cf41ddb9a3cc439',
    'productPathRun.mjs': '099c4d7c0dcedc884624991854558c02d4b1001d07d38146c0fa919a8832520c',
    'recoveryKillRun.mjs': 'c311460b2bd5cfbe175728c8ca93ca5150242c78c17e0000223c2582de41c90d',
}


class ShippedCibLauncherPin(Base):
    """The launcher pin shipped in FLOOR_PROFILES, exercised with the real table; the launcher's bytes are simulated, never read."""

    def setUp(self):
        super().setUp()
        self.profiles[INTEL]['launchers'] = copy.deepcopy(SHIPPED_LAUNCHERS)
        da.reset_floor_profile()
        real = da._file_sha256
        self.served = {CIB_LAUNCHER: CIB_PIN}
        patch = unittest.mock.patch.object(da, '_file_sha256', lambda path: self.served[path] if path in self.served else real(path))
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_shipped_pins_are_exactly_the_cib_30_launcher_and_the_three_cib_42_producers(self):
        self.assertEqual(sorted(SHIPPED_LAUNCHERS['chrome-bench-isolated']), sorted([CIB_PIN] + list(CIB_42_PINS.values())))

    def test_each_cib_42_producer_is_proven_and_admitted_at_78_gib(self):
        for name, pin in CIB_42_PINS.items():
            launcher = '/work/cbx/tools/chrome-e2e/%s' % name
            self.served[launcher] = pin
            argv = ['node', launcher, '--out', '/tmp/cib-42-out.json']
            fields, error = self.declare('chrome-bench-isolated', argv, 2 * GIB)
            self.assertIsNone(error, name)
            self.assertEqual(fields['floor_proof'], 'chrome-bench-isolated', name)
            self.assertEqual(da.record_floor(fields), 40 * GIB, name)
            if name == 'phaseBoundaryRun.mjs':   # the low tier offers ONE lane, so only the first reservation is made
                self.assertTrue(self.reserve('cib-42-' + name[:6], fields, 2 * GIB, 78 * GIB)['admit'], name)

    def test_a_cib_42_producer_with_one_changed_byte_is_refused(self):
        for name in CIB_42_PINS:
            launcher = '/work/cbx/tools/chrome-e2e/%s' % name
            self.served[launcher] = '0' * 64
            fields, error = self.declare('chrome-bench-isolated', ['node', launcher], 2 * GIB)
            self.assertIsNone(fields, name)
            self.assertIn('not pinned', error, name)

    def test_pinned_launcher_with_matching_hash_is_proven_and_admitted_at_89_gib(self):
        fields, error = self.declare('chrome-bench-isolated', CIB_ARGV, 2 * GIB)
        self.assertIsNone(error)
        self.assertEqual(fields['floor_proof'], 'chrome-bench-isolated')
        self.assertEqual(da.record_floor(fields), 40 * GIB)
        self.assertTrue(self.reserve('cib-30', fields, 2 * GIB, 89 * GIB)['admit'])

    def test_env_assignments_do_not_matter_only_the_argv_is_proven(self):
        # CHROME_BIN is set by the caller's environment, not by argv; the proof never sees it.
        with unittest.mock.patch.dict(os.environ, {'CHROME_BIN': '/nonexistent/chrome'}):
            fields, error = self.declare('chrome-bench-isolated', CIB_ARGV, 2 * GIB)
        self.assertIsNone(error)
        self.assertEqual(fields['floor_proof'], 'chrome-bench-isolated')

    def test_a_modified_launcher_is_refused(self):
        self.served[CIB_LAUNCHER] = '0' * 64
        fields, error = self.declare('chrome-bench-isolated', CIB_ARGV, 2 * GIB)
        self.assertIsNone(fields)
        self.assertIn('not pinned', error)

    def test_another_path_or_interpreter_is_refused(self):
        other = CIB_LAUNCHER.replace('storeQuotaRun', 'other')
        self.served[other] = '1' * 64
        for argv in (['node', other, '--arm', 'all'], ['bash', CIB_LAUNCHER], ['sh', CIB_LAUNCHER], ['ruby', CIB_LAUNCHER],
                     ['/usr/bin/env', 'node', CIB_LAUNCHER], ['node', 'tools/chrome-e2e/storeQuotaRun.mjs']):
            with self.subTest(argv=argv):
                fields, error = self.declare('chrome-bench-isolated', argv, 2 * GIB)
                self.assertIsNone(fields)
                self.assertIn('invalid-request: class chrome-bench-isolated', error)

    def test_a_symlink_to_a_pinned_file_is_refused(self):
        self.profiles[INTEL]['launchers']['chrome-bench-isolated'][self.digest] = 'test-launcher'
        link = self.launcher.parent / 'link.mjs'
        link.symlink_to(self.launcher)
        fields, error = self.declare('chrome-bench-isolated', ['node', str(link)], 2 * GIB)
        self.assertIsNone(fields)
        self.assertIn('cannot be read', error)
        self.assertIsNone(self.declare('chrome-bench-isolated', ['node', str(self.launcher)], 2 * GIB)[1])

    def test_the_m3_and_an_unknown_host_stay_at_100_gib(self):
        for identity in (M3, SAME_UUID_OTHER_ARCH, None):
            with self.subTest(identity=identity):
                self.use(identity)
                fields, error = self.declare('chrome-bench-isolated', CIB_ARGV, 2 * GIB)
                self.assertNotIn('floor_proof', fields or {})
                self.assertEqual(da.record_floor(fields or {}), da.HEAVY_FLOOR)
                self.assertFalse(self.reserve('cib-30-%s' % (identity or ('none',))[0][:4], fields, 2 * GIB, 89 * GIB)['admit'])


if __name__ == '__main__':
    unittest.main()
