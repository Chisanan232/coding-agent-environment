"""Docker external-disk readiness (SPE-611): read-only checks, preservation manifest, the docker_volume_ok guard and a checksum-verified
copy/rollback drill. Everything runs in temp directories with fake diskutil/mount/docker/queue probes; nothing here touches real Docker,
the real queue or any real volume."""
import importlib.util, json, os, sys, tempfile, unittest

H = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location('docker_external_readiness', H + '/scripts/docker-external-readiness.py')
R = importlib.util.module_from_spec(spec); sys.modules['docker_external_readiness'] = R; spec.loader.exec_module(R)

G = R.GIB
UUID = '7091EDF3-73AC-4672-9713-2893C65DA30C'
OTHER_UUID = '11111111-2222-3333-4444-555555555555'
BASE = tempfile.mkdtemp(prefix='docker-readiness-test-')


def tmp():
    return tempfile.mkdtemp(dir=BASE)


def sparse(path, virtual, data=b'docker-image-bytes', at=0):
    """A sparse file: `virtual` apparent bytes, `data` written at offset `at`, everything else a hole."""
    with open(path, 'wb') as f:
        f.truncate(virtual)
        f.seek(at); f.write(data)
    return path


class World:
    """A fake host: enrolled volume, Docker.raw, settings-store.json, docker and the queue."""
    def __init__(self, mounted=True, uuid=UUID, is_mount=True, target_free=500 * G, internal_free=300 * G):
        self.root = tmp()
        self.mount = os.path.join(self.root, 'vol')
        if mounted:
            os.makedirs(self.mount)
        self.enrol = {'mount': self.mount, 'reservations': self.mount + '/res', 'uuid': UUID, 'enabled': True}
        self.data = os.path.join(self.root, 'docker-data'); os.makedirs(self.data)
        self.raw = sparse(os.path.join(self.data, 'Docker.raw'), 64 * 1024 * 1024)   # 64 MiB virtual stands in for 64 GiB
        self.settings = os.path.join(self.root, 'settings-store.json')
        self.set_data_folder(self.data)
        self.state = {'uuid': uuid, 'is_mount': is_mount, 'target_free': target_free, 'internal_free': internal_free,
                      'images': 'sha256:aaa\trepo/a\t1\nsha256:bbb\trepo/b\tlatest\n', 'volumes': 'vol1\nvol2\n', 'docker_up': True,
                      'queue': [], 'measurements': None}

    def set_data_folder(self, folder):
        with open(self.settings, 'w') as f:
            json.dump({'DataFolder': folder, 'DiskSizeMiB': 65536}, f)

    def probes(self):
        s = self.state

        def docker(argv):
            if not s['docker_up']:
                return 1, 'Cannot connect to the Docker daemon'
            if argv[:2] == ['docker', 'images']:
                return 0, s['images']
            if argv[:3] == ['docker', 'volume', 'ls']:
                return 0, s['volumes']
            raise AssertionError('unexpected docker call %r' % (argv,))
        return {'uuid_of': lambda m: s['uuid'], 'is_mount': lambda p: s['is_mount'],
                'free': lambda p: s['target_free'] if os.path.realpath(p).startswith(os.path.realpath(self.mount)) else s['internal_free'],
                'docker': docker, 'queue': lambda: s['queue'], 'measurements': lambda: s['measurements']}

    def check(self, **kw):
        return R.run_check(self.enrol, self.raw, self.probes(), floor=100 * G, internal_path=self.data, **kw)


def entry(state, excl=('docker',), klass='container-suite'):
    return {'id': 'q1', 'state': state, 'class': klass, 'excl_keys': list(excl)}


class Identity(unittest.TestCase):
    def test_verified(self):
        self.assertEqual(R.volume_identity(World().enrol, World().probes()), (True, 'identity verified'))

    def test_unmounted_fails_closed(self):
        w = World(mounted=False)
        ok, why = R.volume_identity(w.enrol, w.probes())
        self.assertFalse(ok); self.assertTrue(why.startswith('unmounted'), why)

    def test_uuid_changed_fails_closed(self):
        w = World(uuid=OTHER_UUID)
        ok, why = R.volume_identity(w.enrol, w.probes())
        self.assertFalse(ok); self.assertTrue(why.startswith('uuid-changed'), why)

    def test_unreadable_uuid_fails_closed(self):
        w = World(uuid=None)
        ok, why = R.volume_identity(w.enrol, w.probes())
        self.assertFalse(ok); self.assertTrue(why.startswith('uuid-unreadable'), why)

    def test_plain_directory_on_the_internal_disk_is_not_the_volume(self):
        w = World(is_mount=False)   # the path exists, is not a mount point (and diskutil would report the internal volume)
        ok, why = R.volume_identity(w.enrol, w.probes())
        self.assertFalse(ok); self.assertTrue(why.startswith('not-a-mount'), why)

    def test_uuid_compare_ignores_case(self):
        w = World(uuid=UUID.lower())
        self.assertTrue(R.volume_identity(w.enrol, w.probes())[0])


class Check(unittest.TestCase):
    def test_all_pass_on_a_healthy_host(self):
        r = World().check()
        self.assertEqual(r['verdict'], 'PASS', json.dumps(r))
        for name in ('identity', 'capacity', 'integrity', 'manifest', 'quiet_window'):
            self.assertEqual(r['checks'][name]['status'], 'PASS', name)

    def test_identity_failure_fails_the_whole_check_with_a_named_reason(self):
        for kw, prefix in (({'mounted': False}, 'unmounted'), ({'uuid': OTHER_UUID}, 'uuid-changed'), ({'is_mount': False}, 'not-a-mount')):
            r = World(**kw).check()
            self.assertEqual(r['verdict'], 'FAIL'); self.assertEqual(r['checks']['identity']['status'], 'FAIL')
            self.assertTrue(r['checks']['identity']['reason'].startswith(prefix), r['checks']['identity'])

    def test_capacity_target_must_hold_one_and_a_half_times_the_allocated_image(self):
        w = World(); alloc = R.allocated_bytes(w.raw)
        w.state['target_free'] = int(alloc * 1.5) - 1
        self.assertEqual(w.check()['checks']['capacity']['status'], 'FAIL')
        w.state['target_free'] = int(alloc * 1.5)
        self.assertEqual(w.check()['checks']['capacity']['status'], 'PASS')

    def test_capacity_internal_floor_after_a_rollback_copy(self):
        # Docker.raw already on the external volume: a rollback puts `alloc` back on the internal disk, which must still leave the floor.
        w = World(); ext_raw = sparse(os.path.join(w.mount, 'Docker.raw'), 64 * 1024 * 1024)
        alloc = R.allocated_bytes(ext_raw)
        w.state['internal_free'] = 100 * G + alloc - 1
        r = R.run_check(w.enrol, ext_raw, w.probes(), floor=100 * G, internal_path=w.data)
        self.assertEqual(r['checks']['capacity']['status'], 'FAIL'); self.assertIn('floor', r['checks']['capacity']['reason'])
        w.state['internal_free'] = 100 * G + alloc
        r = R.run_check(w.enrol, ext_raw, w.probes(), floor=100 * G, internal_path=w.data)
        self.assertEqual(r['checks']['capacity']['status'], 'PASS')

    def test_capacity_fails_when_internal_is_already_below_the_floor(self):
        w = World(internal_free=99 * G)
        self.assertEqual(w.check()['checks']['capacity']['status'], 'FAIL')

    def test_default_floor_is_the_admission_floor_and_is_not_lowered(self):
        import importlib.util as u
        s = u.spec_from_file_location('da_floor', H + '/scripts/disk-admission.py'); da = u.module_from_spec(s); sys.modules['da_floor'] = da; s.loader.exec_module(da)
        self.assertEqual(R.default_floor(), da.HEAVY_FLOOR); self.assertGreaterEqual(R.default_floor(), 100 * G)

    def test_integrity_missing_and_zero_size_image(self):
        w = World(); os.unlink(w.raw)
        self.assertEqual(w.check()['checks']['integrity']['status'], 'FAIL')
        open(w.raw, 'wb').close()
        r = w.check()
        self.assertEqual(r['checks']['integrity']['status'], 'FAIL'); self.assertEqual(r['verdict'], 'FAIL')

    def test_integrity_reports_allocated_virtual_and_sparse(self):
        i = World().check()['checks']['integrity']
        self.assertEqual(i['virtual_bytes'], 64 * 1024 * 1024); self.assertTrue(i['sparse']); self.assertLess(i['allocated_bytes'], i['virtual_bytes'])

    def test_no_docker_running_is_not_run_not_a_failure(self):
        w = World(); w.state['docker_up'] = False
        r = w.check()
        self.assertEqual(r['checks']['manifest']['status'], 'NOT_RUN'); self.assertEqual(r['verdict'], 'INCOMPLETE')

    def test_quiet_window_refuses_a_claimed_or_granted_docker_entry(self):
        for state in ('CLAIMED', 'GRANTED'):
            w = World(); w.state['queue'] = [entry(state)]
            r = w.check()
            self.assertEqual(r['checks']['quiet_window']['status'], 'FAIL', state); self.assertEqual(r['verdict'], 'FAIL')

    def test_quiet_window_ignores_queued_finished_and_other_keys(self):
        w = World(); w.state['queue'] = [entry('QUEUED'), entry('RELEASED'), entry('CANCELLED'), entry('CLAIMED', excl=(), klass='build-crate')]
        self.assertEqual(w.check()['checks']['quiet_window']['status'], 'PASS')

    def test_quiet_window_catches_the_container_suite_class_even_without_a_key(self):
        w = World(); w.state['queue'] = [entry('CLAIMED', excl=())]
        self.assertEqual(w.check()['checks']['quiet_window']['status'], 'FAIL')

    def test_unreadable_queue_is_not_run(self):
        w = World(); p = w.probes(); p['queue'] = lambda: None
        r = R.run_check(w.enrol, w.raw, p, floor=100 * G, internal_path=w.data)
        self.assertEqual(r['checks']['quiet_window']['status'], 'NOT_RUN')

    def test_saving_reports_the_allocated_gib_and_the_measured_fall(self):
        w = World()
        w.state['measurements'] = {'classes': {'container-suite': {'estimate': '0.06 GiB'}},
                                   'footprints': {'groups': [{'class': 'container-suite', 'kind': 'docker', 'p95_end_born_bytes': 4 * G, 'max_end_born_bytes': 9 * G, 'observation': 'x'}]}}
        s = w.check()['checks']['saving']
        self.assertEqual(s['one_off_internal_saving_bytes'], R.allocated_bytes(w.raw))
        self.assertEqual((s['container_suite_p95_bytes'], s['container_suite_max_bytes']), (4 * G, 9 * G))

    def test_saving_without_measurements_is_not_measured(self):
        s = World().check()['checks']['saving']
        self.assertEqual(s['status'], 'NOT_MEASURED')

    def test_check_never_writes_the_manifest_unless_asked(self):
        w = World(); out = os.path.join(tmp(), 'm.json')
        w.check()
        self.assertFalse(os.path.exists(out))
        w.check(manifest_out=out)
        self.assertEqual(json.load(open(out))['volumes'], ['vol1', 'vol2'])

    def test_internal_floor_is_read_from_the_internal_volume_not_from_raws_directory(self):
        w = World(internal_free=300 * G, target_free=500 * G)
        ext_raw = sparse(os.path.join(w.mount, 'Docker.raw'), 64 * 1024 * 1024)
        seen = []; p = w.probes(); real = p['free']; p['free'] = lambda path: (seen.append(os.path.realpath(path)), real(path))[1]
        r = R.run_check(w.enrol, ext_raw, p, floor=100 * G)   # no internal_path
        c = r['checks']['capacity']
        self.assertEqual(c['internal_free_bytes'], 300 * G); self.assertEqual(c['target_free_bytes'], 500 * G)
        self.assertEqual(c['status'], 'PASS')
        self.assertTrue(any(not x.startswith(os.path.realpath(w.mount)) for x in seen), seen)
        w.state['internal_free'] = 100 * G   # internal really too small; the big external disk must not mask it
        r = R.run_check(w.enrol, ext_raw, w.probes(), floor=100 * G)
        self.assertEqual(r['checks']['capacity']['status'], 'FAIL')

    def test_probe_exceptions_become_not_run_not_a_traceback(self):
        w = World(); p = w.probes()
        def boom(*a):
            raise RuntimeError('probe exploded')
        for key in ('uuid_of', 'free', 'docker', 'queue', 'measurements'):
            q = dict(p); q[key] = boom
            r = R.run_check(w.enrol, w.raw, q, floor=100 * G, internal_path=w.data)
            self.assertIn(r['verdict'], ('PASS',) if key == 'measurements' else ('INCOMPLETE', 'FAIL'), key)   # a lost measurement is NOT_MEASURED, informational
            self.assertTrue(any('probe-error' in c['reason'] for c in r['checks'].values()), key)
            self.assertNotIn('Traceback', json.dumps(r))
        q = dict(p); q['uuid_of'] = boom
        self.assertEqual(R.run_check(w.enrol, w.raw, q, floor=100 * G, internal_path=w.data)['checks']['identity']['status'], 'NOT_RUN')

    def test_failed_check_is_fail_closed_even_with_everything_else_passing(self):
        w = World(uuid=OTHER_UUID); r = w.check()
        self.assertEqual([k for k, v in r['checks'].items() if v['status'] == 'FAIL'], ['identity'])


class Manifest(unittest.TestCase):
    def capture(self, **over):
        w = World(); w.state.update(over)
        return R.capture_manifest(w.probes()['docker'])

    def test_capture_records_ids_tags_and_volumes(self):
        c = self.capture(); self.assertEqual(c['status'], 'PASS')
        m = c['manifest']
        self.assertEqual(sorted(i['id'] for i in m['images']), ['sha256:aaa', 'sha256:bbb'])
        self.assertEqual([i['tags'] for i in m['images'] if i['id'] == 'sha256:aaa'], [['repo/a:1']])
        self.assertEqual(m['volumes'], ['vol1', 'vol2'])

    def test_untagged_and_multi_tag_images(self):
        m = self.capture(images='sha256:ccc\t<none>\t<none>\nsha256:ddd\trepo/d\t1\nsha256:ddd\trepo/d\tlatest\n')['manifest']
        by = {i['id']: i['tags'] for i in m['images']}
        self.assertEqual(by['sha256:ccc'], []); self.assertEqual(by['sha256:ddd'], ['repo/d:1', 'repo/d:latest'])

    def test_compare_identical_passes(self):
        m = self.capture()['manifest']
        self.assertEqual(R.compare_manifests(m, json.loads(json.dumps(m)))['verdict'], 'PASS')

    def test_compare_detects_a_dropped_image(self):
        a = self.capture()['manifest']; b = self.capture(images='sha256:aaa\trepo/a\t1\n')['manifest']
        r = R.compare_manifests(a, b)
        self.assertEqual(r['verdict'], 'FAIL'); self.assertEqual(r['missing_images'], ['sha256:bbb']); self.assertEqual(r['missing_volumes'], [])

    def test_compare_detects_a_dropped_volume(self):
        a = self.capture()['manifest']; b = self.capture(volumes='vol1\n')['manifest']
        r = R.compare_manifests(a, b)
        self.assertEqual(r['verdict'], 'FAIL'); self.assertEqual(r['missing_volumes'], ['vol2']); self.assertEqual(r['missing_images'], [])

    def test_compare_detects_a_lost_tag_on_a_surviving_image(self):
        a = self.capture()['manifest']; b = self.capture(images='sha256:aaa\trepo/a\t1\nsha256:bbb\t<none>\t<none>\n')['manifest']
        r = R.compare_manifests(a, b)
        self.assertEqual(r['verdict'], 'FAIL'); self.assertEqual(r['missing_tags'], ['repo/b:latest'])

    def test_additions_after_the_move_are_not_a_loss(self):
        a = self.capture(volumes='vol1\n')['manifest']; b = self.capture()['manifest']
        self.assertEqual(R.compare_manifests(a, b)['verdict'], 'PASS')

    def test_docker_not_running_is_not_run(self):
        c = self.capture(docker_up=False)
        self.assertEqual(c['status'], 'NOT_RUN'); self.assertNotIn('manifest', c)

    def test_docker_binary_missing_is_not_run(self):
        def missing(argv):
            raise FileNotFoundError('docker')
        self.assertEqual(R.capture_manifest(missing)['status'], 'NOT_RUN')


class Guard(unittest.TestCase):
    def ok(self, w):
        return R.docker_volume_ok(settings_path=w.settings, enrolment=w.enrol, probes=w.probes())

    def test_internal_data_folder_is_always_ok_even_with_the_volume_gone(self):
        for kw in ({}, {'mounted': False}, {'uuid': OTHER_UUID}, {'is_mount': False}):
            ok, why = self.ok(World(**kw)); self.assertTrue(ok, (kw, why))

    def test_external_data_folder_with_verified_identity_is_ok(self):
        w = World(); ext = os.path.join(w.mount, 'ncc-build-outputs', 'docker'); os.makedirs(ext); w.set_data_folder(ext)
        self.assertTrue(self.ok(w)[0])

    def test_external_data_folder_unmounted_is_refused(self):
        w = World(mounted=False); w.set_data_folder(w.mount + '/ncc-build-outputs/docker')
        ok, why = self.ok(w)
        self.assertFalse(ok); self.assertTrue(why.startswith('unmounted'), why)

    def test_external_data_folder_with_a_changed_uuid_is_refused(self):
        w = World(uuid=OTHER_UUID); w.set_data_folder(w.mount + '/d')
        ok, why = self.ok(w)
        self.assertFalse(ok); self.assertTrue(why.startswith('uuid-changed'), why)

    def test_external_data_folder_on_a_plain_directory_is_refused(self):
        w = World(is_mount=False); w.set_data_folder(w.mount + '/d')
        self.assertFalse(self.ok(w)[0])

    def test_sibling_path_with_the_same_prefix_is_not_under_the_mount(self):
        w = World(mounted=False); w.set_data_folder(w.mount + '-other/docker')
        self.assertTrue(self.ok(w)[0])

    def test_missing_settings_file_is_ok_and_an_unparseable_one_is_refused(self):
        w = World(); os.unlink(w.settings)
        self.assertTrue(self.ok(w)[0])
        open(w.settings, 'w').write('{not json')
        ok, why = self.ok(w)
        self.assertFalse(ok); self.assertIn('settings', why)

    def test_no_enrolment_and_an_internal_data_folder_is_ok(self):
        w = World()
        self.assertTrue(R.docker_volume_ok(settings_path=w.settings, enrolment=None, probes=w.probes())[0])

    def test_no_usable_enrolment_and_a_volumes_data_folder_is_refused(self):
        for folder in ('/Volumes/Anything/docker', '/volumes/anything/docker', '/Volumes/../Volumes/x'):
            w = World(); w.set_data_folder(folder)
            ok, why = R.docker_volume_ok(settings_path=w.settings, enrolment=None, probes=w.probes())
            self.assertFalse(ok, folder); self.assertIn('enrolment', why)

    def test_mount_comparison_survives_case_symlink_dotdot_slash_and_sibling(self):
        w = World(mounted=False); m = w.mount
        for folder in (m.upper() + '/d', m.swapcase() + '/d', m + '/x/../d', m + '/d/', m + '//d'):
            w.set_data_folder(folder)
            ok, why = self.ok(w); self.assertFalse(ok, folder); self.assertTrue(why.startswith('unmounted'), (folder, why))
        for folder in (m + '-x/d', m + 'x/d', os.path.dirname(m) + '/Vol-x/d'):
            w.set_data_folder(folder); self.assertTrue(self.ok(w)[0], folder)

    def test_symlink_into_the_mount_is_under_the_mount(self):
        w = World(); link = os.path.join(w.root, 'link'); os.symlink(w.mount, link)
        w.set_data_folder(link + '/d'); w.state['uuid'] = OTHER_UUID
        ok, why = self.ok(w); self.assertFalse(ok); self.assertTrue(why.startswith('uuid-changed'), why)

    def test_relative_and_tilde_data_folders(self):
        w = World()
        w.set_data_folder('relative/docker'); ok, why = self.ok(w)
        self.assertFalse(ok); self.assertIn('relative', why)
        w.set_data_folder('~/docker-data'); self.assertTrue(self.ok(w)[0])   # expanded to the home directory, which is internal
        w.set_data_folder(''); self.assertFalse(self.ok(w)[0])

    def test_guard_only_reads_the_settings_file(self):
        w = World(); before = open(w.settings, 'rb').read(); mtime = os.stat(w.settings).st_mtime_ns
        self.ok(w)
        self.assertEqual((open(w.settings, 'rb').read(), os.stat(w.settings).st_mtime_ns), (before, mtime))


class CopyRollback(unittest.TestCase):
    def setUp(self):
        self.d = tmp(); self.src = sparse(os.path.join(self.d, 'Docker.raw'), 32 * 1024 * 1024, data=os.urandom(4096), at=8 * 1024 * 1024)
        with open(self.src, 'r+b') as f:
            f.seek(31 * 1024 * 1024); f.write(os.urandom(4096))
        self.digest = R.file_sha256(self.src)

    def test_verified_copy_is_byte_identical_and_stays_sparse(self):
        dst = os.path.join(self.d, 'ext-copy')
        ok, why = R.verified_copy(self.src, dst)
        self.assertTrue(ok, why); self.assertEqual(R.file_sha256(dst), self.digest)
        self.assertEqual(os.path.getsize(dst), os.path.getsize(self.src)); self.assertLess(R.allocated_bytes(dst), os.path.getsize(dst))
        self.assertEqual(R.file_sha256(self.src), self.digest)

    def test_truncated_copy_is_detected(self):
        dst = os.path.join(self.d, 'ext-copy'); self.assertTrue(R.verified_copy(self.src, dst)[0])
        os.truncate(dst, os.path.getsize(dst) // 2)
        ok, why = R.verify_copy(self.src, dst)
        self.assertFalse(ok); self.assertIn('size', why); self.assertEqual(R.file_sha256(self.src), self.digest)

    def test_same_size_corruption_is_detected(self):
        dst = os.path.join(self.d, 'ext-copy'); self.assertTrue(R.verified_copy(self.src, dst)[0])
        with open(dst, 'r+b') as f:
            f.seek(8 * 1024 * 1024 + 10); f.write(b'\xff\xff')
        ok, why = R.verify_copy(self.src, dst)
        self.assertFalse(ok); self.assertIn('checksum', why)

    def test_partial_copy_fails_removes_only_its_own_destination_and_leaves_the_source(self):
        dst = os.path.join(self.d, 'ext-copy'); real = R.sparse_copy
        def half(src, out):
            real(src, out); os.truncate(out, os.path.getsize(out) // 2)
        R.sparse_copy = half
        try:
            ok, why = R.verified_copy(self.src, dst)
        finally:
            R.sparse_copy = real
        self.assertFalse(ok); self.assertFalse(os.path.exists(dst))
        self.assertEqual(R.file_sha256(self.src), self.digest)

    def test_refuses_to_overwrite_an_existing_destination(self):
        dst = os.path.join(self.d, 'taken'); open(dst, 'wb').write(b'keep me')
        ok, why = R.verified_copy(self.src, dst)
        self.assertFalse(ok); self.assertEqual(open(dst, 'rb').read(), b'keep me')

    def test_rollback_restores_byte_identical_content(self):
        ext = os.path.join(self.d, 'ext-copy'); back = os.path.join(self.d, 'rolled-back')
        self.assertTrue(R.verified_copy(self.src, ext)[0])
        os.unlink(self.src)   # what Docker does once its own copy is verified
        ok, why = R.verified_copy(ext, back)
        self.assertTrue(ok, why); self.assertEqual(R.file_sha256(back), self.digest)


class Plan(unittest.TestCase):
    def test_plan_lists_the_docker_desktop_steps_and_never_a_hand_edit(self):
        w = World(); p = R.build_plan(w.enrol, w.raw, w.probes(), floor=100 * G, internal_path=w.data)
        text = ' '.join(p['steps']).lower()
        for needle in ('quiet', 'settings', 'disk image location', 'apply', 'rollback'):
            self.assertIn(needle, text)
        self.assertIn('never', text); self.assertIn('settings-store.json', text)
        self.assertEqual(p['copy_time']['status'], 'NOT_MEASURED')

    def test_measured_rate_gives_a_copy_time_estimate(self):
        w = World(); p = R.build_plan(w.enrol, w.raw, w.probes(), floor=100 * G, internal_path=w.data, rate_fn=lambda d: (200 * 1024 * 1024, 100 * 1024 * 1024))
        self.assertEqual(p['copy_time']['status'], 'MEASURED')
        self.assertAlmostEqual(p['copy_time']['seconds'], R.allocated_bytes(w.raw) / (100 * 1024 * 1024), places=3)   # the slower direction

    def test_measure_rate_uses_a_bounded_temp_file_and_removes_it(self):
        d = tmp(); w, r = R.measure_rate(d, size=4 * 1024 * 1024)
        self.assertGreater(w, 0); self.assertGreater(r, 0); self.assertEqual(os.listdir(d), [])
        with self.assertRaises(ValueError):
            R.measure_rate(d, size=257 * 1024 * 1024)

    def test_no_measurement_when_identity_fails(self):
        w = World(uuid=OTHER_UUID)
        def boom(d):
            raise AssertionError('must not write to an unverified volume')
        p = R.build_plan(w.enrol, w.raw, w.probes(), floor=100 * G, internal_path=w.data, rate_fn=boom)
        self.assertEqual(p['copy_time']['status'], 'NOT_MEASURED')


class Cli(unittest.TestCase):
    def test_compare_cli_exit_codes(self):
        import subprocess
        d = tmp(); a = os.path.join(d, 'a.json'); b = os.path.join(d, 'b.json')
        json.dump({'images': [{'id': 'x', 'tags': []}], 'volumes': ['v']}, open(a, 'w'))
        json.dump({'images': [], 'volumes': ['v']}, open(b, 'w'))
        script = H + '/scripts/docker-external-readiness.py'
        ok = subprocess.run([sys.executable, script, 'compare', '--manifest', a, '--manifest', a, '--json'], capture_output=True, text=True)
        bad = subprocess.run([sys.executable, script, 'compare', '--manifest', a, '--manifest', b, '--json'], capture_output=True, text=True)
        self.assertEqual((ok.returncode, json.loads(ok.stdout)['verdict']), (0, 'PASS'))
        self.assertEqual((bad.returncode, json.loads(bad.stdout)['missing_images']), (1, ['x']))


if __name__ == '__main__':
    unittest.main()
