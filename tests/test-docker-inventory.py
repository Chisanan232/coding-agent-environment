#!/usr/bin/env python3
"""docker-inventory.py classifies and attributes; it never builds a removal line for anything but a public, unused, pulled image."""
import contextlib
import importlib.util
import io
import json
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location('di', Path(__file__).resolve().parents[1] / 'scripts' / 'docker-inventory.py')
di = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(di)

H1, H2, H3 = 'a' * 64, 'b' * 64, 'c' * 64


def image(repo, tag='latest', containers='0', size='100MB', ident=None):
    return {'Repository': repo, 'Tag': tag, 'Containers': containers, 'Size': size, 'UniqueSize': size, 'ID': ident or 'sha256:' + repo}


class Sizes(unittest.TestCase):
    def test_docker_units(self):
        self.assertEqual(di.parse_size('1.5GB'), 1_500_000_000)
        self.assertEqual(di.parse_size('494.4MB'), 494_400_000)
        self.assertEqual(di.parse_size('5.311kB'), 5311)
        self.assertEqual(di.parse_size('0B'), 0)
        self.assertEqual(di.parse_size('N/A'), 0)


class Images(unittest.TestCase):
    def test_classes(self):
        self.assertEqual(di.classify_image(image('postgres', '16', containers='1'), True)[0], 'in-use')
        self.assertEqual(di.classify_image(image('<none>', '<none>'), True)[0], 'dangling')
        self.assertEqual(di.classify_image(image('horo-889-linux-fonts', 'local'), False)[0], 'local-build')
        self.assertEqual(di.classify_image(image('rust', '1-bookworm'), True)[0], 'public-pulled')
        self.assertEqual(di.classify_image(image('mcr.microsoft.com/playwright', 'v1'), True)[0], 'public-pulled')
        self.assertEqual(di.classify_image(image('quay.io/pypa/manylinux'), True)[0], 'public-pulled')

    def test_other_registries_are_not_re_pullable_without_credentials(self):
        for repo in ('ghcr.io/ai-agent-assembly/aa-gateway', 'us-east4-docker.pkg.dev/p/r/backend', 'registry.example.com:5000/x'):
            self.assertEqual(di.classify_image(image(repo), True)[0], 'private-pulled', repo)

    def test_in_use_wins_over_every_other_class(self):
        self.assertEqual(di.classify_image(image('<none>', '<none>', containers='2'), False)[0], 'in-use')
        self.assertEqual(di.classify_image(image('ubuntu', '24.04', containers='1'), True)[0], 'in-use')

    def test_a_local_build_is_never_public_even_with_a_public_looking_name(self):
        self.assertEqual(di.classify_image(image('debian', '12'), False)[0], 'local-build')

    def test_ownership_by_name(self):
        for name, owner in (('eridanus-validation-worker', 'Eridanus'), ('horologium-469-e2e-server', 'Horologium'),
                            ('horo-1578-recovery', 'Horologium'), ('fornax-db-backup', 'Fornax'), ('circinus-cc-host', 'Circinus'),
                            ('libra-control-plane', 'Libra'), ('ghcr.io/ai-agent-assembly/aa-gateway', 'AASM'),
                            ('us-east4-docker.pkg.dev/horonom-lab/fornax/backend', 'Fornax'), ('mystery', 'unattributed')):
            self.assertEqual(di.owner_of(name), owner, name)


class Volumes(unittest.TestCase):
    def test_classes_and_compose_owner(self):
        self.assertEqual(di.classify_volume({'Name': H1, 'Links': '1'})[0], 'attached')
        self.assertEqual(di.classify_volume({'Name': H1, 'Links': '0'})[0], 'anonymous')
        klass, owner = di.classify_volume({'Name': 'eridanus-horo-961-fix_postgres-data', 'Links': '0',
                                           'Labels': 'com.docker.compose.project=eridanus-horo-961-fix'})
        self.assertEqual((klass, owner), ('named', 'Eridanus'))
        self.assertEqual(di.classify_volume({'Name': 'cargo-reg-cache', 'Links': '0'}), ('named', 'unattributed'))


class Report(unittest.TestCase):
    DF = {'Images': [image('rust', '1', ident='r'), image('ubuntu', '24.04', containers='1', ident='u'),
                     image('ghcr.io/x/y', ident='g'), image('horo-1-local', 'l', ident='l'), image('<none>', '<none>', ident='d')],
          'Volumes': [{'Name': H1, 'Links': '0', 'Size': '40MB'}, {'Name': H2, 'Links': '1', 'Size': '40MB'},
                      {'Name': 'nda-x-target', 'Links': '0', 'Size': '7GB'}]}
    DIGESTS = {'r': True, 'u': True, 'g': True, 'l': False, 'd': False}

    def test_only_a_public_unused_pulled_image_gets_a_removal_line(self):
        report = di.build_report(self.DF, self.DIGESTS)
        self.assertEqual([c['command'] for c in report['removal_candidates']], [['docker', 'rmi', 'rust:1']])

    def test_volumes_never_get_a_removal_line(self):
        report = di.build_report(self.DF, self.DIGESTS)
        self.assertEqual(report['volumes']['anonymous']['count'], 1)
        self.assertEqual(report['volumes']['attached']['count'], 1)
        self.assertEqual(report['volumes']['named']['bytes'], 7_000_000_000)
        self.assertTrue(all(c['kind'] == 'image' for c in report['removal_candidates']))

    def test_cli_is_read_only_and_renders_both_forms(self):
        collector = lambda: (self.DF, self.DIGESTS)
        for argv in (['report'], ['report', '--json']):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(di.main(argv, collector=collector), 0)
            self.assertIn('docker rmi rust:1' if argv == ['report'] else '"removal_candidates"', out.getvalue())
        json.loads(out.getvalue())


if __name__ == '__main__':
    unittest.main()
