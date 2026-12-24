#!/usr/bin/env python3
"""No-hang and fail-closed invariants of scripts/hdd_route.py against unexpected file types in the reservation directory.

Every hostile fixture (FIFO, directory, symlink, oversize, foreign-owner, malformed) is created in a FRESH directory that is never removed (outputs are
preserved; set HDDR_NOHANG_OUT to choose where). The calls that could block run in a child interpreter with a hard timeout, so a regression fails the
test instead of hanging the suite."""
import errno, json, os, subprocess, sys, tempfile, time, types, unittest, unittest.mock
SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts')
sys.path.insert(0, SCRIPTS)
import hdd_route as R
BOUND_S = 8


def fresh(prefix):
    base = os.environ.get('HDDR_NOHANG_OUT') or tempfile.gettempdir()
    return tempfile.mkdtemp(prefix='hddr-nohang-' + prefix + '-', dir=base)


def child(resdir, code):
    """Run `code` (it sees R and resdir) in a child interpreter; returns the parsed JSON printed, failing the test on a timeout."""
    src = ('import sys, json; sys.path.insert(0, %r); import hdd_route as R; resdir = %r\n%s\n' % (SCRIPTS, resdir, code))
    try:
        out = subprocess.run([sys.executable, '-I', '-c', src], capture_output=True, text=True, timeout=BOUND_S, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise AssertionError('HANG: the call did not return within %d s' % BOUND_S)
    assert out.returncode == 0, out.stderr[-400:]
    return json.loads(out.stdout.strip().splitlines()[-1])


SNAP = "dict(mounted=True, dev=7, expect_dev=7, internal_dev=3, free_gib=500, ts=__import__('time').time(), mountpoint='/Volumes/X')"
JOB = "dict(id='j1', cls='x', ext_charge_gib=10, target_rel='t/j1/target')"


class LockFileTypes(unittest.TestCase):
    def test_a_fifo_lock_file_refuses_at_once(self):
        d = fresh('fifolock'); os.mkfifo(os.path.join(d, '.lock'))
        r = child(d, "print(json.dumps(R.route(%s, %s, resdir)))" % (JOB, SNAP))
        self.assertEqual((r['verdict'], r['reason']), ('REFUSE', 'reservation-lock-unusable'))
    def test_a_directory_lock_file_refuses(self):
        d = fresh('dirlock'); os.mkdir(os.path.join(d, '.lock'))
        r = child(d, "print(json.dumps(R.route(%s, %s, resdir)))" % (JOB, SNAP))
        self.assertEqual((r['verdict'], r['reason']), ('REFUSE', 'reservation-lock-unusable'))
    def test_a_symlink_lock_file_refuses_without_creating_the_target(self):
        d = fresh('lnklock'); other = os.path.join(fresh('lnktarget'), 'created.lock'); os.symlink(other, os.path.join(d, '.lock'))
        r = child(d, "print(json.dumps(R.route(%s, %s, resdir)))" % (JOB, SNAP))
        self.assertEqual(r['reason'], 'reservation-lock-unusable'); self.assertFalse(os.path.exists(other))
    def test_reap_with_a_fifo_lock_does_not_hang(self):
        d = fresh('fiforeap'); os.mkfifo(os.path.join(d, '.lock'))
        r = child(d, "try:\n    R.reap(resdir); print(json.dumps('returned'))\nexcept OSError as e:\n    print(json.dumps('unusable'))")
        self.assertEqual(r, 'unusable')
    def test_foreign_owner_lock_refuses(self):
        d = fresh('foreignlock'); real = os.fstat
        def other(fd):
            st = real(fd); return types.SimpleNamespace(st_mode=st.st_mode, st_uid=st.st_uid + 1, st_size=st.st_size)
        with unittest.mock.patch.object(os, 'fstat', other):
            with self.assertRaises(OSError): R._lock_file(d)
    def test_an_open_error_is_never_contention(self):
        d = fresh('openerr'); t0 = time.monotonic()
        with unittest.mock.patch.object(os, 'open', side_effect=OSError(errno.ENOSPC, 'no space')):
            with self.assertRaises(OSError) as ctx: R._lock_file(d, timeout_s=5)
        self.assertNotIsInstance(ctx.exception, R.LockTimeout); self.assertLess(time.monotonic() - t0, 1)
    def test_the_deadline_starts_before_the_open(self):
        d = fresh('order'); events = []
        real_open, real_mono = os.open, time.monotonic
        def mono(): events.append('monotonic'); return real_mono()
        def opn(*a, **k): events.append('open'); return real_open(*a, **k)
        with unittest.mock.patch.object(time, 'monotonic', mono), unittest.mock.patch.object(os, 'open', opn):
            R._lock_file(d, timeout_s=1).close()
        self.assertLess(events.index('monotonic'), events.index('open'))


class ReservationFileTypes(unittest.TestCase):
    def hostile(self, kind):
        d = fresh(kind); p = os.path.join(d, 'x.res')
        if kind == 'fifo': os.mkfifo(p)
        elif kind == 'dir': os.mkdir(p)
        elif kind == 'symlink':
            real = os.path.join(d, 'real.json'); open(real, 'w').write('{"id": "x", "gib": 5}'); os.symlink(real, p)
        elif kind == 'oversize': open(p, 'w').write('{"id": "x", "gib": 5, "pad": "' + 'a' * 6000 + '"}')
        elif kind == 'malformed': open(p, 'w').write('{bad')
        elif kind == 'list': open(p, 'w').write('[1]')
        elif kind == 'dupkey': open(p, 'w').write('{"id": "x", "gib": 5, "gib": 6}')
        return d
    def test_held_fails_closed_without_hanging_on_every_hostile_type(self):
        for kind in ('fifo', 'dir', 'symlink', 'oversize', 'malformed', 'list', 'dupkey'):
            d = self.hostile(kind)
            r = child(d, "print(json.dumps(R.held(resdir)))")
            self.assertEqual(r['jobs'], 10 ** 6, kind)
    def test_reap_skips_every_hostile_type_without_hanging_and_removes_nothing(self):
        for kind in ('fifo', 'dir', 'symlink', 'oversize', 'malformed', 'list', 'dupkey'):
            d = self.hostile(kind)
            r = child(d, "print(json.dumps(R.reap(resdir, alive=lambda pid: False)))")
            self.assertEqual(r, [], kind); self.assertTrue(os.path.lexists(os.path.join(d, 'x.res')), kind)
    def test_route_with_a_hostile_reservation_never_admits_and_never_hangs(self):
        for kind in ('fifo', 'dir', 'symlink', 'oversize', 'malformed'):
            d = self.hostile(kind)
            r = child(d, "print(json.dumps(R.route(%s, %s, resdir)))" % (JOB, SNAP))
            self.assertNotEqual(r['verdict'], 'ALLOW', kind)
    def test_a_good_reservation_still_counts(self):
        d = fresh('good'); R.reserve(d, 'ok-1', 5, '/Volumes/X/t')
        self.assertEqual(R.held(d)['jobs'], 1); self.assertEqual(R.held(d)['gib'], 5)
    def test_read_small_json_matches_the_admission_reader_on_the_same_inputs(self):
        d = fresh('parity')
        for name, body in (('a', '{"x": 1}'), ('b', '[1]'), ('c', '{"x": 1, "x": 2}'), ('d', 'nope')):
            p = os.path.join(d, name); open(p, 'w').write(body)
        self.assertEqual(R.read_small_json(os.path.join(d, 'a')), ({'x': 1}, None))
        for name in 'bcd': self.assertIsNotNone(R.read_small_json(os.path.join(d, name))[1], name)

if __name__ == '__main__': unittest.main(verbosity=0)
