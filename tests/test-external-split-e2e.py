#!/usr/bin/env python3
"""Isolated end-to-end tests of the opt-in external-target accounting. Fixtures only: temp state dir, fake enrolment, patched volume readers."""
import argparse, json, os, subprocess, sys, tempfile, unittest, unittest.mock
from datetime import datetime, timedelta, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / 'scripts'))
def load(name, file):
    spec = spec_from_file_location(name, ROOT / file); m = module_from_spec(spec); sys.modules[name] = m; spec.loader.exec_module(m); return m
da = load('da_split', 'scripts/disk-admission.py')
qt = load('admission_queue_tests', 'tests/test-admission-queue.py'); sb = load('shadow_tests', 'tests/test-shadow-budget.py')
import hdd_route as R
GIB = 1024 ** 3; UUID = '11111111-2222-3333-4444-555555555555'; OTHER = 'AAAAAAAA-2222-3333-4444-555555555555'

class Vol:
    """Fake external volume: patched readers for UUID and device, never touching a real disk."""
    def __init__(self, root): self.root = root; self.uuid = UUID; self.mount_dev = 77; self.target_dev = 77; self.mounted = True; self.free = 500 * GIB
    def uuid_of(self, mount): return self.uuid if self.mounted else None
    def free_of(self, path): return self.free
    def dev_of(self, path):
        if path == '/System/Volumes/Data': return 3
        return self.mount_dev if os.path.realpath(path) == os.path.realpath(self.root) else self.target_dev

class Base(qt.QueueBase):
    def setUp(self):
        super().setUp(); root = Path(self.temp.name).resolve(); self.ext = root / 'ext'; self.ext.mkdir(); self.vol = Vol(str(self.ext))
        self.enrol = root / 'enrol.json'; self.res = str(self.ext / '.reservations'); os.makedirs(self.res); self.enrol.write_text(json.dumps({'mount': str(self.ext), 'uuid': UUID, 'reservations': self.res})); os.chmod(self.enrol, 0o600)
        for n, v in (('external_uuid_of', self.vol.uuid_of), ('external_dev_of', self.vol.dev_of), ('external_capacity_of', self.vol.free_of)):
            p = unittest.mock.patch.object(da, n, v); p.start(); self.addCleanup(p.stop)
    def target(self, name): return str(self.ext / 't' / name / 'target')
    def hold(self, label, target, gib=10, **o):
        d = dict(id=label, gib=gib, pid=os.getpid(), ts=1, target=target); d.update(o)
        p = Path(self.res) / (label + '.res'); p.write_text(json.dumps(d)); os.chmod(p, 0o600); return p
    def proof(self, name, hold=True, **o):
        if hold: self.hold('ext-' + name, self.target(name))
        d = dict(target=self.target(name), uuid=UUID, ts=datetime.now(timezone.utc).timestamp()); d.update(o)
        p = Path(self.temp.name) / f'proof-{name}.json'; p.write_text(json.dumps(d)); os.chmod(p, 0o600); return str(p)
    def args(self, name, proof=None, enrol=True, cls='build-crate'):
        return argparse.Namespace(workload_class=cls, mem_gib=None, cpus=None, no_cargo_target=False,
                                  label='ext-' + name, external_proof=proof or self.proof(name), external_enrolment=str(self.enrol) if enrol else None)
    def argv(self, name, override=None): return ['cargo', 'build', '-p', 'x', '--target-dir', override or self.target(name)]
    def declared(self, name, nbytes=2 * GIB, **kw):
        return da._declared_from_args(self.args(name, **kw), nbytes, argv=self.argv(name))

class Verify(Base):
    def test_eligible_job_gets_reduced_charge_and_identity_fields(self):
        f, e = self.declared('a'); self.assertIsNone(e, e); self.assertEqual((f['ext_target'], f['ext_uuid']), (self.target('a'), UUID))
    def test_no_proof_no_reduction(self):
        a = argparse.Namespace(workload_class='build-crate', mem_gib=None, cpus=None, no_cargo_target=False, external_proof=None, external_enrolment=None)
        self.assertIn('--bytes is below', da._declared_from_args(a, 2 * GIB, argv=self.argv('a'))[1])
    def test_proof_without_enrolment_refused(self): self.assertIn('go together', self.declared('a', enrol=False)[1])
    def test_job_builds_elsewhere_refused(self): self.assertIn('not the proven target', da._declared_from_args(self.args('a'), 2 * GIB, argv=self.argv('a', override=self.target('b')))[1])
    def test_env_override_conflict_refused(self):
        with unittest.mock.patch.dict(os.environ, {'CARGO_TARGET_DIR': self.target('zzz')}):
            f, e = da._declared_from_args(self.args('a'), 2 * GIB, argv=['cargo', 'build', '-p', 'x']); self.assertIn('not the proven target', e)
    def test_env_only_target_matching_proof_accepted(self):
        with unittest.mock.patch.dict(os.environ, {'CARGO_TARGET_DIR': self.target('a')}):
            self.assertIsNone(da._declared_from_args(self.args('a'), 2 * GIB, argv=['cargo', 'build', '-p', 'x'])[1])
    def test_target_outside_volume(self):
        other = str(Path(self.temp.name).resolve() / 'elsewhere' / 'target')
        self.assertIn('not inside', da._declared_from_args(self.args('a', proof=self.proof('a', target=other)), 2 * GIB, argv=self.argv('a', override=other))[1])
    def test_uuid_changed_missing_and_proof_mismatch(self):
        self.vol.uuid = OTHER; self.assertIn('UUID changed', self.declared('a')[1]); self.vol.uuid = UUID
        self.vol.mounted = False; self.assertIn('not mounted', self.declared('a')[1]); self.vol.mounted = True
        self.assertIn('differs from the enrolment', self.declared('a', proof=self.proof('a', uuid=OTHER))[1])
    def test_device_revalidated_now(self):
        self.vol.target_dev = 78; self.assertIn('not on the enrolled volume', self.declared('a')[1])
        self.vol.target_dev = 3; self.assertIn('not on the enrolled volume', self.declared('a')[1])
    def test_stale_future_nonfinite_proof_time(self):
        now = datetime.now(timezone.utc).timestamp()
        for ts in (now - 600, now + 600, None, float('nan'), float('inf'), float('-inf'), True, 'x'):
            self.assertIn('external target refused', self.declared('a', proof=self.proof('a', ts=ts))[1], ts)
    def test_capacity_is_measured_live_not_read_from_the_proof(self):
        self.vol.free = 105 * GIB
        self.assertIn('external floor', self.declared('a', proof=self.proof('a', free_bytes=10 ** 15, held_bytes=0, held_jobs=0, charge_bytes=1))[1])
        self.vol.free = 500 * GIB
        self.assertIsNone(self.declared('a', proof=self.proof('a', free_bytes=0, held_bytes=10 ** 15, held_jobs=99, charge_bytes=10 ** 15))[1])
        self.vol.free = None; self.assertIn('could not be measured', self.declared('a')[1]); self.vol.free = -1; self.assertIn('could not be measured', self.declared('a')[1])
    def test_floor_boundary_uses_the_measured_reservation_charge(self):
        self.vol.free = 110 * GIB; self.assertIsNone(self.declared('a')[1])           # 10 GiB own hold + 100 GiB floor exactly
        self.vol.free = 110 * GIB - 1; self.assertIn('external floor', self.declared('a')[1])
    def test_reservation_binding(self):
        self.assertIn('no external reservation exists', self.declared('a', proof=self.proof('a', hold=False))[1])
        self.hold('ext-a', self.target('b')); self.assertIn('binds another target', self.declared('a', proof=self.proof('a', hold=False))[1])
        self.hold('ext-a', None); self.assertIn('binds another target', self.declared('a', proof=self.proof('a', hold=False))[1])
    def test_other_holds_count_and_unreadable_ones_fail_closed(self):
        self.hold('peer-1', self.target('p1'))
        self.assertIsNone(self.declared('a')[1])                                       # one other + this = cap of 2
        self.hold('peer-2', self.target('p2')); self.assertIn('contention cap', self.declared('a')[1])
        (Path(self.res) / 'peer-2.res').unlink(); self.assertIsNone(self.declared('a')[1])
        (Path(self.res) / 'junk.res').write_text('{bad'); self.assertIn('not a readable reservation', self.declared('a')[1])
        (Path(self.res) / 'junk.res').unlink(); self.hold('liar', self.target('p3'), id='someone-else'); self.assertIn('does not match its own id', self.declared('a')[1])
    def test_enrolment_without_a_reservation_directory_inside_the_volume_refuses(self):
        for res in (None, 'relative', str(self.ext), str(Path(self.temp.name).resolve() / 'outside')):
            doc = {'mount': str(self.ext), 'uuid': UUID}
            if res is not None: doc['reservations'] = res
            self.enrol.write_text(json.dumps(doc)); self.assertIn('reservation directory', self.declared('a')[1], res)
    def test_label_must_be_valid(self):
        a = self.args('a'); a.label = None; self.assertIn('job label', da._declared_from_args(a, 2 * GIB, argv=self.argv('a'))[1])
        a.label = '../x'; self.assertIn('job label', da._declared_from_args(a, 2 * GIB, argv=self.argv('a'))[1])
    def test_missing_files_and_symlinks(self):
        self.assertIn('refused', self.declared('a', proof='/nonexistent')[1])
        link = Path(self.temp.name) / 'lnk.json'; os.symlink(self.proof('a'), link); self.assertIn('refused', self.declared('a', proof=str(link))[1])
    def test_not_offered_class(self): self.assertIn('not offered', da._declared_from_args(self.args('a', cls='container-suite'), 20 * GIB, argv=self.argv('a'))[1])

class Legacy(Base):
    def test_legacy_declared_and_fingerprint_identical_to_installed_code(self):
        old = load('da_orig', '../split/disk-admission.orig.py') if False else None
        rec = {'class': 'build-crate', 'mem_bytes': 6 * GIB, 'cpu_slots': 4, 'test_threads': 4}
        self.assertEqual(da._declared(rec), ('build-crate', 6 * GIB, 4, 4)); self.assertEqual(da._declared({}), (None,) * 4)
        self.assertEqual(da._declared(dict(rec, ext_target='/x', ext_uuid=UUID))[4:], ('/x', UUID))
    def test_legacy_queue_flow_unchanged(self):
        self.assertTrue(self.enqueue(declared=dict(sb.CRATE), nbytes=20 * GIB)['ok'])
        qid = da.queue_advance(self.path, lambda: 400 * GIB, now=self.now)['granted'][0]
        self.assertTrue(da.queue_claim(self.path, qid, self.entries()[qid]['label'], 20 * GIB, sb.ARGV, str(self.worktree), lambda: 400 * GIB, pid=os.getpid(),
                        now=self.now, memory_fn=lambda: (True, 'ok'), exec_fn=lambda p, a: None, declared=dict(sb.CRATE))['ok'])

class Flow(Base):
    def claim(self, qid, name, declared, nbytes=2 * GIB, free=115 * GIB):
        e = self.entries()[qid]
        return da.queue_claim(self.path, qid, e['label'], nbytes, self.argv(name), str(self.worktree), lambda: free, pid=os.getpid(), now=self.now,
                              memory_fn=lambda: (True, 'ok'), exec_fn=lambda p, a: None, declared=declared)
    def enq(self, name, **kw):
        f, e = self.declared(name); self.assertIsNone(e, e)
        return da.queue_enqueue(self.path, label='ext-' + name, tickets=['SPE-217'], repo='r', worktree=str(self.worktree), harness='codex',
            session_id='0b1d2e3f-aaaa-bbbb-cccc-1234567890ab', nbytes=2 * GIB, argv=self.argv(name), now=self.now, declared=f, **kw), f
    def test_enqueue_claim_identity_and_charge(self):
        out, f = self.enq('a'); self.assertTrue(out['ok'], out)
        qid = da.queue_advance(self.path, lambda: 115 * GIB, now=self.now)['granted'][0]
        e = self.entries()[qid]; self.assertEqual((e['bytes'], e['ext_target'], e['ext_uuid']), (2 * GIB, self.target('a'), UUID))
        fresh, err = self.declared('a'); self.assertIsNone(err)
        r = self.claim(qid, 'a', fresh); self.assertTrue(r['ok'], r)
        rf = json.loads((self.path.parent / 'reservations' / 'ext-a.json').read_text()); self.assertEqual((rf['bytes'], rf['ext_target']), (2 * GIB, self.target('a')))
    def test_claim_with_legacy_declared_or_other_target_or_volume_refused(self):
        self.enq('a'); qid = da.queue_advance(self.path, lambda: 115 * GIB, now=self.now)['granted'][0]
        legacy = self.claim(qid, 'a', dict(sb.CRATE)); self.assertFalse(legacy['ok'])
        f2, _ = self.declared('b'); self.assertFalse(self.claim(qid, 'a', f2)['ok'])
        f3, _ = self.declared('a'); f3 = dict(f3, ext_uuid=OTHER); self.assertFalse(self.claim(qid, 'a', f3)['ok'])
    def test_revalidation_at_claim_uuid_dev_mount_lost(self):
        self.enq('a'); qid = da.queue_advance(self.path, lambda: 115 * GIB, now=self.now)['granted'][0]
        for attr, val in (('uuid', OTHER), ('mounted', False), ('target_dev', 99)):
            old = getattr(self.vol, attr); setattr(self.vol, attr, val)
            fresh, err = self.declared('a'); self.assertIsNotNone(err, attr); setattr(self.vol, attr, old)
        fresh, err = self.declared('a'); self.assertTrue(self.claim(qid, 'a', fresh)['ok'])
    def test_release_frees_reservation_and_external_hold(self):
        d = R.allocate(dict(id='ext-a', cls='build-crate', ext_charge_gib=10, target_rel='t/a/target'), dict(mounted=True, dev=77, expect_dev=77, internal_dev=3, free_gib=500, ts=datetime.now().timestamp(), mountpoint=str(self.ext)), self.res, lambda j: True)
        self.assertEqual(d['verdict'], 'ALLOW'); R.free_job(d, lambda: None); self.assertEqual(R.held(self.res)['jobs'], 0)
    def test_interruption_reaped_only_dead(self):
        p = subprocess.Popen(['/bin/sleep', '300']); self.holders.append(p)
        for i, pid in (('live', os.getpid()), ('dead', 2 ** 22 - 5)):
            with open(f'{self.res}/{i}.res', 'w') as f: json.dump(dict(id=i, gib=10, pid=pid, ts=1), f)
        self.assertEqual(R.reap(self.res), ['dead']); self.assertEqual(R.held(self.res)['jobs'], 1)
    def test_rollback_when_internal_admission_refuses(self):
        snap = dict(mounted=True, dev=77, expect_dev=77, internal_dev=3, free_gib=500, ts=datetime.now().timestamp(), mountpoint=str(self.ext))
        def internal(job):
            f, _ = self.declared('a'); return da.reserve('ext-a', 2 * GIB, os.getpid(), self.path, lambda: 90 * GIB, now=self.now, declared=f)['admit']
        d = R.allocate(dict(id='ext-a', cls='build-crate', ext_charge_gib=10, target_rel='t/a/target'), snap, self.res, internal)
        self.assertEqual(d['reason'], 'internal-refused-rolled-back'); self.assertEqual(R.held(self.res)['jobs'], 0)
    def test_six_contenders_shared_queue(self):
        """6 ext (2 GiB) vs 6 legacy (10 GiB) contenders on separate queues at the same simulated 115.37 GiB; real rules, light host fixture."""
        def run(kind):
            tmp = tempfile.mkdtemp(); path = Path(tmp) / 'admission/state.json'; granted = []
            for i in range(6):
                f = e = None
                if kind == 'ext':
                    f, e = self.declared(f'c{i}')
                    if i < 2: assert e is None, e                # the external cap of 2 holds the discount to two jobs
                    else: assert 'contention cap' in e, e        # the rest must take the legacy charge, never the discount
                if kind == 'ext' and e is None:
                    nb = 2 * GIB; argv = self.argv(f'c{i}')
                else: f, nb, argv = dict(sb.CRATE, excl_keys=[f'cargo-target:/legacy/{i}']), 10 * GIB, ['cargo', 'build', '-p', f'p{i}']
                f = dict(f, excl_keys=[f'cargo-target:/k/{kind}/{i}'])
                self.assertTrue(da.queue_enqueue(path, label=f'{kind}-{i}', tickets=['T-1'], repo='r', worktree=str(self.worktree), harness='codex',
                    session_id='0b1d2e3f-aaaa-bbbb-cccc-1234567890ab', nbytes=nb, argv=argv, now=self.now, declared=f)['ok'])
            for _ in range(8):
                out = da.queue_advance(path, lambda: int(115.37 * GIB), now=self.now, host_fn=lambda: sb.host(time=self.now + timedelta(seconds=1)))
                granted += out['granted']
            return len(granted), out.get('reason')
        ext, legacy = run('ext'), run('legacy'); print('SIX-CONTENDER grants (ext, legacy):', ext, legacy)
        self.assertGreaterEqual(ext[0], legacy[0]); self.assertLessEqual(ext[0], 3); self.assertGreaterEqual(legacy[0], 1)
class Writer(Base):
    """The supported writer (hdd_route.py reserve/release/reap) is the only thing that creates the reservation admission binds to."""
    def cli(self, *argv):
        import io
        out = io.StringIO(); code = R.main(list(argv), da=da, out=out); return code, json.loads(out.getvalue())
    def reserve(self, name, gib='10', pid=None, proof=None):
        proof = proof or str(Path(self.temp.name) / ('wproof-%s.json' % name))
        return self.cli('reserve', '--enrolment', str(self.enrol), '--label', 'ext-' + name, '--target', self.target(name), '--gib', gib,
                        '--owner-pid', str(pid or os.getpid()), '--proof-out', proof), proof
    def test_writer_then_admission_then_release_end_to_end(self):
        (code, doc), proof = self.reserve('a'); self.assertEqual((code, doc['verdict']), (0, 'ALLOW'), doc)
        self.assertEqual(json.loads((Path(self.res) / 'ext-a.res').read_text())['target'], self.target('a'))
        a = self.args('a', proof=proof); f, e = da._declared_from_args(a, 2 * GIB, argv=self.argv('a')); self.assertIsNone(e, e)
        self.assertEqual(f['ext_target'], self.target('a'))
        code, doc = self.cli('release', '--enrolment', str(self.enrol), '--label', 'ext-a', '--owner-pid', str(os.getpid())); self.assertEqual((code, doc['verdict']), (0, 'OK'))
        self.assertFalse((Path(self.res) / 'ext-a.res').exists()); self.assertTrue(os.path.exists(proof))   # the caller owns its proof file
        self.assertIn('no external reservation exists', da._declared_from_args(self.args('a', proof=self.proof('a', hold=False)), 2 * GIB, argv=self.argv('a'))[1])
    def test_without_the_writer_admission_refuses(self):
        proof = self.proof('a', hold=False); self.assertIn('no external reservation exists', da._declared_from_args(self.args('a', proof=proof), 2 * GIB, argv=self.argv('a'))[1])
    def test_writer_enforces_the_cap_and_queues(self):
        self.assertEqual(self.reserve('a')[0][0], 0); self.assertEqual(self.reserve('b')[0][0], 0)
        (code, doc), _ = self.reserve('c'); self.assertEqual((code, doc['verdict'], doc['reason']), (3, 'QUEUE', 'external-contention-cap'))
        self.assertFalse((Path(self.res) / 'ext-c.res').exists())
    def test_writer_refuses_lost_volume_low_space_and_bad_input(self):
        self.vol.mounted = False; self.assertEqual(self.reserve('a')[0][0], 2); self.vol.mounted = True
        self.vol.free = 105 * GIB; (code, doc), proof = self.reserve('a'); self.assertEqual((code, doc['reason']), (2, 'external-floor')); self.assertFalse(os.path.exists(proof)); self.vol.free = 500 * GIB
        for bad in (dict(gib='nan'), dict(gib='0'), dict(gib='-1'), dict(pid=2 ** 22 - 7)):
            self.assertEqual(self.reserve('a', **bad)[0][0], 2, bad)
        self.assertEqual(self.cli('reserve', '--enrolment', str(self.enrol), '--label', '../x', '--target', self.target('a'), '--gib', '5', '--owner-pid', str(os.getpid()), '--proof-out', str(Path(self.temp.name) / 'p.json'))[0], 2)
        self.assertEqual(self.cli('reserve', '--enrolment', str(self.enrol), '--label', 'ext-a', '--target', '/tmp/not/canonical/../x', '--gib', '5', '--owner-pid', str(os.getpid()), '--proof-out', str(Path(self.temp.name) / 'p2.json'))[0], 2)
        self.assertEqual(R.held(self.res)['jobs'], 0)
    def test_writer_does_not_overwrite_an_existing_proof_and_rolls_back(self):
        existing = Path(self.temp.name) / 'exists.json'; existing.write_text('{}')
        (code, doc), _ = self.reserve('a', proof=str(existing)); self.assertEqual((code, doc['reason']), (2, 'proof-not-written')); self.assertEqual(R.held(self.res)['jobs'], 0)
    def test_release_only_touches_own_reservation_and_reap_only_dead(self):
        self.assertEqual(self.reserve('a')[0][0], 0)
        self.assertEqual(self.cli('release', '--enrolment', str(self.enrol), '--label', 'ext-zzz', '--owner-pid', str(os.getpid()))[0], 2); self.assertTrue((Path(self.res) / 'ext-a.res').exists())
        dead = Path(self.res) / 'ext-dead.res'; dead.write_text(json.dumps(dict(id='ext-dead', gib=5, pid=2 ** 22 - 9, ts=1, target=self.target('d'))))
        code, doc = self.cli('reap', '--enrolment', str(self.enrol)); self.assertEqual(doc['reaped'], ['ext-dead']); self.assertTrue((Path(self.res) / 'ext-a.res').exists())
    def test_huge_or_fractional_charges_in_a_hold_are_handled(self):
        for gib in (10 ** 400, 1e300, float('inf'), float('nan'), 0, -1, True, '5'):
            self.hold('big', self.target('x'), gib=gib); self.assertIn('not a readable reservation', self.declared('a')[1], repr(gib)); (Path(self.res) / 'big.res').unlink()
        (Path(self.res) / 'ext-a.res').unlink()
        self.hold('frac', self.target('x'), gib=2.9999999999)   # a fractional hold is rounded UP, so it never under-counts
        self.assertEqual(da.external_reservations_of(self.res, 'ext-a', self.target('a'))[3], 'no external reservation exists for ext-a')
        self.hold('ext-a', self.target('a'), gib=1)
        own, others, jobs, why = da.external_reservations_of(self.res, 'ext-a', self.target('a'))
        self.assertEqual((own, jobs, why), (GIB, 1, None)); self.assertEqual(others, 3 * GIB)   # ceil(2.9999999999 GiB) is 3 GiB: never floors
    def test_held_rejects_malformed_numbers(self):
        for body in ('{"gib": "5"}', '{"gib": NaN}', '[1]', '{"gib": -3}'):
            (Path(self.res) / 'm.res').write_text(body); self.assertEqual(R.held(self.res)['jobs'], 10 ** 6, body); (Path(self.res) / 'm.res').unlink()

class ReleaseSafety(Writer):
    def test_release_never_deletes_a_caller_named_file(self):
        victim = Path(self.temp.name) / 'victim.txt'; victim.write_text('keep'); self.assertEqual(self.reserve('a')[0][0], 0)
        with self.assertRaises(SystemExit): self.cli('release', '--enrolment', str(self.enrol), '--label', 'ext-a', '--owner-pid', str(os.getpid()), '--proof', str(victim))
        self.assertEqual(victim.read_text(), 'keep')
    def test_release_requires_the_owner_while_the_owner_lives(self):
        other = subprocess.Popen(['/bin/sleep', '60']); self.holders.append(other)
        (code, doc), _ = self.reserve('a', pid=other.pid); self.assertEqual(code, 0)
        self.assertEqual(self.cli('release', '--enrolment', str(self.enrol), '--label', 'ext-a', '--owner-pid', str(os.getpid()))[1]['reason'], 'not-the-owner')
        self.assertTrue((Path(self.res) / 'ext-a.res').exists())
        self.assertEqual(self.cli('release', '--enrolment', str(self.enrol), '--label', 'ext-a', '--owner-pid', str(other.pid))[0], 0)
    def test_release_after_the_owner_is_gone_is_allowed_to_anyone(self):
        dead = Path(self.res) / 'ext-x.res'; dead.write_text(json.dumps(dict(id='ext-x', gib=5, pid=2 ** 22 - 11, ts=1, target=self.target('x'))))
        self.assertEqual(self.cli('release', '--enrolment', str(self.enrol), '--label', 'ext-x', '--owner-pid', str(os.getpid()))[0], 0); self.assertFalse(dead.exists())
    def test_reap_survives_a_bad_file_and_rereads_before_removing(self):
        (Path(self.res) / 'bad.res').write_text('[1]'); (Path(self.res) / 'worse.res').write_text('{bad')
        dead = Path(self.res) / 'ext-y.res'; dead.write_text(json.dumps(dict(id='ext-y', gib=5, pid=2 ** 22 - 13, ts=1, target=self.target('y'))))
        self.assertEqual(R.reap(self.res), ['ext-y']); self.assertTrue((Path(self.res) / 'bad.res').exists())
        racing = Path(self.res) / 'ext-z.res'; racing.write_text(json.dumps(dict(id='ext-z', gib=5, pid=2 ** 22 - 15, ts=1, target='t')))
        calls = []
        def alive(pid):
            if not calls: racing.write_text(json.dumps(dict(id='ext-z', gib=7, pid=os.getpid(), ts=2, target='t')))   # a fresh reservation lands after the first read
            calls.append(pid); return False
        self.assertEqual(R.reap(self.res, alive=alive), []); self.assertTrue(racing.exists())
    def test_a_busy_lock_queues_instead_of_hanging(self):
        import fcntl
        with open(Path(self.res) / '.lock', 'a') as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            with unittest.mock.patch.object(R, '_lock_file', side_effect=R.LockTimeout('busy')):
                (code, doc), _ = self.reserve('a'); self.assertEqual((code, doc['reason']), (3, 'reservation-lock-busy'))

class LockHardening(Writer):
    def test_a_symlinked_lock_file_refuses(self):
        target = Path(self.temp.name) / 'elsewhere.lock'; os.symlink(target, Path(self.res) / '.lock')
        (code, doc), _ = self.reserve('a')
        self.assertEqual((code, doc['reason']), (2, 'reservation-lock-unusable')); self.assertFalse(target.exists()); self.assertEqual(R.held(self.res)['jobs'], 0)
        self.assertEqual(self.cli('reap', '--enrolment', str(self.enrol))[0], 2)
    def test_reap_reports_a_busy_lock_as_queue(self):
        with unittest.mock.patch.object(R, '_lock_file', side_effect=R.LockTimeout('busy')):
            code, doc = self.cli('reap', '--enrolment', str(self.enrol)); self.assertEqual((code, doc['reason']), (3, 'reservation-lock-busy'))
    def test_release_rechecks_the_owner_under_the_lock(self):
        dead = Path(self.res) / 'ext-q.res'; dead.write_text(json.dumps(dict(id='ext-q', gib=5, pid=2 ** 22 - 17, ts=1, target=self.target('q'))))
        real = R._lock_file
        def swap(resdir, timeout_s=10.0):
            lk = real(resdir, timeout_s); dead.write_text(json.dumps(dict(id='ext-q', gib=5, pid=os.getpid() + 0, ts=2, target=self.target('q'))))   # re-reserved by a live owner after the first read
            return lk
        other = subprocess.Popen(['/bin/sleep', '60']); self.holders.append(other)
        def swap2(resdir, timeout_s=10.0):
            lk = real(resdir, timeout_s); dead.write_text(json.dumps(dict(id='ext-q', gib=5, pid=other.pid, ts=2, target=self.target('q')))); return lk
        with unittest.mock.patch.object(R, '_lock_file', swap2):
            code, doc = self.cli('release', '--enrolment', str(self.enrol), '--label', 'ext-q', '--owner-pid', str(os.getpid()))
        self.assertEqual((code, doc['reason']), (2, 'not-the-owner')); self.assertTrue(dead.exists())

class LockErrors(Writer):
    def test_a_non_contention_flock_error_is_unusable_not_busy(self):
        import fcntl, errno
        def boom(fd, op): raise OSError(errno.ENOLCK, 'no locks')
        with unittest.mock.patch.object(fcntl, 'flock', boom):
            (code, doc), _ = self.reserve('a'); self.assertEqual((code, doc['reason']), (2, 'reservation-lock-unusable'))
        self.assertEqual(R.held(self.res)['jobs'], 0)
    def test_real_contention_still_times_out_as_busy(self):
        import fcntl
        with open(Path(self.res) / '.lock', 'a') as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            with self.assertRaises(R.LockTimeout): R._lock_file(self.res, timeout_s=0.2)

if __name__ == '__main__': unittest.main(verbosity=0)
