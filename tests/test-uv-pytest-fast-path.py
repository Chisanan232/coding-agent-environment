#!/usr/bin/env python3
"""SPE-615: `uv run pytest` with coverage and bounded xdist is the pure-Python Normal-tier gate when the project shows, read-only, that
uv has nothing to build and pytest has nothing hidden; every unknown, hidden or dangerous variant stays on the conservative build-crate."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import os
import sys
import tempfile
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location('classify_step_fast', ROOT / 'scripts/classify-step.py')
cs = module_from_spec(spec)
sys.modules[spec.name] = cs
spec.loader.exec_module(cs)
NO_TRUST = '/nonexistent/trust.json'
FAST = ('heavy', 'python-gate')
SLOW = ('heavy', 'build-crate')


class Project(unittest.TestCase):
    def project(self, pyproject='[project]\nname = "x"\ndependencies = ["requests"]\n', venv=True, lock=True, **files):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(root, ignore_errors=True))
        if pyproject is not None:
            (root / 'pyproject.toml').write_text(pyproject)
        if lock:
            (root / 'uv.lock').write_text('version = 1\n')
        if venv:
            (root / '.venv').mkdir()
            (root / '.venv' / 'pyvenv.cfg').write_text('home = /usr/bin\n')
            site = root / '.venv' / 'lib' / 'python3.12' / 'site-packages'
            site.mkdir(parents=True)
            future = __import__('time').time() + 60          # the installed packages are newer than the lock and pyproject
            os.utime(site, (future, future))
        for name, text in files.items():
            path = root / name.replace('__', '/')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        here = os.getcwd()
        os.chdir(root)
        self.addCleanup(lambda: os.chdir(here))
        return root

    def kind(self, *argv):
        out = cs.classify(list(argv), NO_TRUST)
        return out['weight'], out['class']


class FastPath(Project):
    def test_the_ordinary_full_suite_forms_are_the_normal_gate(self):
        self.project()
        for argv in (['uv', 'run', 'pytest'], ['uv', 'run', '--frozen', 'pytest', '-q'], ['uv', 'run', '--locked', 'pytest', 'tests'],
                     ['uv', 'run', '--no-sync', 'pytest', '--cov', '--cov-report=term-missing'],
                     ['uv', 'run', 'pytest', '--cov=pkg', '--cov-report=xml', '--cov-fail-under=80', '-n', '2'],
                     ['uv', 'run', 'pytest', '-n2', '--dist=loadscope', '-x'], ['uv', 'run', 'pytest', '--numprocesses=2', '--cov-branch']):
            self.assertEqual(self.kind(*argv), FAST, argv)

    def test_plain_pytest_also_takes_coverage_and_bounded_workers(self):
        self.assertEqual(self.kind('pytest', '--cov=pkg', '-n', '2'), FAST)
        self.assertEqual(self.kind('pytest', '--cov', '--cov-report=html'), FAST)

    def test_focused_files_stay_light_and_a_synced_project_keeps_them_light(self):
        self.project()
        self.assertEqual(self.kind('uv', 'run', 'pytest', 'tests/a.py'), ('light', 'light'))
        self.assertEqual(self.kind('uv', 'run', '--frozen', 'pytest', 'tests/a.py::T::t', '-n', '2'), ('light', 'light'))


class Conservative(Project):
    def test_unbounded_or_odd_workers_and_coverage_shapes(self):
        self.project()
        for argv in (['uv', 'run', 'pytest', '-n', 'auto'], ['uv', 'run', 'pytest', '-n', '5'], ['uv', 'run', 'pytest', '-n', '3'], ['uv', 'run', 'pytest', '-n4'], ['uv', 'run', 'pytest', '-n', '0'],
                     ['uv', 'run', 'pytest', '--numprocesses=logical'], ['uv', 'run', 'pytest', '-nauto'],
                     ['uv', 'run', 'pytest', '--cov=a;b'], ['uv', 'run', 'pytest', '--cov-report=lcov:/etc/x'],
                     ['uv', 'run', 'pytest', '--dist=each'], ['uv', 'run', 'pytest', '-p', 'xdist.plugin'],
                     ['uv', 'run', 'pytest', '--cov-fail-under=1000']):
            self.assertEqual(self.kind(*argv), SLOW, argv)

    def test_environment_changing_uv_flags_and_env_prefixes(self):
        self.project()
        for argv in (['uv', 'run', '--with', 'numpy', 'pytest'], ['uv', 'run', '--extra', 'dev', 'pytest'], ['uv', 'run', '--python', '3.12', 'pytest'],
                     ['uv', 'run', '--no-project', 'pytest'], ['uv', 'run', '--all-extras', 'pytest'], ['uv', 'run', '--isolated', 'pytest'],
                     ['env', 'X=1', 'uv', 'run', 'pytest'], ['X=1', 'uv', 'run', 'pytest'], ['uv', 'run', 'python', '-m', 'pytest'],
                     ['uv', 'run', 'mypy', 'src'], ['uv', 'run', 'ruff', 'check']):
            self.assertEqual(self.kind(*argv), SLOW, argv)

    def test_an_unsynced_project_may_make_uv_build_first(self):
        self.project(venv=False)
        self.assertEqual(self.kind('uv', 'run', 'pytest'), SLOW)
        self.project(lock=False)
        self.assertEqual(self.kind('uv', 'run', 'pytest'), SLOW)

    def test_heavy_test_dependencies_are_never_pure_python(self):
        for dep in ('testcontainers', 'docker', 'playwright', 'selenium', 'pytest-docker', 'maturin', 'torch'):
            self.project('[project]\nname = "x"\ndependencies = ["%s>=1"]\n' % dep)
            self.assertEqual(self.kind('uv', 'run', 'pytest'), SLOW, dep)

    def test_hidden_config_options_keep_the_conservative_class(self):
        for pyproject in ('[tool.pytest.ini_options]\naddopts = "-p cargo_plugin"\n', '[tool.pytest.ini_options]\naddopts = ["-q", "-c", "other.ini"]\n',
                          '[tool.pytest.ini_options]\naddopts = "--rootdir=/ tests"\n', '[tool.pytest.ini_options]\nplugins = ["x"]\n'):
            self.project(pyproject)
            self.assertEqual(self.kind('uv', 'run', 'pytest'), SLOW, pyproject)
        self.project('[project]\nname="x"\n', **{'pytest.ini': '[pytest]\naddopts = -p hidden\n'})
        self.assertEqual(self.kind('uv', 'run', 'pytest'), SLOW)
        self.project('[project]\nname="x"\n', **{'tox.ini': '[pytest]\naddopts = -o x=y\n'})
        self.assertEqual(self.kind('uv', 'run', 'pytest'), SLOW)
        self.project('[project]\nname="x"\n', **{'conftest.py': 'pytest_plugins = ["x"]\n'})
        self.assertEqual(self.kind('uv', 'run', 'pytest'), SLOW)

    def test_safe_config_addopts_are_accepted(self):
        self.project('[tool.pytest.ini_options]\naddopts = "-q --cov=pkg -n 2"\n')
        self.assertEqual(self.kind('uv', 'run', 'pytest'), FAST)
        self.project('[project]\nname="x"\n', **{'pytest.ini': '[pytest]\naddopts = -ra --strict-markers\n'})
        self.assertEqual(self.kind('uv', 'run', 'pytest'), FAST)

    def test_hidden_environment_variables(self):
        self.project()
        for name in ('PYTEST_ADDOPTS', 'PYTEST_PLUGINS'):
            with unittest.mock.patch.dict(os.environ, {name: '-p x'}):
                self.assertEqual(self.kind('uv', 'run', 'pytest'), SLOW, name)

    def test_unreadable_or_broken_config_fails_conservative(self):
        self.project('this is = not [valid toml')
        self.assertEqual(self.kind('uv', 'run', 'pytest'), SLOW)

    def test_native_pytest_table_is_read_like_ini_options(self):       # review M3
        for pyproject in ('[tool.pytest]\naddopts = "-p evilplug -n auto"\n', '[tool.pytest]\naddopts = ["-q", "-c", "x.ini"]\n',
                          '[tool.pytest]\nplugins = ["x"]\n'):
            self.project(pyproject)
            self.assertEqual(self.kind('uv', 'run', 'pytest'), SLOW, pyproject)
        self.project('[tool.pytest]\naddopts = "-q -n 2"\n')
        self.assertEqual(self.kind('uv', 'run', 'pytest'), FAST)

    def test_malformed_ini_fails_conservative_not_with_a_crash(self):   # review L1
        for name in ('tox.ini', 'setup.cfg', 'pytest.ini'):
            self.project('[project]\nname="x"\n', **{name: 'no section header\naddopts = -q\n'})
            self.assertEqual(self.kind('uv', 'run', 'pytest'), SLOW, name)

    def test_a_lock_newer_than_the_installed_packages_means_uv_would_sync(self):   # review L2
        root = self.project()
        past = __import__('time').time() - 3600
        os.utime(root / '.venv' / 'lib' / 'python3.12' / 'site-packages', (past, past))
        for argv in (['uv', 'run', 'pytest'], ['uv', 'run', '--frozen', 'pytest'], ['uv', 'run', '--locked', 'pytest']):
            self.assertEqual(self.kind(*argv), SLOW, argv)
        self.assertEqual(self.kind('uv', 'run', '--no-sync', 'pytest'), FAST)   # --no-sync never installs
        (root / '.venv' / 'lib' / 'python3.12' / 'site-packages').rmdir()
        self.assertEqual(self.kind('uv', 'run', 'pytest'), SLOW)

    def test_the_reason_names_what_made_it_conservative(self):
        self.project(venv=False)
        out = cs.classify(['uv', 'run', 'pytest'], NO_TRUST)
        self.assertIn('conservatively', out['reason'])


if __name__ == '__main__':
    unittest.main()
