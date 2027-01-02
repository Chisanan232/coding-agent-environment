#!/usr/bin/env python3
"""SPE-216 / ADR 0017 revision 18: the python-gate class, the argv-shape rules that route pytest/mypy to it (or to light), and the
trust-file `class` field that makes the local-CI recorder classifiable. Every rule has a positive and a hostile case: the failure
direction that matters is a heavy command classified lighter than it is."""
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GIB = 2 ** 30


def load(name, file):
    spec = spec_from_file_location(name, ROOT / file)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cs = load('classify_step_pg', 'scripts/classify-step.py')
da = load('disk_admission_pg', 'scripts/disk-admission.py')
omg = load('owner_merge_gate_pg', 'scripts/owner-merge-gate.py')
NO_TRUST = '/nonexistent/trust.json'
RECORDER = str(ROOT / 'scripts' / 'owner-merge-local-ci.py')
RECORD = ['python3', RECORDER, 'record', '--repo', 'o/r', '--pr', '1', '--base', 'main', '--worktree', '/x']


class ClassDefinition(unittest.TestCase):
    def test_values_are_the_measured_peaks_with_at_least_a_4x_margin(self):
        spec = da.WORKLOAD_CLASSES['python-gate']
        mem = (spec['mem_base_mib'] + spec['mem_per_job_mib'] * spec['jobs']) * 2 ** 20
        self.assertGreaterEqual(mem, 4 * 473 * 10 ** 6)            # ES peak RSS 473 MB (7 processes)
        self.assertGreaterEqual(spec['disk_gib'] * GIB, 4 * 10 ** 9 * 1.0)   # ES tmp 1.0 GB
        self.assertGreaterEqual(spec['jobs'], 2)                   # 1.09 cores peak
        self.assertLess(mem, 6 * GIB)                              # strictly below build-crate (6 GiB)
        self.assertLess(spec['disk_gib'], da.WORKLOAD_CLASSES['build-crate']['disk_gib'])

    def test_no_exclusion_key_and_not_a_third_lane_or_cargo_class(self):
        fields, error = da.resolve_workload('python-gate', None, None, 4 * GIB, env={}, home='/h', cwd='/c', argv=['pytest'])
        self.assertIsNone(error)
        self.assertEqual(fields['class'], 'python-gate')
        self.assertEqual(fields['excl_keys'], [])                  # never a cargo-target:* or docker key, even with cargo_target defaulted on
        self.assertEqual(fields['mem_bytes'], 2 * GIB)
        self.assertEqual(fields['cpu_slots'], 2)
        self.assertNotIn('python-gate', da.GRANT_ENV)
        self.assertNotIn('python-gate', da.THIRD_LANE_CLASSES)

    def test_estimate_can_be_raised_never_lowered(self):
        self.assertIn('below', da.resolve_workload('python-gate', None, None, 3 * GIB, env={}, home='/h', cwd='/c', argv=['pytest'])[1])
        self.assertIn('below', da.resolve_workload('python-gate', 1, None, 4 * GIB, env={}, home='/h', cwd='/c', argv=['pytest'])[1])
        self.assertIsNone(da.resolve_workload('python-gate', 3, 4, 8 * GIB, env={}, home='/h', cwd='/c', argv=['pytest'])[1])

    def test_two_python_gates_do_not_exclude_each_other_or_a_cargo_job(self):
        py, _ = da.resolve_workload('python-gate', None, None, 4 * GIB, env={}, home='/h', cwd='/c', argv=['pytest'])
        cargo, _ = da.resolve_workload('build-crate', None, None, 10 * GIB, env={'CARGO_TARGET_DIR': '/t'}, home='/h', cwd='/c', argv=['cargo', 'test'])
        for other in (py, cargo):
            self.assertFalse({k for a in py['excl_keys'] for k in da.excl_identity(a)} & {k for b in other['excl_keys'] for k in da.excl_identity(b)})

    def test_classifier_orders_and_trust_file_classes_agree_with_the_gate(self):
        self.assertEqual(cs.LOCAL_CHECK_CLASSES, omg.LOCAL_CHECK_CLASSES)
        for name in cs.LOCAL_CHECK_CLASSES:
            self.assertIn(name, da.WORKLOAD_CLASSES)
            self.assertIn(name, cs.ORDER)
        self.assertLess(cs.ORDER['python-gate'], cs.ORDER['build-crate'])


class Shapes(unittest.TestCase):
    def kind(self, *argv, trust=NO_TRUST):
        out = cs.classify(list(argv), trust)
        return out['weight'], out['class']

    def test_the_python_gate_reason_says_it_takes_no_heavy_lane(self):
        """SPE-615: weight "heavy" means "goes through the admission queue"; the reason must not read as a Heavy-lane charge."""
        reason = cs.classify(['pytest'], NO_TRUST)['reason']
        self.assertIn('Normal tier', reason)
        self.assertIn('no Heavy lane', reason)
        self.assertNotIn('Normal tier', cs.classify(['cargo', 'build', '--workspace'], NO_TRUST)['reason'])

    def test_whole_suite_pytest_is_python_gate(self):
        for argv in (['pytest'], ['pytest', '-q'], ['pytest', 'tests'], ['pytest', 'tests/', '-x', '--tb=short'], ['python3', '-m', 'pytest'],
                     ['uvx', '--from', 'pytest==8.0.0', 'pytest'], ['uvx', '--python', '3.12', '--from', 'pytest==8.0.0', 'pytest', 'tests'],
                     ['timeout', '600', 'pytest', '-q'], ['pytest', '-k', 'a and b'], ['pytest', 'tests', 'scripts/x.py']):
            self.assertEqual(self.kind(*argv), ('heavy', 'python-gate'), argv)
        self.assertIs(cs.classify(['pytest'], NO_TRUST)['cargo'], False)       # heavy-run then declares --no-cargo-target

    def test_focused_pytest_on_explicit_files_or_node_ids_is_light(self):
        for argv in (['pytest', 'tests/test-a.py'], ['pytest', 'tests/a.py::T::t[p-1]', '-q'], ['pytest', '-xvs', 'a.py', 'b.py'],
                     ['python3', '-m', 'pytest', 'tests/a.py', '-k', 'x'], ['uvx', '--from', 'pytest==8.0.0', 'pytest', 'tests/a.py'],
                     ['pytest', '--co', '/Users/me/r/tests/a.py']):
            self.assertEqual(self.kind(*argv), ('light', 'light'), argv)

    def test_ruff_mypy_gitleaks_gh_are_light(self):
        for argv in (['ruff', 'check', 'scripts'], ['mypy', 'src'], ['mypy', '--strict', 'src', 'tests'], ['python3', '-m', 'mypy', '-p', 'pkg.sub'],
                     ['uvx', '--from', 'mypy==1.10.0', 'mypy', 'src'], ['gitleaks', 'detect'], ['gh', 'pr', 'view', '1']):
            self.assertEqual(self.kind(*argv), ('light', 'light'), argv)

    def test_hostile_or_odd_pytest_never_becomes_light_or_python_gate(self):
        for argv in (['pytest', '-p', 'cargo', 'tests/a.py'], ['pytest', '-pcargo', 'tests/a.py'], ['pytest', '-p=x'], ['pytest', '-n', 'auto', 'tests/a.py'], ['pytest', '-n', '8'],
                     ['pytest', '--cov=x;y', 'tests/a.py'], ['pytest', '--cov-report=foo'], ['pytest', '--numprocesses=auto'], ['pytest', '--', 'tests/a.py'], ['pytest', '--', '-pcargo'], ['pytest', '-c', 'x.ini', 'a.py'],
                     ['pytest', '--rootdir', '/', 'a.py'], ['pytest', '--maxf=1', 'a.py'], ['pytest', '--pyargs', 'pkg'], ['pytest', '-o', 'addopts=-pcargo'],
                     ['pytest', '../outside/a.py'], ['pytest', 'tests/a.py', '&&', 'cargo', 'build'], ['pytest', '&&', 'cargo', 'build'],
                     ['pytest', 'a.py;cargo build'], ['pytest', '$(cargo build)'], ['pytest', 'tests/a.py::t', '-k', '-pcargo'],
                     ['python3', '-m', 'pytest', '-p', 'cargo'], ['uvx', '--from', 'pytest==8.0.0', 'pytest', '-p', 'cargo']):
            self.assertEqual(self.kind(*argv), ('heavy', 'build-crate'), argv)

    def test_mid_path_dotdot_and_hostile_node_ids_fall_to_build_crate(self):
        for argv in (['pytest', 'tests/../../x.py'], ['pytest', 'a/../b.py'], ['mypy', 'src/../../x'],
                     ['pytest', 'a.py::t[$(x)]'], ['pytest', 'a.py::t[`x`]'], ['pytest', 'a.py::t[a b]'], ['pytest', 'a.py::t;x'],
                     ['pytest', 'a.py::t|x'], ['pytest', 'a.py::t>x'], ['pytest', 'a.py::t[a\'b]']):
            self.assertEqual(self.kind(*argv), ('heavy', 'build-crate'), argv)
        self.assertEqual(self.kind('pytest', 'a.py::t[p-1,x.y]'), ('light', 'light'))

    def test_uvx_with_extra_package_is_never_light_or_python_gate(self):
        base = ['uvx', '--from', 'pytest==8.0.0', '--with', 'maturin==1.0.0', 'pytest']
        for tail in ([], ['a.py'], ['tests'], ['a.py::t']):
            self.assertEqual(self.kind(*base, *tail), ('heavy', 'build-crate'), tail)
        self.assertEqual(self.kind('uvx', '--from', 'mypy==1.10.0', '--with', 'x==1', 'mypy', 'src'), ('heavy', 'build-crate'))
        self.assertEqual(self.kind('uvx', '--from', 'pytest==8.0.0', 'pytest', 'a.py'), ('light', 'light'))

    def test_hostile_or_odd_mypy_stays_build_crate(self):
        for argv in (['mypy', '--config-file', 'x.ini', 'src'], ['mypy', '--python-executable', '/x/py', 'src'], ['mypy', '--install-types', 'src'],
                     ['mypy', '--', 'src'], ['mypy'], ['mypy', '-p', 'a;b'], ['mypy', '../x'], ['mypy', '-c', 'import os'], ['mypy', 'src', '&&', 'cargo']):
            self.assertEqual(self.kind(*argv), ('heavy', 'build-crate'), argv)

    def test_wrappers_cannot_lower_a_gate(self):
        here = os.getcwd()
        empty = tempfile.mkdtemp()
        self.addCleanup(lambda: (os.chdir(here), os.rmdir(empty)))
        os.chdir(empty)                                                                              # no synced .venv here: uv run stays conservative
        self.assertEqual(self.kind('uv', 'run', 'pytest'), ('heavy', 'build-crate'))                 # uv run may sync/build first
        self.assertEqual(self.kind('uv', 'run', 'pytest', 'tests/a.py'), ('heavy', 'build-crate'))
        self.assertEqual(self.kind('uv', 'run', 'mypy', 'src'), ('heavy', 'build-crate'))
        self.assertEqual(self.kind('env', 'PYTEST_ADDOPTS=-pcargo', 'pytest'), ('heavy', 'build-crate'))
        self.assertEqual(self.kind('env', 'X=1', 'pytest', 'tests/a.py'), ('heavy', 'build-crate'))
        self.assertEqual(self.kind('X=1', 'mypy', 'src'), ('heavy', 'build-crate'))
        self.assertEqual(self.kind('env', 'X=1', 'uvx', '--from', 'pytest==8.0.0', 'pytest'), ('heavy', 'build-crate'))
        self.assertEqual(self.kind('env', '-i', 'pytest')[0], 'unknown')
        self.assertEqual(self.kind('./pytest', 'tests/a.py')[0], 'unknown')                          # a repo-local script sharing the name
        self.assertEqual(self.kind('uvx', 'pytest', 'tests/a.py')[0], 'unknown')                      # unpinned package

    def test_python_dash_c_is_never_classified_by_what_it_names(self):
        self.assertEqual(self.kind('python3', '-c', 'import pytest; pytest.main()')[0], 'unknown')
        self.assertEqual(self.kind('/usr/bin/python3', '-c', 'x')[0], 'unknown')

    def test_shell_chains_take_the_heaviest_segment(self):
        chain = lambda text: self.kind('bash', '-c', text)
        self.assertEqual(chain('cd /tmp && pytest tests/a.py && cargo build'), ('heavy', 'build-workspace'))
        self.assertEqual(chain('cd /tmp && pytest'), ('heavy', 'python-gate'))
        self.assertEqual(chain('cd /tmp && pytest -p cargo'), ('heavy', 'build-crate'))
        self.assertEqual(chain('pytest tests/a.py && ruff check .'), ('light', 'light'))
        self.assertEqual(chain('pytest | tee x')[0], 'unknown')

    def test_python_gate_is_below_build_crate_in_a_mixed_chain(self):
        self.assertEqual(self.kind('bash', '-c', 'pytest && cargo test -p one'), ('heavy', 'build-crate'))
        self.assertNotIn('cargo', cs.classify(['bash', '-c', 'pytest && cargo test -p one'], NO_TRUST))


class RecorderClass(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def trust(self, checks):
        path = os.path.join(self.dir.name, 'trust.json')
        with open(path, 'w') as handle:
            json.dump({'schema': 1, 'repos': {'o/r': {'checks': checks}}}, handle)
        return path

    def check(self, argv, **extra):
        return dict({'name': 'c%d' % abs(hash(tuple(argv))), 'argv': argv}, **extra)

    def kind(self, trust):
        out = cs.classify(RECORD, trust)
        return out['weight'], out['class']

    def test_wrapper_checks_are_unknown_without_a_class_and_python_gate_with_one(self):
        wrapper = ['/usr/bin/python3', '-c', 'import subprocess; subprocess.run(["pytest"])']
        self.assertEqual(self.kind(self.trust([self.check(wrapper)]))[0], 'unknown')
        self.assertEqual(self.kind(self.trust([self.check(wrapper, **{'class': 'python-gate'})])), ('heavy', 'python-gate'))
        mixed = self.trust([self.check(['git', 'diff', '--check']), self.check(wrapper, **{'class': 'python-gate'}), self.check(['ruff', 'check'])])
        self.assertEqual(self.kind(mixed), ('heavy', 'python-gate'))

    def test_a_declared_class_raises_but_never_lowers(self):
        self.assertEqual(self.kind(self.trust([self.check(['cargo', 'build', '--workspace'], **{'class': 'python-gate'})])), ('heavy', 'build-workspace'))
        self.assertEqual(self.kind(self.trust([self.check(['pytest'], **{'class': 'build-crate'})])), ('heavy', 'build-crate'))
        self.assertEqual(self.kind(self.trust([self.check(['pytest', '-p', 'cargo'], **{'class': 'python-gate'})])), ('heavy', 'build-crate'))

    def test_an_invalid_declared_class_refuses_the_whole_recorder_step(self):
        for bad in ('light', 'remote', 'maintenance', 'nonsense', None, 7, ['python-gate']):
            self.assertEqual(self.kind(self.trust([self.check(['pytest'], **{'class': bad})]))[0], 'unknown', bad)

    def test_absent_class_changes_nothing(self):
        self.assertEqual(self.kind(self.trust([self.check(['pytest'])])), ('heavy', 'python-gate'))
        self.assertEqual(self.kind(self.trust([self.check(['ruff', 'check'])])), ('light', 'light'))

    def test_the_gate_validator_accepts_the_field_and_keeps_the_recipe_hash(self):
        plain = {'schema': 1, 'repos': {'Chisanan232/r': {'checks': [{'name': 'py', 'argv': ['/usr/bin/python3', '-c', 'x']}]}}}
        declared = json.loads(json.dumps(plain))
        declared['repos']['Chisanan232/r']['checks'][0]['class'] = 'python-gate'
        a, b = omg.load_local_first(plain)['chisanan232/r'], omg.load_local_first(declared)['chisanan232/r']
        self.assertEqual(a['checks'], b['checks'])
        self.assertEqual(omg.local_first_recipe_sha256(a), omg.local_first_recipe_sha256(b))   # the class is scheduling-only, not evidence
        for bad in ('light', 'x', None, 3):
            broken = json.loads(json.dumps(declared))
            broken['repos']['Chisanan232/r']['checks'][0]['class'] = bad
            with self.assertRaises(ValueError):
                omg.load_local_first(broken)
        extra = json.loads(json.dumps(declared))
        extra['repos']['Chisanan232/r']['checks'][0]['extra'] = 1
        with self.assertRaises(ValueError):
            omg.load_local_first(extra)


if __name__ == '__main__':
    unittest.main()
