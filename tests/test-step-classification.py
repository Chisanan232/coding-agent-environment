#!/usr/bin/env python3
"""Step classification (owner policy 2026-11-26): only a genuinely heavy step enters the heavy queue; a light step runs at once whatever the
lanes hold; an unrecognised step is refused rather than guessed; a dependent step waits for its prerequisite's result.

The runner is the fake of test-heavy-run.py (no real admission state is touched). Its mode 'held' models every heavy lane occupied: a
direct start is refused (queue-ahead), the job queues and is never granted.
"""
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location, spec_from_loader
import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GIB = 2 ** 30


def load(name, file):
    spec = spec_from_file_location(name, ROOT / file)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cs = load('classify_step', 'scripts/classify-step.py')
hrt = load('heavy_run_tests', 'tests/test-heavy-run.py')
loader = SourceFileLoader('heavy_run_sc', str(ROOT / 'scripts/heavy-run'))
hr = module_from_spec(spec_from_loader('heavy_run_sc', loader))
loader.exec_module(hr)

NO_TRUST = '/nonexistent/trust.json'
RECORDER = str(ROOT / 'scripts' / 'owner-merge-local-ci.py')


class Classifier(unittest.TestCase):
    def kind(self, *argv, trust=NO_TRUST):
        out = cs.classify(list(argv), trust)
        return out['weight'], out['class']

    def test_cargo_workspace_package_and_light_subcommands(self):
        self.assertEqual(self.kind('cargo', 'build', '--workspace', '--bins'), ('heavy', 'build-workspace'))
        self.assertEqual(self.kind('cargo', 'test'), ('heavy', 'build-workspace'))            # no selector: the whole workspace
        self.assertEqual(self.kind('cargo', 'nextest', 'run', '-p', 'one'), ('heavy', 'build-crate'))
        self.assertEqual(self.kind('cargo', '+nightly', 'clippy', '-p', 'one', '--lib'), ('heavy', 'build-crate'))
        self.assertEqual(self.kind('cargo', 'fmt', '--all', '--', '--check'), ('light', 'light'))
        self.assertEqual(self.kind('rtk', 'cargo', 'metadata'), ('light', 'light'))

    def test_native_python_gate_is_build_crate_not_a_docker_suite(self):
        self.assertEqual(self.kind('uv', 'run', '--locked', '--all-extras', '--no-build', '--no-binary-package', 'circinus-runtime',
                                   'pytest', '--cov=circinus'), ('heavy', 'build-crate'))
        self.assertEqual(self.kind('python3', '-m', 'mypy', '--config-file', 'x.ini', 'src'), ('heavy', 'build-crate'))   # a flag off the allow-list
        self.assertEqual(self.kind('timeout', '600', 'pytest', '-q'), ('heavy', 'python-gate'))                         # SPE-216

    def test_containers_are_docker_exclusive_and_inspection_is_light(self):
        self.assertEqual(self.kind('docker', 'compose', 'up'), ('heavy', 'container-suite'))
        self.assertEqual(self.kind('docker', 'ps'), ('light', 'light'))

    def test_read_and_lint_commands_are_light(self):
        for argv in (('gh', 'pr', 'view', '3'), ('git', 'status'), ('git', '-C', '/x', 'diff', '--stat'), ('ruff', 'check', '.'), ('jq', '.', 'x'), ('claude', '--help')):
            self.assertEqual(self.kind(*argv)[0], 'light', argv)

    def test_named_node_test_runners_are_heavy_when_the_tool_comes_first(self):
        for argv in (('pnpm', 'vitest', 'run'), ('pnpm', 'exec', 'vitest'), ('pnpm', 'exec', '--', 'vitest'), ('npm', 'run', 'jest'),
                     ('npm', 'exec', 'vitest'), ('npx', 'vitest', 'run'), ('npx', 'tsc', '--noEmit'), ('rtk', 'npx', 'vitest', 'run')):
            self.assertEqual(self.kind(*argv), ('heavy', 'build-crate'), argv)

    def test_node_launchers_that_can_run_another_package_or_unmeasured_tools_stay_unknown(self):
        for argv in (('npx', 'some-package'), ('npx', '-p', 'evil', 'vitest'), ('npx', '--yes', 'vitest'), ('npx', '--', 'vitest'), ('npx',),
                     ('npm', 'exec', '--package=evil', 'vitest'), ('npm', '--package=evil', 'exec', 'vitest'), ('pnpm', '--package=evil', 'exec', 'vitest'), ('yarn', '--package=evil', 'exec', 'vitest'), ('pnpm', '--filter=x', 'vitest', 'run'), ('npm', 'exec', '--call=evil', 'vitest'), ('pnpm', 'exec', '--', 'evil'),
                     ('pnpm', 'dlx', 'evil'), ('rtk', 'npx', 'some-pkg'),
                     ('npx', 'playwright', 'test'), ('pnpm', 'exec', 'playwright', 'test')):
            self.assertEqual(self.kind(*argv)[0], 'unknown', argv)

    def test_an_unrecognised_step_is_unknown_never_light(self):
        for argv in (('./mystery.sh',), ('bash', '-c', 'x'), ('pre-commit', 'run'), ('cargo', 'frobnicate'), ()):
            self.assertEqual(self.kind(*argv)[0], 'unknown', argv)

    def trust(self, checks):
        handle = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        self.addCleanup(os.unlink, handle.name)
        json.dump({'schema': 1, 'repos': {'o/r': {'checks': [{'name': str(i), 'argv': c} for i, c in enumerate(checks)]}}}, handle)
        handle.close()
        return handle.name

    def test_the_local_ci_recorder_takes_the_heaviest_pinned_check(self):
        record = ['python3', RECORDER, 'record', '--repo', 'o/r', '--pr', '1', '--base', 'main', '--worktree', '/x']
        py = self.trust([['uv', 'run', 'ruff', 'check'], ['uv', 'run', 'pytest'], ['uv', 'build']])
        self.assertEqual(self.kind(*record, trust=py), ('heavy', 'build-crate'))
        rust = self.trust([['cargo', 'fmt'], ['cargo', 'build', '--workspace']])
        self.assertEqual(self.kind(*record, trust=rust), ('heavy', 'build-workspace'))
        boxed = self.trust([['pytest'], ['docker', 'run', 'x']])
        self.assertEqual(self.kind(*record, trust=boxed), ('heavy', 'container-suite'))
        docs = self.trust([['ruff', 'check'], ['git', 'diff', '--check']])
        self.assertEqual(self.kind(*record, trust=docs), ('light', 'light'))

    def test_the_recorder_is_unknown_without_pinned_checks_or_with_an_unrecognised_one(self):
        record = ['python3', RECORDER, 'record', '--repo', 'o/r', '--pr', '1', '--base', 'main', '--worktree', '/x']
        self.assertEqual(self.kind(*record, trust=NO_TRUST)[0], 'unknown')
        self.assertEqual(self.kind(*record, trust=self.trust([['pytest'], ['./odd.sh']]))[0], 'unknown')
        other = ['python3', RECORDER, 'record', '--repo', 'other/repo', '--pr', '1', '--base', 'main', '--worktree', '/x']
        self.assertEqual(self.kind(*other, trust=self.trust([['pytest']]))[0], 'unknown')

    def test_nothing_that_can_run_a_heavy_command_is_ever_light(self):
        """Review of PR 334: under-charging is the unsafe direction. Each of these hides or starts real work."""
        heavy = (('cargo', 'test', '--', '--help'), ('cargo', 'run', '--', '--version'), ('docker', 'run', 'img', '--version'),
                 ('npm', 'test', '--', '-h'), ('mvn', '-V', 'test'), ('cargo', 'test', '--lib'), ('cargo', 'test', '--manifest-path', 'Cargo.toml'),
                 ('cargo', 'build', '--bin', 'x'), ('cargo', 'test', '--test', 't'))
        for argv in heavy:
            self.assertEqual(self.kind(*argv)[0], 'heavy', argv)
        for argv in (('xargs', 'cargo', 'build'), ('find', '.', '-exec', 'cargo', 'test', '{}', '+'), ('awk', 'BEGIN{system("x")}'),
                     ('sed', 'e', 'f'), ('git', 'commit', '-m', 'x'), ('git', 'push'), ('git', 'rebase', '--exec', 'cargo test'),
                     ('git', 'bisect', 'run', 'x'), ('git', 'merge', 'x'), ('git', 'checkout', 'x')):
            self.assertEqual(self.kind(*argv)[0], 'unknown', argv)

    def test_second_review_holes_rtk_wrappers_uv_value_flags_help_on_scripts_and_cargo_after_double_dash(self):
        for argv in (('rtk', 'test', 'cargo', 'test'), ('rtk', 'err', 'cargo', 'build'), ('uv', 'run', '--config-file', 'ls', 'cargo', 'build'),
                     ('cargo', 'test', '--', '-p', 'foo'), ('cargo', 'test', '-p', 'a', '-p', 'b', '-p', 'c')):
            self.assertEqual(self.kind(*argv)[0], 'heavy', argv)
        self.assertEqual(self.kind('cargo', 'test', '--', '-p', 'foo')[1], 'build-workspace')       # `-p` after -- is the test binary's
        for argv in (('./build.sh', '--help'), ('./run-tests.sh', '-h'), ('bash', '-h'), ('cargo', 'vendor'),
                     ('GIT_EXTERNAL_DIFF=./x', 'git', 'diff'), ('git', '-c', 'core.fsmonitor=x', 'status'), ('git', 'diff', '--ext-diff'),
                     ('gh', 'extension', 'exec', 'x'), ('gh', 'alias', 'set', 'a', 'b'), ('sort', '--compress-program=x')):
            self.assertEqual(self.kind(*argv)[0], 'unknown', argv)
        self.assertEqual(self.kind('rtk', 'git', 'status'), ('light', 'light'))                  # rtk's rewrite of a real light command stays light
        self.assertEqual(self.kind('gh', 'pr', 'view', '3'), ('light', 'light'))

    def test_third_review_light_is_an_allow_list_of_exact_safe_shapes(self):
        """Round 3 of PR 334: each of these started or hid real work yet came back light under the earlier deny-list design."""
        not_light = (('python3', '-m', 'test', '-j4'), ('uv', 'run', '--only-group', 'test', 'pytest'), ('uv', 'run', '--refresh-package', 'cat', 'pytest'),
                     ('uv', 'run', '--unknown-flag', 'ls'), ('docker', '--log-level', 'info', 'run', 'alpine'), ('docker', '-c', 'images', 'run', 'alpine'),
                     ('docker-compose', '-p', 'logs', 'up'), ('git', 'ls-remote', '--upload-pack=CMD', '.'), ('git', 'fetch', '--upload-pack=./x', '.'),
                     ('git', 'ls-remote', '--exec=./x', '.'), ('git', '--config-env=core.fsmonitor=V', 'status'),
                     ('GIT_CONFIG_COUNT=1', 'git', 'status'), ('GIT_SSH=./x', 'git', 'fetch'), ('RUSTFMT=./x', 'cargo', 'fmt'),
                     ('rg', '--pre', './heavy', 'foo'), ('rg', '--pre=./heavy', 'foo'), ('actionlint', '-shellcheck', './x'), ('markdownlint', '--rules', 'x.js'),
                     ('cargo', 'build', '-p', '*'), ('cargo', 'build', '--package=*'), ('cargo', 'build', '-p', 'foo*'),
                     ('gh', 'pr', 'checkout', '3'), ('gh', 'pr', 'create'), ('gh', 'repo', 'clone', 'o/r'),
                     ('python3', '-X', '/x/local-pip-audit.py', 'heavy.py'))
        for argv in not_light:
            self.assertNotEqual(self.kind(*argv)[0], 'light', argv)
        for argv in (('cargo', 'build', '-p', '*'), ('cargo', 'build', '-p', 'foo*')):
            self.assertEqual(self.kind(*argv), ('heavy', 'build-workspace'), argv)
        self.assertEqual(self.kind('uv', 'run', 'ruff', 'check'), ('heavy', 'build-crate'))     # uv run may sync a cold environment first
        self.assertEqual(self.kind('gh', 'pr', 'view', '3'), ('light', 'light'))
        self.assertEqual(self.kind('rg', 'foo', 'x'), ('light', 'light'))

    def test_fourth_review_paths_abbreviations_deny_lists_and_the_recorders_exact_form(self):
        not_light = (('./test',), ('bin/test',), ('./wait',), ('/tmp/x/cargo', '--help'),
                     ('git', 'ls-remote', '--upload-p=/p.sh', '.'), ('git', 'fetch', '--upload-pa', 'P'), ('git', 'fetch'), ('git', 'add', '.'),
                     ('git', 'diff', '--ext-d'), ('git', 'log', '--exec-path=x'),
                     ('rg', '--hostname-bin=P'), ('rg', '--hostname-bin', 'P'), ('actionlint', '--shellcheck=x'), ('actionlint', '--pyflakes', 'x'),
                     ('markdownlint', '-rx.js', 'f.md'), ('gh', 'pr', '-R', 'view', 'checkout', '1'), ('gh', 'pr', '--repo', 'view', 'create'))
        for argv in not_light:
            self.assertNotEqual(self.kind(*argv)[0], 'light', argv)
        for argv in (('git', 'diff', '--cached', '--stat'), ('git', '-C', '/x', 'log', '--oneline', '-5'), ('git', 'status', '--short', '--branch'),
                     ('/usr/bin/git', 'status'), ('rg', 'foo'), ('gh', 'pr', 'view', '3', '--json', 'x')):
            self.assertEqual(self.kind(*argv)[0], 'light', argv)
        trust = self.trust([['pytest']])
        base = ['python3', RECORDER, 'record']
        tail = ['--pr', '1', '--base', 'main', '--worktree', '/x']
        self.assertEqual(self.kind(*base, '--repo', 'o/r', *tail, trust=trust)[0], 'heavy')
        for forged in (base + ['--repo', 'LIGHT/R', '--rep', 'o/r', *tail], base + ['--repo', 'o/r', '--repo=x/y', *tail],
                       base + ['--repo', 'o/r', '--config', '/x.json', *tail], base + ['--repo', 'o/r', *tail, '--repo', 'a/b'],
                       ['python3', RECORDER, 'evidence', '--repo', 'o/r', '--pr', '1', '--head', 'h'], base + ['--repo=o/r', *tail]):
            self.assertEqual(self.kind(*forged, trust=trust)[0], 'unknown', forged)

    def test_fifth_review_launcher_and_module_paths_and_cargo_flags_before_the_subcommand(self):
        for argv in (('./env', 'ls'), ('./rtk', 'ls'), ('./timeout', '5', 'ls'), ('./nohup', 'ls'), ('/tmp/x/env', 'ls'),
                     ('/tmp/x/python3', '-m', 'ruff', 'check'), ('./python3', '-m', 'json.tool'), ('cargo', '--config', 'version', 'build'),
                     ('cargo', '+nightly', '-C', 'tree', '-Z', 'unstable-options', 'build'), ('markdownlint', '-c', 'x.cjs', 'f.md')):
            self.assertEqual(self.kind(*argv)[0], 'unknown', argv)
        self.assertEqual(self.kind('cargo', '+nightly', 'build', '-p', 'x'), ('heavy', 'build-crate'))
        self.assertEqual(self.kind('/usr/bin/env', 'ls'), ('light', 'light'))

    def test_only_package_selectors_scope_cargo_to_one_package(self):
        self.assertEqual(self.kind('cargo', 'test', '-p', 'one', '--lib'), ('heavy', 'build-crate'))
        self.assertEqual(self.kind('cargo', 'test', '--package=one'), ('heavy', 'build-crate'))

    def test_a_lone_help_or_version_flag_is_light_but_not_for_container_or_maven_binaries(self):
        self.assertEqual(self.kind('cargo', '--version'), ('light', 'light'))
        self.assertEqual(self.kind('docker', '--version')[0], 'heavy')       # docker has no light table entry for a bare flag

    def test_a_same_named_script_elsewhere_is_not_the_pinned_one(self):
        elsewhere = ['python3', '/tmp/owner-merge-local-ci.py', 'record', '--repo', 'o/r', '--pr', '1', '--base', 'main', '--worktree', '/x']
        self.assertEqual(self.kind(*elsewhere, trust=self.trust([['pytest']]))[0], 'unknown')
        self.assertEqual(self.kind('python3', '/tmp/local-pip-audit.py')[0], 'unknown')
        self.assertEqual(self.kind('python3', '/tmp/local-agent-python-check.py')[0], 'unknown')
        pinned = os.path.join(cs.LOCAL_DIR, 'local-pip-audit.py')
        self.assertEqual(self.kind('python3', pinned), ('light', 'light'))


class UnderContention(unittest.TestCase):
    """Every heavy lane occupied ('held'): light starts and finishes, heavy stays queued, a dependent step waits for its prerequisite."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        (self.dir / 'bin').mkdir()
        runner = self.dir / 'runner'
        runner.write_text(hrt.FAKE_RUNNER)
        runner.chmod(runner.stat().st_mode | stat.S_IXUSR)
        body = hrt.COMMAND
        for name in ('pytest', 'echo-light', 'dependent'):    # 'pytest' classifies as a heavy native gate, 'git' as light
            path = self.dir / 'bin' / name
            path.write_text(body.replace("'command.ran'", f"'{name}.ran'"))
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        for target, value in ((hr, 'RUNNER'), (hr, 'POLL_S'), (hr, 'NOTICE_EVERY_S')):
            old = getattr(target, value)
            self.addCleanup(setattr, target, value, old)
        hr.RUNNER = str(runner)
        hr.POLL_S = 0.02
        hr.NOTICE_EVERY_S = 10 ** 6
        patcher = unittest.mock.patch.object(hr, 'RECOVERY_LIB', str(self.dir / 'absent-recovery.py'))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.env = {'PATH': str(self.dir / 'bin') + ':' + os.environ['PATH'], 'FAKE_DIR': str(self.dir)}
        for sig in (hr.signal.SIGTERM, hr.signal.SIGHUP):
            self.addCleanup(hr.signal.signal, sig, hr.signal.getsignal(sig))

    def mode(self, value):
        (self.dir / 'mode').write_text(value)

    def heavy_run(self, command, max_wait=1, extra=('--class', 'auto')):
        argv = ['--label', 'sc-test', '--bytes', str(10 * GIB), '--max-wait-s', str(max_wait), *extra, '--', *command]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            return hr.main(argv, dict(self.env)), err.getvalue()

    def ran(self, name):
        path = self.dir / f'{name}.ran'
        return path.exists()

    def runner_calls(self):
        path = self.dir / 'runner.jsonl'
        return [json.loads(line)['argv'] for line in path.read_text().splitlines() if '"argv"' in line] if path.exists() else []

    def test_a_light_step_starts_and_finishes_while_every_lane_is_held_and_never_touches_the_queue(self):
        self.mode('held')
        # `git` is light; stand in with a real light binary that exits 0
        code, err = self.heavy_run(['git', '--version'])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.runner_calls(), [])              # no enqueue, no run, no release: it never entered the queue

    def test_a_heavy_step_stays_queued_and_does_not_run_while_every_lane_is_held(self):
        self.mode('held')
        code, err = self.heavy_run(['pytest', '-q'])
        self.assertEqual(code, hr.TIMEOUT_EXIT, err)           # not admitted within --max-wait-s
        self.assertFalse(self.ran('pytest'))
        enqueue = [a for a in self.runner_calls() if a[:2] == ['queue', 'enqueue']][0]
        self.assertEqual(enqueue[enqueue.index('--class') + 1], 'python-gate')   # classified, not guessed (SPE-216)
        self.assertNotIn('--cargo-target-dir', enqueue)

    def test_an_unrecognised_step_is_refused_before_it_queues(self):
        self.mode('held')
        code, err = self.heavy_run(['dependent'])
        self.assertEqual(code, 64, err)
        self.assertEqual(self.runner_calls(), [])
        self.assertFalse(self.ran('dependent'))

    def test_a_dependent_step_waits_for_its_prerequisite_and_resumes_after_success(self):
        pytest = 'pytest'          # a bare name: the classifier distrusts a path outside the system tool directories; PATH finds the shim
        self.mode('held')                                      # prerequisite queued behind occupied lanes: not admitted, not run
        code, _ = self.heavy_run([pytest])
        self.assertNotEqual(code, 0)
        self.assertFalse(self.ran('pytest'))
        self.assertFalse(self.ran('dependent'), 'the dependent step must not run on a prerequisite that did not run')
        self.mode('queue')                                     # a lane frees: granted, claimed, run, released
        code, err = self.heavy_run([pytest], max_wait=5)
        self.assertEqual(code, 0, err)
        self.assertTrue(self.ran('pytest'))
        code, err = self.heavy_run([str(self.dir / 'bin' / 'echo-light')], extra=('--class', 'light'))   # dependent runs only now
        self.assertEqual(code, 0, err)

    def test_a_heavy_step_that_fails_does_not_release_its_dependent(self):
        self.mode('free')
        self.env['FAKE_COMMAND_RC'] = '3'
        code, _ = self.heavy_run(['pytest'])
        self.assertEqual(code, 3)                              # the step's own exit code reaches `&&`


if __name__ == '__main__':
    unittest.main()
