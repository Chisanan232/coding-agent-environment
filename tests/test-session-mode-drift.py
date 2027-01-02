#!/usr/bin/env python3
"""SPE-614: the permission-mode drift detector is read-only and flags a session that fell below its known-good mode.

Shapes come from the 2027-01-02 incident: seven sessions recorded bypassPermissions, then default at the first prompt after a host
managed-settings file (permissions.disableBypassPermissionsMode) was installed for a few seconds. Every test uses a private temporary
transcript tree, state file and managed-file path; the owner's sessions and settings are never read."""
from contextlib import redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
from pathlib import Path
import json
import os
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
_spec = spec_from_file_location('session_mode_drift', ROOT / 'scripts/session-mode-drift.py')
smd = module_from_spec(_spec)
sys.modules[_spec.name] = smd
_spec.loader.exec_module(smd)

MANAGED = {'allowManagedHooksOnly': True, 'permissionMode': 'plan',
           'permissions': {'defaultMode': 'plan', 'disableBypassPermissionsMode': 'disable', 'allow': ['Bash(secret-shaped-rule:*)']}}


def record(mode, ts=None, kind='user'):
    rec = {'type': kind, 'permissionMode': mode, 'message': {'content': 'do not print this text'}}
    if ts:
        rec['timestamp'] = ts
    return json.dumps(rec)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'projects'
        self.state = Path(self.tmp.name) / 'state' / 'known-good.json'
        self.managed = Path(self.tmp.name) / 'managed-settings.json'
        self.root.mkdir()

    def session(self, proj, sid, lines):
        d = self.root / proj
        d.mkdir(exist_ok=True)
        f = d / f'{sid}.jsonl'
        f.write_text('\n'.join(lines) + '\n')
        return f

    def run_cli(self, *argv):
        out = StringIO()
        os.environ['CLAUDE_PROJECTS_DIR'] = str(self.root)
        self.addCleanup(os.environ.pop, 'CLAUDE_PROJECTS_DIR', None)
        with redirect_stdout(out):
            code = smd.main(['--state', str(self.state), '--managed-path', str(self.managed), *argv])
        return code, out.getvalue()

    def rows(self):
        return {r['session']: r for r in smd.evaluate(self.root, smd.load_state(self.state), 12, time.time())}


class Drift(Base):
    def test_bypass_then_default_is_drift_with_first_low_timestamp(self):
        self.session('p', 'aaaaaaaa-1', [record('bypassPermissions', '2027-01-02T04:30:00Z'), record('default', '2027-01-02T04:34:34Z'),
                                         record('default', '2027-01-02T04:50:00Z')])
        row = self.rows()['aaaaaaaa-1']
        self.assertTrue(row['drift'])
        self.assertEqual((row['current'], row['known_good']), ('default', 'bypassPermissions'))
        self.assertEqual(row['first_seen_low_at'], '2027-01-02T04:34:34Z')

    def test_steady_auto_and_a_raise_are_not_drift(self):
        self.session('p', 'bbbbbbbb-1', [record('auto', '2027-01-02T01:00:00Z'), record('auto', '2027-01-02T02:00:00Z')])
        self.session('p', 'cccccccc-1', [record('default', '2027-01-02T01:00:00Z'), record('bypassPermissions', '2027-01-02T02:00:00Z')])
        rows = self.rows()
        self.assertFalse(rows['bbbbbbbb-1']['drift'])
        self.assertFalse(rows['cccccccc-1']['drift'])

    def test_permission_mode_records_without_timestamp_count(self):
        self.session('p', 'dddddddd-1', [record('bypassPermissions', kind='permission-mode'), record('default', kind='permission-mode')])
        self.assertTrue(self.rows()['dddddddd-1']['drift'])

    def test_corrupt_lines_and_unknown_modes_are_ignored(self):
        self.session('p', 'eeeeeeee-1', ['{"permissionMode": "bypassPermissions" broken', record('bogusMode'), record('auto')])
        self.assertFalse(self.rows()['eeeeeeee-1']['drift'])

    def test_stale_transcripts_are_not_scanned(self):
        f = self.session('p', 'ffffffff-1', [record('bypassPermissions'), record('default')])
        old = time.time() - 40 * 3600
        os.utime(f, (old, old))
        self.assertNotIn('ffffffff-1', self.rows())


class KnownGood(Base):
    def test_ack_accepts_a_deliberate_downgrade_and_record_only_raises(self):
        self.session('p', 'aaaaaaaa-1', [record('bypassPermissions'), record('auto')])
        self.assertEqual(self.run_cli('scan')[0], 1)
        self.assertEqual(self.run_cli('ack', 'aaaaaaaa')[0], 0)
        self.assertEqual(self.run_cli('scan')[0], 0)
        self.session('p', 'bbbbbbbb-1', [record('bypassPermissions')])
        self.run_cli('record')
        self.session('p', 'bbbbbbbb-1', [record('bypassPermissions'), record('default')])
        self.run_cli('record')
        self.assertEqual(smd.load_state(self.state)['bbbbbbbb-1']['known_good'], 'bypassPermissions')
        self.assertTrue(self.rows()['bbbbbbbb-1']['drift'])

    def test_ack_needs_exactly_one_session(self):
        self.session('p', 'aaaaaaaa-1', [record('auto')])
        self.session('q', 'aaaaaaaa-2', [record('auto')])
        self.assertEqual(self.run_cli('ack', 'aaaaaaaa')[0], 2)
        self.assertEqual(self.run_cli('ack', 'zzzz')[0], 2)


class ManagedPolicy(Base):
    def test_managed_file_that_disables_bypass_fails_the_scan_even_without_drift(self):
        self.session('p', 'aaaaaaaa-1', [record('auto')])
        self.managed.write_text(json.dumps(MANAGED))
        code, out = self.run_cli('scan', '--json')
        self.assertEqual(code, 1)
        doc = json.loads(out)
        self.assertTrue(doc['managed_blocks_bypass'])
        self.assertEqual(doc['managed']['defaultMode'], 'plan')

    def test_managed_rules_and_message_text_never_reach_the_output(self):
        self.session('p', 'aaaaaaaa-1', [record('bypassPermissions'), record('default')])
        self.managed.write_text(json.dumps(MANAGED))
        for argv in (('scan',), ('scan', '--json')):
            out = self.run_cli(*argv)[1]
            self.assertNotIn('secret-shaped-rule', out)
            self.assertNotIn('do not print this text', out)

    def test_absent_managed_file_and_no_drift_exit_zero(self):
        self.session('p', 'aaaaaaaa-1', [record('auto')])
        code, out = self.run_cli('scan')
        self.assertEqual(code, 0)
        self.assertIn('managed-settings absent', out)


class ReadOnly(Base):
    def test_scan_changes_no_file_and_creates_no_state(self):
        f = self.session('p', 'aaaaaaaa-1', [record('bypassPermissions'), record('default')])
        self.managed.write_text(json.dumps(MANAGED))
        before = (f.read_bytes(), self.managed.read_bytes())
        self.run_cli('scan')
        self.run_cli('scan', '--json')
        self.assertEqual((f.read_bytes(), self.managed.read_bytes()), before)
        self.assertFalse(self.state.exists())

    def test_guidance_sends_no_keys_and_names_the_owner_action(self):
        self.session('p', 'aaaaaaaa-1', [record('bypassPermissions'), record('default')])
        out = self.run_cli('scan')[1]
        self.assertIn('Shift+Tab', out)
        self.assertIn('No keys are sent', out)


class ReviewFindings(Base):
    def test_a_long_stay_in_default_does_not_hide_the_earlier_drop(self):
        self.session('p', 'aaaaaaaa-1', [record('bypassPermissions')] + [record('default')] * 60)
        self.assertTrue(self.rows()['aaaaaaaa-1']['drift'])

    def test_plan_mode_is_a_deliberate_mode_not_drift(self):
        self.session('p', 'aaaaaaaa-1', [record('bypassPermissions'), record('plan')])
        self.assertFalse(self.rows()['aaaaaaaa-1']['drift'])

    def test_missing_transcript_directory_is_an_input_error(self):
        os.environ['CLAUDE_PROJECTS_DIR'] = str(self.root / 'nope')
        self.addCleanup(os.environ.pop, 'CLAUDE_PROJECTS_DIR', None)
        self.assertEqual(smd.main(['--state', str(self.state), 'scan']), 2)

    def test_corrupt_state_is_an_error_and_is_never_overwritten(self):
        self.session('p', 'aaaaaaaa-1', [record('auto')])
        self.state.parent.mkdir(parents=True)
        self.state.write_text('{not json')
        self.assertEqual(self.run_cli('scan')[0], 2)
        self.assertEqual(self.run_cli('record')[0], 2)
        self.assertEqual(self.state.read_text(), '{not json')
        self.state.write_text(json.dumps({'aaaaaaaa-1': {'known_good': 'not-a-mode'}}))
        self.assertEqual(self.run_cli('scan')[0], 2)

    def test_managed_file_that_is_not_an_object_is_an_input_error(self):
        self.session('p', 'aaaaaaaa-1', [record('auto')])
        self.managed.write_text('[1, 2]')
        self.assertEqual(self.run_cli('scan')[0], 2)

    def test_managed_values_outside_the_known_modes_are_not_printed(self):
        self.session('p', 'aaaaaaaa-1', [record('auto')])
        self.managed.write_text(json.dumps({'permissionMode': {'leak': 'value-one'},
                                            'permissions': {'defaultMode': 'value-two', 'disableBypassPermissionsMode': 'value-three'}}))
        code, out = self.run_cli('scan', '--json')
        self.assertEqual(code, 0)
        for text in ('value-one', 'value-two', 'value-three'):
            self.assertNotIn(text, out)

    def test_only_utc_iso_timestamps_reach_the_output(self):
        self.session('p', 'aaaaaaaa-1', [record('bypassPermissions', 'not a time'), record('default', '2027-01-02T04:34:34.081Z')])
        row = self.rows()['aaaaaaaa-1']
        self.assertEqual(row['last_observed_at'], '2027-01-02T04:34:34.081Z')
        self.assertIsNone(smd.stamp('x' * 20))

    def test_a_recorded_mode_never_hides_a_higher_mode_seen_later(self):
        self.session('p', 'aaaaaaaa-1', [record('default')])
        self.run_cli('record')
        self.session('p', 'aaaaaaaa-1', [record('default'), record('bypassPermissions'), record('default')])
        self.assertTrue(self.rows()['aaaaaaaa-1']['drift'])

    def test_unreadable_inputs_exit_two_not_one(self):
        f = self.session('p', 'aaaaaaaa-1', [record('auto')])
        f.chmod(0)
        self.addCleanup(f.chmod, 0o600)
        if os.access(f, os.R_OK):
            self.skipTest('running as a user that can read mode 000 files')
        self.assertEqual(self.run_cli('scan')[0], 2)
        f.chmod(0o600)
        self.state.parent.mkdir(parents=True)
        self.state.write_bytes(b'\xff\xfe')
        self.assertEqual(self.run_cli('scan')[0], 2)

    def test_ack_refuses_an_empty_prefix(self):
        self.session('p', 'aaaaaaaa-1', [record('auto')])
        self.assertEqual(self.run_cli('ack', '')[0], 2)


if __name__ == '__main__':
    unittest.main()
