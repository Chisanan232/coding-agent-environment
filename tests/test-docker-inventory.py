#!/usr/bin/env python3
"""docker-inventory.py classifies and attributes; it never builds a removal line for anything but a public, unused, pulled image."""
import contextlib
import importlib.util
import io
import json
import subprocess
import unittest
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_file_location('di', Path(__file__).resolve().parents[1] / 'scripts' / 'docker-inventory.py')
di = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(di)

H1, H2 = 'a' * 64, 'b' * 64


def image(repo, tag='latest', containers='0', size='100MB'):
    return {'Repository': repo, 'Tag': tag, 'Containers': containers, 'Size': size, 'UniqueSize': '1MB', 'ID': 'sha256:' + repo}


class Sizes(unittest.TestCase):
    def test_docker_units(self):
        self.assertEqual(di.parse_size('1.5GB'), 1_500_000_000)
        self.assertEqual(di.parse_size('494.4MB'), 494_400_000)
        self.assertEqual(di.parse_size('5.311kB'), 5311)
        self.assertEqual(di.parse_size('0B'), 0)

    def test_malformed_sizes_are_zero_not_a_crash(self):
        for text in ('N/A', '', None, '1.2.3GB', '1GiB', '-5MB', 'MB'):
            self.assertEqual(di.parse_size(text), 0, text)


class Images(unittest.TestCase):
    def kind(self, repo, tag='latest', pulled=True, **extra):
        return di.classify_image(dict(image(repo, tag), **extra), pulled)[0]

    def test_classes(self):
        self.assertEqual(self.kind('postgres', '16', Containers='1'), 'in-use')
        self.assertEqual(self.kind('<none>', '<none>'), 'dangling')
        self.assertEqual(self.kind('horo-889-linux-fonts', 'local', pulled=False), 'local-build')
        self.assertEqual(self.kind('rust', '1-bookworm'), 'public-pulled')
        self.assertEqual(self.kind('docker.io/library/rust', '1'), 'public-pulled')
        self.assertEqual(self.kind('mcr.microsoft.com/playwright', 'v1'), 'public-pulled')
        self.assertEqual(self.kind('quay.io/pypa/manylinux_2_28'), 'public-pulled')

    def test_everything_outside_the_public_namespaces_is_report_only(self):
        for repo in ('ghcr.io/ai-agent-assembly/aa-gateway', 'us-east4-docker.pkg.dev/p/r/backend', 'registry.example.com:5000/x',
                     'localhost/x', 'localhost:5000/x', 'someuser/private-thing', 'docker.io/someorg/x', 'quay.io/someorg/x'):
            self.assertEqual(self.kind(repo), 'other-pulled', repo)

    def test_localhost_is_a_registry_host_not_a_hub_namespace(self):
        self.assertEqual(di.normalised('localhost/x'), 'localhost/x')
        self.assertEqual(di.normalised('x'), 'docker.io/library/x')
        self.assertEqual(di.normalised('user/x'), 'docker.io/user/x')

    def test_unknown_container_counts_are_in_use(self):
        for value in ('N/A', '', None, ' ', 'unknown'):
            self.assertEqual(self.kind('rust', Containers=value), 'in-use', repr(value))
        row = image('rust')
        del row['Containers']
        self.assertEqual(di.classify_image(row, True)[0], 'in-use')

    def test_in_use_wins_over_every_other_class(self):
        self.assertEqual(self.kind('<none>', '<none>', pulled=False, Containers='2'), 'in-use')
        self.assertEqual(self.kind('ubuntu', '24.04', Containers='1'), 'in-use')

    def test_a_local_build_is_never_public_even_with_a_public_looking_name(self):
        self.assertEqual(self.kind('debian', '12', pulled=False), 'local-build')

    def test_ownership_by_name(self):
        for name, owner in (('eridanus-validation-worker', 'Eridanus'), ('horologium-469-e2e-server', 'Horologium'),
                            ('horo-1578-recovery', 'Horologium'), ('fornax-db-backup', 'Fornax'), ('circinus-cc-host', 'Circinus'),
                            ('libra-control-plane', 'Libra'), ('ghcr.io/ai-agent-assembly/aa-gateway', 'AASM'),
                            ('us-east4-docker.pkg.dev/horonom-lab/fornax/backend', 'Fornax'), ('mystery', 'unattributed'),
                            ('calibrate-tool', 'unattributed'), ('metadata-sync', 'unattributed')):
            self.assertEqual(di.owner_of(name), owner, name)


class Volumes(unittest.TestCase):
    def test_classes_and_compose_owner(self):
        self.assertEqual(di.classify_volume({'Name': H1, 'Links': '1'})[0], 'attached')
        self.assertEqual(di.classify_volume({'Name': H1, 'Links': '0'})[0], 'anonymous')
        klass, owner = di.classify_volume({'Name': 'eridanus-horo-961-fix_postgres-data', 'Links': '0',
                                           'Labels': 'com.docker.compose.project=eridanus-horo-961-fix'})
        self.assertEqual((klass, owner), ('named', 'Eridanus'))
        self.assertEqual(di.classify_volume({'Name': 'cargo-reg-cache', 'Links': '0'}), ('named', 'unattributed'))

    def test_unknown_link_counts_are_attached(self):
        for value in ('N/A', '', None):
            self.assertEqual(di.classify_volume({'Name': H1, 'Links': value})[0], 'attached', repr(value))


class Report(unittest.TestCase):
    DF = {'Images': [image('rust', '1'), image('ubuntu', '24.04', containers='1'), image('ghcr.io/x/y'),
                     image('horo-1-local', 'l'), image('<none>', '<none>')],
          'Volumes': [{'Name': H1, 'Links': '0', 'Size': '40MB'}, {'Name': H2, 'Links': '1', 'Size': '40MB'},
                      {'Name': 'nda-x-target', 'Links': '0', 'Size': '7GB'}]}
    DIGESTS = {('rust', '1'): True, ('ubuntu', '24.04'): True, ('ghcr.io/x/y', 'latest'): True}

    def test_only_a_public_unused_pulled_image_gets_a_removal_line(self):
        report = di.build_report(self.DF, self.DIGESTS)
        self.assertEqual([c['command'] for c in report['removal_candidates']], [['docker', 'rmi', '--', 'rust:1']])

    def test_a_local_tag_does_not_inherit_a_pulled_tags_digest(self):
        df = {'Images': [image('myimg', 'dev'), image('postgres', '17')], 'Volumes': []}
        report = di.build_report(df, {('postgres', '17'): True, ('myimg', 'dev'): False})
        self.assertEqual([c['ref'] for c in report['removal_candidates']], ['postgres:17'])
        self.assertEqual(report['images']['local-build']['count'], 1)

    def test_a_hostile_ref_never_becomes_a_removal_line(self):
        for repo, tag in (('rust', '-f'), ('rust', 'x y'), ('rust', 'x\nrm -rf ~'), ('rust', 'x;touch'), ('rust', '$(id)'), ('Rust', '1'),
                          ('rust', 'ünï')):
            df = {'Images': [image(repo, tag)], 'Volumes': []}
            report = di.build_report(df, {(repo, tag): True})
            self.assertEqual(report['removal_candidates'], [], (repo, tag))

    def test_volumes_never_get_a_removal_line(self):
        report = di.build_report(self.DF, self.DIGESTS)
        self.assertEqual(report['volumes']['anonymous']['count'], 1)
        self.assertEqual(report['volumes']['attached']['count'], 1)
        self.assertEqual(report['volumes']['named']['bytes'], 7_000_000_000)
        self.assertTrue(all(c['kind'] == 'image' for c in report['removal_candidates']))

    def test_the_image_total_is_the_sum_of_full_sizes(self):
        df = {'Images': [image('rust', '1', size='1.5GB'), image('rust', '2', size='500MB')], 'Volumes': []}
        report = di.build_report(df, {('rust', '1'): True, ('rust', '2'): True})
        self.assertEqual(report['images']['public-pulled']['bytes_upper_bound'], 2_000_000_000)

    def test_cli_renders_both_forms(self):
        collector = lambda: (self.DF, self.DIGESTS)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(di.main(['report'], collector=collector), 0)
        self.assertIn('docker rmi -- rust:1', out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(di.main(['report', '--json'], collector=collector), 0)
        self.assertIn('removal_candidates', json.loads(out.getvalue()))


class Collect(unittest.TestCase):
    def fake(self, outputs):
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            out = outputs[len(calls) - 1]
            if isinstance(out, Exception):
                raise out
            return subprocess.CompletedProcess(argv, out[0], out[1], out[2])
        return run, calls

    def test_only_the_two_fixed_read_commands_are_run_without_a_shell(self):
        run, calls = self.fake([(0, '{"Images":[],"Volumes":[]}', ''),
                                (0, '{"Repository":"rust","Tag":"1","Digest":"sha256:x"}\n{"Repository":"rust","Tag":"1","Digest":"<none>"}', '')])
        with mock.patch.object(di.subprocess, 'run', run):
            df, digests = di.collect('docker')
        self.assertEqual(calls, [['docker', *di.READ_ONLY_COMMANDS[0]], ['docker', *di.READ_ONLY_COMMANDS[1]]])
        self.assertTrue(digests[('rust', '1')])          # any row with a digest counts for that repository:tag
        self.assertEqual({c[1] for c in calls}, {'system', 'image'})
        self.assertFalse({'rm', 'rmi', 'prune', 'volume'} & {word for c in calls for word in c})

    def test_failures_exit_with_a_short_message_not_a_traceback(self):
        for outputs in ([FileNotFoundError()], [subprocess.TimeoutExpired('docker', 180)], [(1, '', 'Cannot connect to the Docker daemon')],
                        [(0, 'not json', '')]):
            run, _ = self.fake(outputs)
            with mock.patch.object(di.subprocess, 'run', run), self.assertRaises(SystemExit) as ctx:
                di.collect('docker')
            self.assertIsInstance(ctx.exception.code, str)


if __name__ == '__main__':
    unittest.main()
