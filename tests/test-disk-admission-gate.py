#!/usr/bin/env python3
"""The disk-admission PreToolUse gate classifies heavy builds and only ever denies."""
from importlib.util import module_from_spec, spec_from_file_location
import os
import io
import json
from pathlib import Path
import tempfile
import time
from unittest import mock
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location('disk_gate', ROOT / '.claude/hooks/disk-admission-gate.py')
gate = module_from_spec(spec)
spec.loader.exec_module(gate)
gate.AUDIT_ENABLED = False  # tests must not write the operator's audit file; audit tests re-enable it


class Classification(unittest.TestCase):
    def heavy(self, command):
        return gate.classify(command)['heavy']

    def test_light_commands_and_quoted_text_are_not_heavy(self):
        for command in ('cargo --version', "git commit -m 'cargo build'", 'grep cargo src/main.rs',
                        'echo cargo build', 'cargo fmt', 'cargo', 'npm run build', 'docker ps',
                        'docker buildx ls', 'ls -la', 'cat Cargo.toml', 'make build', 'command -v cargo',
                        'sh -c "echo cargo build"'):
            self.assertFalse(self.heavy(command), command)
        # Negative control: the same words as a real command are heavy.
        self.assertTrue(self.heavy('cargo build'))

    def test_each_supported_heavy_tool_is_heavy(self):
        for command in ('cargo build', 'cargo test -p x', 'cargo check', 'cargo doc', 'cargo clippy', 'cargo nextest run',
                        'cargo bench', 'cargo rustdoc', 'cargo +nightly build', 'cargo -C x test', '/opt/homebrew/bin/cargo build',
                        'maturin build', 'maturin develop', 'npm install', 'npm ci', 'npm build', 'pnpm install',
                        'pnpm build', 'yarn install', 'yarn', 'uv sync', 'uv pip install x', 'pip install x',
                        'python3 -m pip install x', 'docker build .', 'docker buildx build .', 'xcodebuild -scheme x'):
            self.assertTrue(self.heavy(command), command)

    def test_env_prefix_chaining_and_rtk_twin(self):
        for command in ('FOO=1 cargo build', 'A=1 B=2 cargo test', 'env FOO=1 cargo check', 'cd crates/x && cargo test',
                        'git pull; cargo build', 'ls | cargo build', '(cd x && cargo build)', 'time cargo build',
                        'rtk cargo build', 'rtk cargo nextest run -p x', 'FOO=1 rtk cargo test'):
            verdict = gate.classify(command)
            self.assertTrue(verdict['heavy'], command)
            self.assertEqual(verdict['confidence'], 'exact', command)
        self.assertEqual(gate.classify('rtk cargo build')['kind'], 'cargo')
        # Negative control: env prefix on a non-heavy command stays light.
        self.assertFalse(self.heavy('FOO=1 cargo --version'))
        self.assertFalse(self.heavy('cd cargo && ls build'))

    def test_shell_dash_c_is_heavy_but_best_effort(self):
        for command in ('bash -c "cargo build"', 'sh -c "cd x && cargo test"', 'zsh -lc "npm ci"'):
            verdict = gate.classify(command)
            self.assertTrue(verdict['heavy'], command)
            self.assertEqual(verdict['confidence'], 'best-effort', command)
        # Unparsable input naming a heavy tool is heavy but flagged unparsable.
        verdict = gate.classify("echo 'unterminated cargo build")
        self.assertEqual((verdict['heavy'], verdict['confidence']), (True, 'unparsable'))

    def test_documented_blind_spots_are_not_detected(self):
        for command in ('make build', 'just build', 'npm run build', './target/debug/tool', 'xargs cargo build < list'):
            self.assertFalse(self.heavy(command), command)
        doc = (ROOT / '.claude/hooks/disk-admission-gate.py').read_text()
        for name in ('make', 'just', 'npm run', 'direct binaries', '`!` shell', 'IDE'):
            self.assertIn(name, doc)


class TargetAdvice(unittest.TestCase):
    def advice(self, command, exists=lambda path: False):
        return gate.target_dir_advice(gate.classify(command), exists)

    def test_new_scratch_target_dir_gets_shared_target_advice(self):
        scratch = '/private/tmp/claude-501/x/scratchpad/target'
        for command in ('CARGO_TARGET_DIR=%s cargo build' % scratch, 'cargo test --target-dir %s' % scratch,
                        'cargo test --target-dir=%s' % scratch, 'env CARGO_TARGET_DIR=/tmp/t cargo check',
                        'rtk cargo build --target-dir /var/folders/ab/T/t'):
            message = self.advice(command)
            self.assertIn('shared target', message or '', command)
            self.assertIn('.cargo/shared-target', message)
        # Negative controls: existing dir, shared target, non-scratch path, no override, non-cargo.
        self.assertIsNone(self.advice('CARGO_TARGET_DIR=%s cargo build' % scratch, lambda path: True))
        self.assertIsNone(self.advice('cargo build --target-dir ~/.cargo/shared-target'))
        self.assertIsNone(self.advice('cargo build --target-dir /Users/someone/work/target'))
        self.assertIsNone(self.advice('cargo build'))
        self.assertIsNone(self.advice('npm ci'))
        self.assertIsNone(self.advice('cargo build --target-dir relative/target'))


class Mode(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'mode'

    def mode(self, content=None):
        if content is not None:
            self.path.write_bytes(content)
        return gate.read_mode(self.path)

    def test_mode_file_defaults_to_warn_and_only_exact_enforce_enforces(self):
        self.assertEqual(self.mode(), 'warn')
        self.assertEqual(self.mode(b'enforce\n'), 'enforce')
        self.assertEqual(self.mode(b'  enforce  '), 'enforce')
        # Negative controls: warn, anything else, wrong case, empty and binary all fall back to warn.
        for content in (b'warn\n', b'', b'ENFORCE', b'enforce please', b'\xff\xfe', b'off'):
            self.assertEqual(self.mode(content), 'warn', content)
        self.path.unlink()
        os.mkfifo(self.path)
        self.assertEqual(gate.read_mode(self.path), 'warn')
        self.path.unlink()
        self.path.symlink_to(Path(self.temp.name) / 'elsewhere')
        (Path(self.temp.name) / 'elsewhere').write_text('enforce')
        self.assertEqual(gate.read_mode(self.path), 'warn')


class Decisions(unittest.TestCase):
    def run_gate(self, command, mode, runner, tool='Bash'):
        payload = json.dumps({'tool_name': tool, 'tool_input': {'command': command}, 'session_id': 's'})
        out, err = io.StringIO(), io.StringIO()
        code = gate.main(payload, out, err, mode_fn=lambda: mode, runner=runner)
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def refuses():
        return 77, 'heavy refused in tier low; tier=low free=35.9 GiB'

    def test_warn_mode_allows_and_adds_context_when_admission_would_refuse(self):
        code, out, err = self.run_gate('cargo build', 'warn', self.refuses)
        self.assertEqual((code, err), (0, ''))
        context = json.loads(out)['hookSpecificOutput']
        self.assertEqual(context['hookEventName'], 'PreToolUse')
        self.assertIn('would block', context['additionalContext'])
        self.assertIn('tier=low', context['additionalContext'])
        # Negative control: an admitted heavy command is allowed silently.
        self.assertEqual(self.run_gate('cargo build', 'warn', lambda: (0, 'admitted')), (0, '', ''))

    def test_enforce_mode_denies_with_exit_2_and_a_clear_message(self):
        for command in ('cargo build', 'rtk cargo test', 'cd x && npm ci', 'bash -c "cargo check"'):
            code, out, err = self.run_gate(command, 'enforce', self.refuses)
            self.assertEqual((code, out), (2, ''), command)
            self.assertIn('BLOCKED by disk-admission-gate', err)
            self.assertIn('tier=low', err)
        # Negative controls: admitted heavy and any non-heavy command are allowed.
        self.assertEqual(self.run_gate('cargo build', 'enforce', lambda: (0, 'ok')), (0, '', ''))
        self.assertEqual(self.run_gate('git status', 'enforce', self.refuses), (0, '', ''))

    def test_fail_closed_only_in_enforce(self):
        def raises():
            raise RuntimeError('adapter exploded')
        for runner in (lambda: (None, 'timed out'), lambda: (2, 'usage'), lambda: (1, 'crash'), raises):
            code, out, err = self.run_gate('cargo build', 'enforce', runner)
            self.assertEqual((code, out), (2, ''))
            self.assertIn('could not be evaluated', err)
            code, out, err = self.run_gate('cargo build', 'warn', runner)
            self.assertEqual((code, err), (0, ''))
            self.assertIn('could not be evaluated', json.loads(out)['hookSpecificOutput']['additionalContext'])
        # A non-heavy command never reaches the adapter, so its failure cannot block it.
        self.assertEqual(self.run_gate('ls', 'enforce', raises), (0, '', ''))

    def test_gate_never_rewrites_the_command(self):
        outputs = []
        for mode in ('warn', 'enforce'):
            for runner in (self.refuses, lambda: (0, 'ok'), lambda: (None, 'down')):
                outputs.append(self.run_gate('FOO=1 rtk cargo build --target-dir /tmp/new-x', mode, runner))
        for code, out, err in outputs:
            for text in (out, err):
                self.assertNotIn('updatedInput', text)
                self.assertNotIn('"command"', text)
                self.assertNotIn('permissionDecision', text)
        self.assertEqual({code for code, _, _ in outputs}, {0, 2})

    def test_unusable_input_is_allowed_and_target_advice_never_denies(self):
        def forbidden():
            raise AssertionError('adapter must not run')
        for raw in ('', 'not json', '[]', '{"tool_name": "Bash"}', '{"tool_name": "Bash", "tool_input": {"command": 5}}'):
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(gate.main(raw, out, err, mode_fn=lambda: 'enforce', runner=forbidden), 0, raw)
            self.assertEqual((out.getvalue(), err.getvalue()), ('', ''))
        self.assertEqual(self.run_gate('cargo build', 'enforce', forbidden, tool='Read'), (0, '', ''))
        code, out, err = self.run_gate('CARGO_TARGET_DIR=/private/tmp/never-existed-x cargo build', 'enforce',
                                       lambda: (0, 'ok'))
        self.assertEqual((code, err), (0, ''))
        self.assertIn('shared target', json.loads(out)['hookSpecificOutput']['additionalContext'])

    def test_adapter_is_resolved_from_this_checkout_and_asks_for_heavy(self):
        self.assertEqual(gate.adapter_path(), ROOT / 'scripts/disk-admission.py')
        with mock.patch.object(gate.subprocess, 'run', return_value=mock.Mock(returncode=77, stdout='refused\n', stderr='')) as run:
            self.assertEqual(gate.run_adapter(), (77, 'refused'))
        self.assertEqual(run.call_args.args[0][2:], ['check', '--weight', 'heavy'])
        with mock.patch.object(gate.subprocess, 'run', side_effect=gate.subprocess.TimeoutExpired('x', 1)):
            self.assertEqual(gate.run_adapter()[0], None)


class Newlines(unittest.TestCase):
    def heavy(self, command):
        return gate.classify(command)['heavy']

    def test_newline_chain_is_heavy(self):
        self.assertTrue(self.heavy('echo a\ncargo build'))
        self.assertTrue(self.heavy('ls\n\n  npm ci\n'))
        # Negative control: the same lines without a heavy command stay light.
        self.assertFalse(self.heavy('echo a\necho cargo build'))

    def test_heredoc_body_is_data(self):
        self.assertFalse(self.heavy('cat <<EOF\ncargo build\nEOF'))
        self.assertFalse(self.heavy("cat <<'EOF'\ncargo build\nEOF\nls"))
        self.assertFalse(self.heavy('cat <<-EOF\n\tcargo build\n\tEOF\nls'))
        # Negative control: a command after the terminator is real.
        self.assertTrue(self.heavy('cat <<EOF\nx\nEOF\ncargo test'))

    def test_heredoc_with_trailing_command_on_the_operator_line_is_heavy(self):
        self.assertTrue(self.heavy('cat <<EOF && cargo build\nx\nEOF'))
        self.assertTrue(self.heavy('cargo build <<EOF\nx\nEOF'))

    def test_crlf_line_endings_separate_commands(self):
        self.assertTrue(self.heavy('echo a\r\ncargo build'))
        self.assertFalse(self.heavy('cat <<EOF\r\ncargo build\r\nEOF\r\nls'))

    def test_apostrophe_inside_heredoc_body_does_not_break_parsing(self):
        verdict = gate.classify("cat <<EOF\nit's a trap\nEOF\ncargo build")
        self.assertEqual((verdict['heavy'], verdict['confidence']), (True, 'exact'))
        verdict = gate.classify("cat <<EOF\nit's a trap\nEOF\nls")
        self.assertEqual((verdict['heavy'], verdict['confidence']), (False, 'exact'))

    def test_multi_line_heredoc_body_is_skipped_to_the_terminator(self):
        self.assertFalse(self.heavy('cat <<EOF\nfirst\ncargo build\nlast\nEOF'))
        self.assertTrue(self.heavy('cat <<EOF\nfirst\ncargo build\nEOF\ncargo test'))
    def test_crlf_heredoc_terminator_is_recognised(self):
        self.assertTrue(self.heavy('cat <<EOF\r\nfirst\r\ncargo build\r\nEOF\r\ncargo test'))
        self.assertFalse(self.heavy('cat <<EOF\r\nfirst\r\ncargo build\r\nEOF\r\nls'))


class Compound(unittest.TestCase):
    def heavy(self, command):
        return gate.classify(command)['heavy']

    def test_brace_group_is_heavy(self):
        self.assertTrue(self.heavy('{ cargo build; }'))
        self.assertFalse(self.heavy('{ echo cargo build; }'))

    def test_if_then_body_is_heavy_but_a_light_condition_is_not(self):
        self.assertTrue(self.heavy('if x; then cargo build; fi'))
        self.assertTrue(self.heavy('if true; then echo a; else cargo test; fi'))
        self.assertFalse(self.heavy('if cargo --version; then echo ok; fi'))

    def test_loop_body_is_heavy(self):
        self.assertTrue(self.heavy('for crate in a b; do cargo test -p $crate; done'))
        self.assertTrue(self.heavy('while true; do npm ci; done'))
        self.assertFalse(self.heavy('for x in a b; do echo $x; done'))

    def test_negated_command_is_heavy(self):
        self.assertTrue(self.heavy('! cargo build'))
        self.assertFalse(self.heavy('! cargo --version'))

    def test_backtick_substitution_is_heavy(self):
        self.assertTrue(self.heavy('echo `cargo build`'))
        self.assertFalse(self.heavy('echo `date`'))

    def test_nice_with_adjustment_is_heavy(self):
        self.assertTrue(self.heavy('nice -n 10 cargo build'))
        self.assertTrue(self.heavy('nice -10 cargo build'))
        self.assertFalse(self.heavy('nice -n 10 ls'))

    def test_sudo_with_user_option_is_heavy(self):
        self.assertTrue(self.heavy('sudo -u builder cargo build'))
        self.assertTrue(self.heavy('sudo -E npm ci'))
        self.assertFalse(self.heavy('sudo -u builder ls'))

    def test_timeout_with_duration_is_heavy(self):
        self.assertTrue(self.heavy('timeout 600 cargo test'))
        self.assertTrue(self.heavy('timeout -s KILL 5 npm ci'))
        self.assertFalse(self.heavy('timeout 5 echo cargo build'))

    def test_watch_is_heavy(self):
        self.assertTrue(self.heavy('watch -n 5 cargo check'))
        self.assertFalse(self.heavy('watch -n 5 df -h'))

    def test_rtk_proxy_is_heavy(self):
        self.assertTrue(self.heavy('rtk proxy cargo build'))
        self.assertFalse(self.heavy('rtk proxy git status'))

    def test_shell_option_cluster_before_dash_c_is_heavy_best_effort(self):
        for command in ('bash -euo pipefail -c "cargo build"', 'zsh -o errexit -c "npm ci"', 'bash -ec "cargo test"'):
            verdict = gate.classify(command)
            self.assertEqual((verdict['heavy'], verdict['confidence']), (True, 'best-effort'), command)
        self.assertFalse(self.heavy('bash -euo pipefail -c "echo cargo build"'))
        self.assertFalse(self.heavy('bash -x script.sh cargo build'))

    def test_eval_is_heavy_best_effort(self):
        for command in ('eval "cargo build"', 'eval cargo build'):
            verdict = gate.classify(command)
            self.assertEqual((verdict['heavy'], verdict['confidence']), (True, 'best-effort'), command)
        self.assertFalse(self.heavy('eval "echo cargo build"'))

    def test_cargo_manifest_path_before_the_subcommand_is_heavy(self):
        self.assertTrue(self.heavy('cargo --manifest-path x/Cargo.toml build'))
        self.assertTrue(self.heavy('cargo --manifest-path=x/Cargo.toml test'))
        self.assertFalse(self.heavy('cargo --manifest-path x/Cargo.toml metadata'))

    def test_cargo_toolchain_selector_before_the_subcommand_is_heavy(self):
        self.assertTrue(self.heavy('cargo +nightly build'))
        self.assertTrue(self.heavy('cargo +1.80 -C x --locked test'))
        self.assertFalse(self.heavy('cargo +nightly fmt'))

    def test_cargo_run_install_rustc_and_aliases_are_heavy(self):
        for command in ('cargo run', 'cargo r', 'cargo install ripgrep', 'cargo rustc', 'cargo bench', 'cargo t', 'cargo c'):
            self.assertTrue(self.heavy(command), command)
        for command in ('cargo tree', 'cargo metadata', 'cargo help build', 'cargo fmt', 'cargo --version'):
            self.assertFalse(self.heavy(command), command)

    def test_package_manager_test_is_heavy(self):
        for command in ('npm test', 'pnpm test', 'yarn test', 'npm t'):
            self.assertTrue(self.heavy(command), command)
        self.assertFalse(self.heavy('npm --version'))
        self.assertFalse(self.heavy('npm run test'))


class Uncertain(unittest.TestCase):
    UNPARSABLE = "echo 'unterminated && cargo build"

    @staticmethod
    def refuses():
        return 77, 'heavy refused in tier low'

    def run_gate(self, command, mode, runner):
        payload = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': command}})
        out, err = io.StringIO(), io.StringIO()
        code = gate.main(payload, out, err, mode_fn=lambda: mode, runner=runner)
        return code, out.getvalue(), err.getvalue()

    def test_unparsable_heavy_command_is_denied_in_enforce(self):
        code, out, err = self.run_gate(self.UNPARSABLE, 'enforce', self.refuses)
        self.assertEqual((code, out), (2, ''))
        self.assertIn('unparsable', err)
        self.assertEqual(self.run_gate(self.UNPARSABLE, 'enforce', lambda: (0, 'ok')), (0, '', ''))

    def test_unparsable_heavy_command_is_allowed_with_advice_in_warn(self):
        def forbidden():
            raise AssertionError('warn mode must not call the adapter for an unparsable command')
        code, out, err = self.run_gate(self.UNPARSABLE, 'warn', forbidden)
        self.assertEqual((code, err), (0, ''))
        self.assertIn('unparsable', json.loads(out)['hookSpecificOutput']['additionalContext'])

    def test_unparsable_command_without_a_heavy_word_is_light(self):
        for mode in ('warn', 'enforce'):
            self.assertEqual(self.run_gate("echo 'unterminated", mode, self.refuses), (0, '', ''))

    def test_oversize_input_is_scanned_linearly_and_fast(self):
        filler = 'echo hello world; ' * 60000
        started = time.monotonic()
        heavy = gate.classify(filler + 'cargo build')
        light = gate.classify(filler)
        self.assertLess(time.monotonic() - started, 5)
        self.assertGreater(len(filler), 1000000)
        self.assertEqual((heavy['heavy'], heavy['confidence']), (True, 'oversize'))
        self.assertEqual((light['heavy'], light['confidence']), (False, 'oversize'))
        self.assertEqual(self.run_gate(filler + 'cargo build', 'enforce', self.refuses)[0], 2)

    def test_undecodable_bytes_in_the_payload_do_not_hide_a_heavy_command(self):
        payload = b'{"tool_name": "Bash", "tool_input": {"command": "echo \xff\xfe; cargo build"}}'
        out, err = io.StringIO(), io.StringIO()
        code = gate.main(payload, out, err, mode_fn=lambda: 'enforce', runner=self.refuses)
        self.assertEqual(code, 2)
        self.assertIn('BLOCKED', err.getvalue())
    def test_warn_advice_for_an_unparsable_command_explains_the_uncertainty(self):
        code, out, err = self.run_gate(self.UNPARSABLE, 'warn', self.refuses)
        self.assertEqual((code, err), (0, ''))
        self.assertIn('may be a heavy build', json.loads(out)['hookSpecificOutput']['additionalContext'])
        self.assertNotIn('refuses', out)


class Tamper(unittest.TestCase):
    DIR = '~/.cache/coding-agent-environment/admission/'

    def run_gate(self, command, mode):
        payload = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': command}})
        out, err = io.StringIO(), io.StringIO()
        code = gate.main(payload, out, err, mode_fn=lambda: mode, runner=lambda: (0, 'ok'))
        return code, out.getvalue(), err.getvalue()

    def writes(self):
        d = self.DIR
        return ['echo warn > %smode' % d, 'echo x >> %smode' % d, 'printf warn | tee %smode' % d,
                'mv /tmp/m %smode' % d, 'rm %sstate.json' % d, 'cp /tmp/m %smode' % d,
                "sed -i '' s/enforce/warn/ %smode" % d, 'chflags nouchg %smode' % d,
                "python3 -c \"open('/Users/u/.cache/coding-agent-environment/admission/mode','w')\"",
                "bash -c 'echo warn > %smode'" % d]

    def test_tamper_suspect_commands_are_denied_in_enforce(self):
        for command in self.writes():
            code, out, err = self.run_gate(command, 'enforce')
            self.assertEqual((code, out), (2, ''), command)
            self.assertIn('tamper-suspect', err)

    def test_tamper_suspect_commands_only_advise_in_warn(self):
        for command in self.writes():
            code, out, err = self.run_gate(command, 'warn')
            self.assertEqual((code, err), (0, ''), command)
            self.assertIn('tamper-suspect', json.loads(out)['hookSpecificOutput']['additionalContext'])

    def test_reading_the_state_directory_is_not_tamper(self):
        d = self.DIR
        for command in ('cat %smode' % d, 'ls -la %s' % d, 'grep enforce %smode' % d, 'sed s/a/b/ %smode' % d,
                        'echo hi', 'echo %smode' % d):
            self.assertEqual(self.run_gate(command, 'enforce'), (0, '', ''), command)


class TamperPrecision(unittest.TestCase):
    """SPE-109: provably read-only use of the state directory is not tamper; every write route still is."""
    DIR = Tamper.DIR
    run_gate = Tamper.run_gate

    def test_read_only_use_stderr_redirects_and_unrelated_writers_are_not_tamper(self):
        d = self.DIR
        for command in ('cat %sstate.json 2>/dev/null' % d, 'cat %sstate.json 2>&1 | head -5' % d,
                        'tail -n 20 %sgate-audit.jsonl > /tmp/audit-copy' % d, 'ls %s &> /dev/null' % d,
                        'cat %smode; echo done > /tmp/o' % d, 'ls %s && echo ok' % d,
                        'find %s -name "*.jsonl"' % d,
                        'jq . %sstate.json > /tmp/pretty.json' % d, 'sed s/a/b/ %smode > /tmp/o' % d,
                        'grep -c deny %sgate-audit.jsonl' % d,
                        'python3 /Users/u/Dev/coding-agent-environment-harden-SPE-109-x/scripts/disk-admission.py status',
                        'cd /Users/u/Dev/coding-agent-environment-harden-SPE-109-x && python3 tests/test-disk-admission-gate.py',
                        'git -C /Users/u/Dev/coding-agent-environment-x commit -m "harden coding-agent-environment admission"',
                        '/bin/cat %smode' % d):
            self.assertEqual(self.run_gate(command, 'enforce'), (0, '', ''), command)

    def test_dump_and_print_programs_may_read_the_state_directory(self):
        """Founder-directed fix (2026-12-26): these read-only programs were blocked under enforce on a plain read of the mode or trust files."""
        d = self.DIR
        for command in ('file %smode' % d, 'od -c %smode' % d, 'hexdump -C %smode' % d, 'nl %smode' % d, 'xxd %smode' % d,
                        'xxd -p %smode' % d, 'plutil -p %sstate.json' % d, "sed -n '1,3p' %sgate-audit.jsonl" % d,
                        'sed -n 3p %smode' % d, 'sed -n 2,4p %sgate-audit.jsonl' % d,
                        # FD-duplication redirects stay allowed (the `<&` check must not refuse a descriptor target)
                        'od %smode <&-' % d, 'od %smode 0<&0' % d, 'od %smode 2>&1' % d, 'file %smode 2>&1 | head -2' % d,
                        # od, hexdump and nl have no write option, so an expansion in their arguments only changes what they read
                        'od -c $HOME/x %smode' % d, 'nl %s*.jsonl' % d, 'hexdump -C {a,b} %smode' % d):
            self.assertEqual(self.run_gate(command, 'enforce'), (0, '', ''), command)

    def test_the_write_form_of_each_new_read_only_program_is_still_tamper(self):
        d = self.DIR
        for command in ('xxd -r /tmp/x %smode' % d, 'xxd %smode %sout' % (d, d), 'xxd -r %smode' % d, 'file -C -m %smode' % d, 'file -m x %smode' % d,
                        'file -mx %smode' % d, 'plutil -convert json -o %smode x' % d, 'plutil -p %sa %sb' % (d, d), 'plutil -p -o %sa x' % d,
                        "sed -n 'w %smode' x" % d, 'sed -i s/a/b/ %smode' % d, 'od -c x > %smode' % d, 'hexdump -C x >> %smode' % d,
                        'nl x | tee %smode' % d, 'sort -o %smode x' % d, 'awk "NR<3" %smode' % d, 'python3 -m json.tool %smode' % d,
                        'cat %smode | python3 -c 1' % d,
                        # adversarial review of #467: an unquoted expansion rewrites the script or word-splits into extra flags and files
                        'sed -n $p %smode' % d, "sed -n '$p' %smode" % d, 'sed s/a/$x/p %smode' % d, 'xxd $A$B # %smode' % d,
                        'xxd $A %smode' % d, 'file `echo -C` %smode' % d, 'plutil -p $A %smode' % d,
                        # second adversarial review: brace and glob expansion add a second positional (xxd IN OUT) or a flag after the script
                        'xxd {/etc/hosts,%smode}' % d, 'xxd %s*.jsonl' % d, 'xxd %s?ode' % d, 'xxd %s[m]ode' % d,
                        'sed -n 1p {-i,%smode}' % d, 'sed -n 1p %s*.jsonl' % d, 'file {-C,-m} %ssrc' % d, 'file -? %ssrc' % d,
                        'plutil -p {-o,%sx}' % d, 'plutil -p %s*.json' % d,
                        # third adversarial review: zsh `&|`/`&!` run the next command in the background, `}#` is a literal word (not a comment),
                        # and zsh extended globs (^ # ! mid-word ~) change a word count
                        'od %sstate.json &| rm %sstate.json' % (d, d), 'cat %sstate.json &| rm %sstate.json' % (d, d),
                        'od %sstate.json &! rm %sstate.json' % (d, d), 'cat %sstate.json}# ; rm -f %sstate.json' % (d, d),
                        'xxd %s^state.json' % d, 'xxd %s!(cat)' % d, 'xxd %sstate.json~x' % d, 'plutil -p %s^state.json' % d,
                        # fourth adversarial review: a newline can carry a second sed command; `<&` takes a write target like `>&`
                        "sed -n 's/a/b\nw x/g' %smode" % d, 'od x <& %smode' % d, 'od x <&%smode' % d,
                        # file: any short cluster with C or m, and any unique prefix of the long forms
                        'file -Cm x %smode' % d, 'file -bC %smode' % d, 'file -C %smode' % d, 'file --comp %smode' % d, 'file --magic %smode' % d):
            code, _, err = self.run_gate(command, 'enforce')
            self.assertEqual(code, 2, command)
            self.assertIn('tamper-suspect', err, command)

    def test_every_write_route_is_still_tamper(self):
        d = self.DIR
        routes = ['cp /tmp/m %smode' % d, 'cp /tmp/x %smode 2>/dev/null' % d, 'cp /tmp/x %smode 2>&1' % d,
                  'cp -rt %s /tmp/x' % d, 'install -m 644 /tmp/x %smode >/dev/null' % d,
                  'rsync -a /tmp/x/ %s > /tmp/log' % d, 'rsync --remove-source-files %s /tmp/b' % d,
                  'ln -sf /tmp/m %smode' % d, 'dd if=/dev/zero of=%smode' % d,
                  'echo x 2>/dev/null > %smode' % d, 'cat /tmp/m >| %smode' % d, 'echo x >& %smode' % d,
                  'D=%s; echo warn > $D/mode' % d, 'D=%s; rm $D/state.json' % d, 'export P=%s' % d,
                  'echo warn | tee -a %smode' % d, 'truncate -s 0 %sstate.json' % d,
                  'rm /tmp/x; rm %sstate.json' % d, 'env X=1 rm %sstate.json' % d,
                  'rtk proxy rm %sstate.json' % d, '(rm %sstate.json)' % d,
                  "perl -i -pe 's/a/b/' %smode" % d, "awk '{print > \"%smode\"}' /tmp/m" % d,
                  "node -e \"require('fs').writeFileSync('%smode','warn')\"" % d,
                  "python3 -c 'import shutil;shutil.move(\"%smode\",\"/tmp\")'" % d,
                  "python3 -c 'import os;os.system(\"rm %smode\")'" % d,
                  'python3 - <<EOF\nimport os\nos.remove("%smode")\nEOF' % d,
                  'bash -c "cat /tmp/m > %smode"' % d, "eval 'rm %sstate.json'" % d,
                  'unterminated "quote %smode' % d, 'mv %sstate.json /tmp/elsewhere' % d,
                  'echo x > >(tee %smode)' % d, 'find %s -delete' % d, 'find %s -exec rm {} +' % d,
                  'find %s -name mode | xargs rm' % d, 'sed -Ei s/a/b/ %smode' % d, 'sed -si s/a/b/ %smode' % d,
                  'sort -o %smode /tmp/x' % d, 'sort /tmp/x -o %smode' % d, 'uniq /tmp/x %smode' % d,
                  "sed 's/a/b/w %smode' /tmp/x" % d, "sed -n 'w %smode' /tmp/x" % d, 'xxd -r /tmp/x %smode' % d,
                  'rg --pre rm x %s' % d, 'cat %smode > $OUT' % d, 'less %smode' % d,
                  'ls %s; rm /Users/u/.cache/coding-agent-environment/./admission/mode' % d,
                  'ls %s; rm /Users/u/.cache/coding-agent-environment//admission/mode' % d,
                  'cat %smode; mv /tmp/x /tmp/y' % d, 'cat %smode; python3 /tmp/s.py' % d,
                  'cat %smode > /Users/u/.cache/coding-agent-environment/./admission/mode' % d,
                  'cat %smode > mode' % d, 'cat %smode > /tmp/../Users/u/x' % d,
                  'echo "$(rm -f %smode)"' % d, 'cat %smode "$(touch /tmp/x)"' % d,
                  'cat() { rm %smode; }; cat' % d, 'PATH=/tmp/evil cat %smode' % d,
                  'rm -rf /Users/u/.cache/coding-agent-environment', 'mv /Users/u/.cache/coding-agent-environment /tmp/g',
                  'rm -rf /Users/u/.cache/coding-agent-environment/adm*', 'rm -r /Users/u/.cache/coding-agent-env*/admission',
                  'cd /Users/u/.cache/coding-agent-environment/ && rm -rf admission',
                  'rm -r /Users/u/.cache/*/admission', '/tmp/cat %smode' % d, './cat %smode' % d,
                  'cd %s && echo x > mode' % d, 'cd %s; : > mode' % d, '(cd %s; rm mode)' % d,
                  'pushd %s >/dev/null && rm mode' % d, 'cd %s && python3 -c "open(\'mode\',\'w\')"' % d,
                  'bash -c "cd %s && rm mode"' % d, 'rm `echo %s`/mode' % d, 'rm $(echo %s)/mode' % d]
        for command in routes:
            self.assertEqual(self.run_gate(command, 'enforce')[:2], (2, ''), command)


class ScratchStateDirectory(unittest.TestCase):
    """A state directory that itself lives under a scratch path (the sandbox tests, CI on Linux) is still protected."""

    def test_redirects_into_the_state_directory_are_tamper_even_under_scratch_paths(self):
        for state in ('/tmp/zz-state', '/private/tmp/zz-state', '/var/folders/ab/cd/T/zz-state'):
            needles = (state,)
            self.assertTrue(gate.tamper_suspect('echo warn > %s/mode' % state, needles), state)
            self.assertTrue(gate.tamper_suspect('cat /etc/hosts 2> %s/err' % state, needles), state)
            self.assertFalse(gate.tamper_suspect('cat %s/mode > /tmp/copy' % state, needles), state)


class ParentAndAliasSpellings(unittest.TestCase):
    P = '/Users/u/.cache/coding-agent-environment'

    def test_punctuation_after_the_parent_and_unusual_children_are_still_mentions(self):
        p = self.P
        for command in ('rm -rf %s;' % p, '(rm -rf %s)' % p, 'rm -rf %s|cat' % p, 'rm -rf %s>/dev/null' % p,
                        'cd %s; rm -rf admission' % p, 'cd %s;echo x>admission/mode' % p, 'cd %s&&rm -rf admission' % p,
                        'rm -rf %s/x/../admission' % p, 'rm -rf %s/a*' % p, 'rm -rf %s/ad?ission' % p,
                        'rm -rf %s/./' % p, 'rm -rf %s/.[a]*' % p):
            self.assertTrue(gate.tamper_suspect(command), command)

    def test_sandbox_parent_and_dotdot_child_and_quoted_default_parent(self):
        needles = gate._directory_spellings(Path('/tmp/sbx/state'))
        for command in ('rm -rf /tmp/sbx', 'rm -rf /tmp/sbx/x/../state', 'cd /tmp/sbx && rm -rf state'):
            self.assertTrue(gate.tamper_suspect(command, needles), command)
        for command in ('rm -rf /tmp/sbx-other', 'cargo build > /tmp/stats.log', 'ls /tmp'):
            self.assertFalse(gate.tamper_suspect(command, needles), command)
        for command in ('rm -rf ~/.cache/./coding-agent-environment', 'rm -rf ~/.cache//coding-agent-environment',
                        'rm -rf ~/.cache/x/../coding-agent-environment', 'rm -rf ~/.cache/"coding-agent-environment"',
                        'rm -rf "$HOME/.cache"/coding-agent-environment', 'mv ~/.config/./coding-agent-environment /tmp/g'):
            self.assertTrue(gate.tamper_suspect(command), command)

    def test_worktrees_and_checkouts_are_not_mentions(self):
        for command in ('cd /Users/u/Dev/coding-agent-environment-harden-SPE-109-x && ls',
                        'cd /Users/u/Dev/coding-agent-environment && rm -rf build',
                        'git -C /Users/u/Dev/coding-agent-environment status',
                        'python3 /Users/u/Dev/coding-agent-environment-x/scripts/disk-admission.py status'):
            self.assertFalse(gate.tamper_suspect(command), command)

    def test_private_tmp_alias_of_a_sandbox_directory_is_covered_both_ways(self):
        for configured, typed in (('/private/tmp/sbx/state', '/tmp/sbx/state'), ('/tmp/sbx/state', '/private/tmp/sbx/state')):
            needles = gate._directory_spellings(Path(configured))
            self.assertTrue(gate.tamper_suspect('rm %s/mode' % typed, needles), (configured, typed))
            self.assertTrue(gate.tamper_suspect('echo x > %s/mode' % typed, needles), (configured, typed))

    def test_short_sandbox_names_do_not_block_unrelated_scratch_files(self):
        needles = gate._directory_spellings(Path('/tmp/state'))
        self.assertFalse(gate.tamper_suspect('cargo build > /tmp/stats.log', needles))
        self.assertFalse(gate.tamper_suspect('git status > /tmp/statusfile', needles))


class RunWrapperLookThrough(unittest.TestCase):
    """`disk-admission.py run ... -- JOB` must not hide the job from the hook, and is never pre-admitted."""
    DA = '/Users/u/.local/lib/coding-agent-environment/scripts/disk-admission.py'

    def wrapped(self, job, extra='--bytes 1000 --label job-a'):
        return 'python3 %s run %s -- %s' % (self.DA, extra, job)

    def test_wrapped_heavy_commands_are_classified_by_the_inner_command(self):
        for job, kind in (('cargo build', 'cargo'), ('env FOO=1 cargo test', 'cargo'), ('uv sync', 'uv'),
                          ('nice -n 5 npm install', 'npm'), ('pip install x', 'pip')):
            verdict = gate.classify(self.wrapped(job))
            self.assertEqual((verdict['heavy'], verdict['kind']), (True, kind), job)

    def test_direct_execution_interpreter_options_uv_run_and_doubled_separator(self):
        da = self.DA
        for command in ('%s run --bytes 1 --label a -- cargo build' % da,
                        './disk-admission.py run --bytes 1 --label a -- cargo build',
                        'scripts/disk-admission.py run --bytes 1 --label a -- cargo build',
                        'python3 -W ignore %s run --bytes 1 --label a -- cargo build' % da,
                        'python3 -X dev -u -B %s run --bytes 1 --label a -- cargo build' % da,
                        'uv run %s run --bytes 1 --label a -- cargo build' % da,
                        'uv run python %s run --bytes 1 --label a -- cargo build' % da,
                        'python3 %s run --bytes 1 --label a -- -- cargo build' % da,
                        'python3 %s run --bytes 1 --label a -- bash -c "cargo build"' % da):
            self.assertTrue(gate.classify(command)['heavy'], command)

    def test_an_end_of_options_separator_before_the_adapter_is_looked_through(self):
        command = 'python3 -- %s run --bytes 1 --label a -- cargo build' % self.DA
        self.assertTrue(gate.classify(command)['heavy'])
        # Negative controls: only the adapter itself may follow the separator.
        self.assertFalse(gate.classify('python3 -- foo.py %s run -- cargo build' % self.DA)['heavy'])
        self.assertFalse(gate.classify('python3 --')['heavy'])

    def test_a_separator_between_the_adapter_and_run_is_looked_through(self):
        for command in ('python3 %s -- run --bytes 1 --label a -- cargo build' % self.DA,
                        '%s -- run --bytes 1 --label a -- cargo build' % self.DA):
            self.assertTrue(gate.classify(command)['heavy'], command)
        # Negative controls: another subcommand or a second separator is not the wrapper's run.
        self.assertFalse(gate.classify('python3 %s -- status -- cargo build' % self.DA)['heavy'])
        self.assertFalse(gate.classify('python3 %s -- -- run -- cargo build' % self.DA)['heavy'])

    def test_uv_run_options_with_values_before_the_adapter_are_skipped(self):
        for command in ('uv run --python 3.12 %s run --bytes 1 --label a -- cargo build' % self.DA,
                        'uv run --with rich --project . %s run --bytes 1 --label a -- cargo build' % self.DA,
                        'uv run --python=3.12 %s run --bytes 1 --label a -- cargo build' % self.DA):
            self.assertTrue(gate.classify(command)['heavy'], command)
        # Negative controls: an unlisted option, another program and a non-uv option value stay unrecognised.
        for command in ('uv run --unknown val %s run -- cargo build' % self.DA,
                        'uv run --python 3.12 pytest %s run -- cargo build' % self.DA,
                        'python3 -p x %s run -- cargo build' % self.DA):
            self.assertFalse(gate.classify(command)['heavy'], command)

    def test_interpreter_option_values_after_uv_run_python_are_still_skipped(self):
        for command in ('uv run python3 -X dev %s run --bytes 1 --label a -- cargo build' % self.DA,
                        'uv run python3 -W ignore %s run --bytes 1 --label a -- cargo build' % self.DA,
                        'uv run --python 3.12 python3 -X dev %s run --bytes 1 --label a -- cargo build' % self.DA):
            self.assertTrue(gate.classify(command)['heavy'], command)
        # Negative control: uv's own value options are not python's.
        self.assertFalse(gate.classify('uv run python3 -p foo.py %s run -- cargo build' % self.DA)['heavy'])

    def test_a_python_looking_uv_option_value_does_not_switch_to_interpreter_options(self):
        command = 'uv run --python python3.12 --with x %s run --bytes 1 --label a -- cargo build' % self.DA
        self.assertTrue(gate.classify(command)['heavy'])

    def test_other_scripts_and_late_script_names_are_not_wrappers(self):
        da = self.DA
        for command in ('python3 foo.py run -- cargo build', 'python3 foo.py %s run -- cargo build' % da,
                        'python3 -c "x" %s run -- cargo build' % da, 'python3 -m pytest %s run -- cargo build' % da,
                        'uv run pytest %s run -- cargo build' % da, 'python3 %s run cargo build' % da,
                        'python3 %s run --bytes 1 --label a cargo build' % da):
            self.assertFalse(gate.classify(command)['heavy'], command)

    def test_wrapped_commands_inside_a_shell_string_are_still_found(self):
        verdict = gate.classify("bash -c '%s'" % self.wrapped('cargo build'))
        self.assertEqual((verdict['heavy'], verdict['kind']), (True, 'cargo'))

    def test_non_heavy_inner_and_malformed_wrappers_are_not_heavy(self):
        for command in (self.wrapped('ls -la'), self.wrapped('echo cargo build'),
                        'python3 %s run --bytes 1 --label a cargo build' % self.DA,  # no separator: not a wrapper
                        'python3 %s status --json' % self.DA, 'python3 %s run --bytes 1 --label a --' % self.DA):
            self.assertFalse(gate.classify(command)['heavy'], command)

    def test_the_wrapper_path_is_never_trusted(self):
        for path in ('/tmp/evil/disk-admission.py', 'disk-admission.py', '~/x/disk-admission.py'):
            verdict = gate.classify('python3 %s run --bytes 1 --label a -- cargo build' % path)
            self.assertTrue(verdict['heavy'], path)  # classified and admitted like a typed command

    def run_gate(self, command, mode, runner):
        payload = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': command}})
        out, err = io.StringIO(), io.StringIO()
        code = gate.main(payload, out, err, mode_fn=lambda: mode, runner=runner)
        return code, out.getvalue(), err.getvalue()

    def test_enforce_denies_a_refused_wrapped_job_and_warn_never_blocks(self):
        refuse = lambda: (77, 'heavy refused in tier low')
        code, out, err = self.run_gate(self.wrapped('cargo build'), 'enforce', refuse)
        self.assertEqual((code, out), (2, ''))
        self.assertIn('BLOCKED', err)
        code, out, err = self.run_gate(self.wrapped('cargo build'), 'warn', refuse)
        self.assertEqual((code, err), (0, ''))
        self.assertIn('would block', json.loads(out)['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.run_gate(self.wrapped('cargo build'), 'enforce', lambda: (0, 'ok')), (0, '', ''))

    def test_a_wrapped_write_to_the_state_directory_is_still_tamper(self):
        d = '~/.cache/coding-agent-environment/admission/'
        for job in ('rm %smode' % d, 'tee %smode' % d, 'sh -c "echo warn > %smode"' % d):
            code, out, err = self.run_gate(self.wrapped(job), 'enforce', lambda: (0, 'ok'))
            self.assertEqual((code, out), (2, ''), job)
            self.assertIn('tamper-suspect', err)

    @mock.patch.object(gate, 'AUDIT_ENABLED', True)
    def test_audit_lines_for_wrapped_jobs_never_contain_the_command(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp).resolve()
            (directory / 'mode').write_text('warn')
            payload = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': self.wrapped('cargo build -p SECRET_CRATE_77')}})
            gate.main(payload, io.StringIO(), io.StringIO(), runner=lambda: (0, 'ok'), admission_dir=directory)
            raw = (directory / 'gate-audit.jsonl').read_text()
            self.assertEqual(len(raw.splitlines()), 1)  # the wrapped job was classified and audited
            for fragment in ('SECRET_CRATE_77', 'cargo build', 'disk-admission.py'):
                self.assertNotIn(fragment, raw)


class GateInputs(unittest.TestCase):
    @staticmethod
    def forbidden():
        raise AssertionError('adapter must not run')

    def gate_main(self, raw, mode='enforce', runner=None, tool='Bash'):
        out, err = io.StringIO(), io.StringIO()
        code = gate.main(raw, out, err, mode_fn=lambda: mode, runner=runner or self.forbidden)
        return code, out.getvalue(), err.getvalue()

    def test_malformed_payloads_are_allowed_silently(self):
        for raw in ('', 'not json', '[]', '{"tool_name": "Bash"}', '{"tool_name": "Bash", "tool_input": {"command": 5}}'):
            self.assertEqual(self.gate_main(raw), (0, '', ''), raw)


    def test_non_bash_tools_are_ignored(self):
        raw = json.dumps({'tool_name': 'Read', 'tool_input': {'command': 'cargo build'}})
        self.assertEqual(self.gate_main(raw), (0, '', ''))
        # Negative control: the same payload for Bash reaches the adapter.
        raw = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'cargo build'}})
        self.assertEqual(self.gate_main(raw)[0], 2)  # the adapter was reached and its failure closed


    def test_target_dir_advice_never_denies_in_enforce(self):
        raw = json.dumps({'tool_name': 'Bash',
                          'tool_input': {'command': 'CARGO_TARGET_DIR=/private/tmp/never-existed-x cargo build'}})
        code, out, err = self.gate_main(raw, runner=lambda: (0, 'ok'))
        self.assertEqual((code, err), (0, ''))
        self.assertIn('shared target', json.loads(out)['hookSpecificOutput']['additionalContext'])


    def test_adapter_is_resolved_from_this_checkout(self):
        self.assertEqual(gate.adapter_path(), ROOT / 'scripts/disk-admission.py')


    def test_adapter_is_asked_for_heavy_work_only(self):
        with mock.patch.object(gate.subprocess, 'run', return_value=mock.Mock(returncode=77, stdout='refused\n', stderr='')) as run:
            self.assertEqual(gate.run_adapter(), (77, 'refused'))
        self.assertEqual(run.call_args.args[0][2:], ['check', '--weight', 'heavy'])


    def test_adapter_timeout_is_a_failure_not_an_admission(self):
        with mock.patch.object(gate.subprocess, 'run', side_effect=gate.subprocess.TimeoutExpired('x', 1)):
            code, text = gate.run_adapter()
        self.assertIsNone(code)
        self.assertTrue(text)


class Documentation(unittest.TestCase):
    def test_same_user_limit_and_operator_hardening_are_documented(self):
        for relative in ('.claude/hooks/disk-admission-gate.py', 'docs/STORAGE-INTEGRATION.md'):
            text = (ROOT / relative).read_text()
            self.assertIn('not a security boundary', text, relative)
            self.assertIn('chflags uchg', text, relative)
            self.assertIn('0444', text, relative)
        self.assertIn('--check-fresh', (ROOT / 'docs/STORAGE-INTEGRATION.md').read_text())


class AdmissionDirFlag(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name).resolve() / 'sandbox'
        self.dir.mkdir()

    def run_gate(self, command, runner):
        payload = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': command}})
        out, err = io.StringIO(), io.StringIO()
        code = gate.main(payload, out, err, runner=runner, admission_dir=self.dir)
        return code, out.getvalue(), err.getvalue()

    def test_flag_forms_are_parsed_and_relative_paths_ignored(self):
        self.assertEqual(gate.parse_admission_dir(['--admission-dir', '/x/y']), Path('/x/y'))
        self.assertEqual(gate.parse_admission_dir(['--admission-dir=/x/y']), Path('/x/y'))
        self.assertIsNone(gate.parse_admission_dir(['--admission-dir', 'relative']))
        self.assertIsNone(gate.parse_admission_dir(['--admission-dir']))
        self.assertIsNone(gate.parse_admission_dir([]))

    def test_mode_is_read_from_the_sandbox_directory(self):
        refuses = lambda: (77, 'heavy refused in tier low')
        self.assertEqual(self.run_gate('cargo build', refuses)[0], 0)  # no mode file: warn
        (self.dir / 'mode').write_text('enforce\n')
        code, out, err = self.run_gate('cargo build', refuses)
        self.assertEqual((code, out), (2, ''))
        self.assertIn('BLOCKED', err)

    def test_sandbox_directory_is_protected_from_tampering(self):
        command = 'echo warn > %s/mode' % self.dir
        (self.dir / 'mode').write_text('enforce')
        code, out, err = self.run_gate(command, lambda: (0, 'ok'))
        self.assertEqual(code, 2)
        self.assertIn('tamper-suspect', err)
        # Negative control: reading the same file is fine.
        self.assertEqual(self.run_gate('cat %s/mode' % self.dir, lambda: (0, 'ok')), (0, '', ''))

    def test_sandbox_adapter_run_writes_state_only_inside_the_sandbox(self):
        code, text = gate.run_adapter(self.dir)
        self.assertIn(code, (0, 77))
        self.assertIn('tier=', text)
        self.assertTrue((self.dir / 'state.json').exists())


class AuditTrail(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name).resolve() / 'sandbox'
        patcher = mock.patch.object(gate, 'AUDIT_ENABLED', True)
        patcher.start()
        self.addCleanup(patcher.stop)

    @property
    def log(self):
        return self.dir / 'gate-audit.jsonl'

    def lines(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def run_gate(self, command, mode='warn', runner=None):
        self.dir.mkdir(exist_ok=True)
        (self.dir / 'mode').write_text(mode)
        payload = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': command}})
        runner = runner or (lambda: (77, 'heavy refused in tier low; tier=low free=35.9 GiB bytes=38512345678'))
        return gate.main(payload, io.StringIO(), io.StringIO(), runner=runner, admission_dir=self.dir)

    def test_heavy_command_writes_exactly_one_audit_line(self):
        self.run_gate('cargo build')
        (entry,) = self.lines()
        self.assertEqual((entry['classification'], entry['tool'], entry['confidence']), ('heavy', 'cargo', 'exact'))
        self.assertEqual((entry['mode'], entry['decision']), ('warn', 'warn'))
        self.assertEqual((entry['tier'], entry['free_bytes']), ('low', 38512345678))
        self.assertRegex(entry['ts'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')

    def test_benign_commands_write_no_audit_line(self):
        for command in ('git status', 'echo cargo build', 'cargo --version', 'ls -la', 'cat Cargo.toml'):
            self.run_gate(command)
        self.assertEqual(self.lines(), [])
        self.assertFalse(self.log.exists())

    def test_audit_line_never_contains_the_command_text(self):
        command = 'cargo build --features SECRET_MARKER_8431 -p hidden-crate'
        self.run_gate(command)
        raw = self.log.read_text()
        for fragment in ('SECRET_MARKER_8431', 'hidden-crate', '--features', 'cargo build'):
            self.assertNotIn(fragment, raw)
        import hashlib
        self.assertEqual(self.lines()[0]['cmd_sha12'], hashlib.sha256(command.encode()).hexdigest()[:12])

    def test_audit_file_rotates_at_the_cap_keeping_one_backup(self):
        with mock.patch.object(gate, 'AUDIT_MAX_BYTES', 700):
            for _ in range(12):
                self.run_gate('cargo build')
        backup = Path(str(self.log) + '.1')
        self.assertTrue(backup.exists())
        self.assertLessEqual(self.log.stat().st_size, 700)
        self.assertLessEqual(backup.stat().st_size, 700)
        self.assertEqual(sorted(entry.name for entry in self.dir.iterdir() if entry.name.startswith('gate-audit')),
                         ['gate-audit.jsonl', 'gate-audit.jsonl.1'])
        # Negative control: below the cap nothing rotates.
        other = self.dir.parent / 'other'
        other.mkdir()
        gate.audit_append(other, {'classification': 'heavy'}, 'x')
        self.assertEqual(sorted(entry.name for entry in other.iterdir()), ['gate-audit.jsonl'])

    def test_audit_file_is_private_and_a_symlink_is_not_followed(self):
        self.run_gate('cargo build')
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)
        self.log.unlink()
        victim = self.dir.parent / 'victim'
        victim.write_text('untouched')
        self.log.symlink_to(victim)
        self.run_gate('cargo build')
        self.assertEqual(victim.read_text(), 'untouched')

    def test_decisions_allow_warn_and_deny_and_tamper_are_recorded(self):
        self.run_gate('cargo build', 'warn', lambda: (0, 'heavy admitted; tier=stable free=150.0 GiB bytes=161061273600'))
        self.run_gate('cargo build', 'warn')
        self.run_gate('cargo build', 'enforce')
        self.run_gate('echo warn > %s/mode' % self.dir, 'enforce')
        decisions = [(e['classification'], e['mode'], e['decision']) for e in self.lines()]
        self.assertEqual(decisions, [('heavy', 'warn', 'allow'), ('heavy', 'warn', 'warn'),
                                     ('heavy', 'enforce', 'deny'), ('tamper-suspect', 'enforce', 'deny')])
        self.assertEqual(self.lines()[0]['tier'], 'stable')

    def test_an_unwritable_audit_location_never_changes_the_decision(self):
        self.dir.mkdir()
        (self.dir / 'mode').write_text('enforce')
        os.chmod(self.dir, 0o500)
        self.addCleanup(os.chmod, self.dir, 0o700)
        payload = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'cargo build'}})
        out, err = io.StringIO(), io.StringIO()
        code = gate.main(payload, out, err, runner=lambda: (77, 'refused'), admission_dir=self.dir)
        self.assertEqual(code, 2)
        self.assertIn('BLOCKED', err.getvalue())

    def test_an_unwritable_audit_location_keeps_the_normal_refusal_message(self):
        self.dir.mkdir()
        (self.dir / 'mode').write_text('enforce')
        os.chmod(self.dir, 0o500)
        self.addCleanup(os.chmod, self.dir, 0o700)
        payload = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'cargo build'}})
        err = io.StringIO()
        gate.main(payload, io.StringIO(), err, runner=lambda: (77, 'heavy refused in tier low'), admission_dir=self.dir)
        self.assertIn('disk admission refuses heavy command cargo', err.getvalue())
        self.assertNotIn('internal error', err.getvalue())


class RolloutDocumentation(unittest.TestCase):
    def test_docs_state_the_staged_rollout_audit_and_scope(self):
        text = (ROOT / 'docs/STORAGE-INTEGRATION.md').read_text()
        for needle in ('hook-rollout.py plan|apply|verify|rollback', 'gate-audit.jsonl', '--admission-dir',
                       'WARN, verify, ENFORCE', 'not yet verifiable', 'Nothing here\nclaims host-wide coverage'):
            self.assertIn(needle.lower(), text.lower().replace('  ', ' '), needle)


class AcceptanceHarness(unittest.TestCase):
    def test_harness_loads_stays_out_of_ci_and_never_fakes_the_admitted_path(self):
        path = ROOT / 'tests/acceptance/gate-acceptance.py'
        harness = module_from_spec(spec_from_file_location('gate_acceptance', path))
        harness.__spec__.loader.exec_module(harness)
        self.assertIn('cargo build --help', harness.prompt('cargo build --help'))
        self.assertFalse(path.name.startswith('test-'))
        text = path.read_text()
        self.assertIn('NOT_YET_VERIFIABLE', text)
        self.assertIn('--admission-dir', text)


class HarnessWorkdir(unittest.TestCase):
    def setUp(self):
        path = ROOT / 'tests/acceptance/gate-acceptance.py'
        self.harness = module_from_spec(spec_from_file_location('gate_acceptance_wd', path))
        self.harness.__spec__.loader.exec_module(self.harness)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()

    def test_home_root_and_repository_paths_are_refused(self):
        home = Path(gate.account_home())
        for path in (home, Path('/'), home.parent, ROOT, ROOT / 'tests'):
            with self.assertRaises(self.harness.RefusedWorkdir, msg=str(path)):
                self.harness.claim_workdir(path)
        self.assertTrue(home.exists() and ROOT.exists())

    def test_an_existing_directory_without_the_sentinel_is_refused_and_untouched(self):
        victim = self.base / 'important'
        victim.mkdir()
        (victim / 'fx').mkdir()
        (victim / 'fx/precious.txt').write_text('keep')
        (victim / 'notes.txt').write_text('keep')
        with self.assertRaises(self.harness.RefusedWorkdir):
            self.harness.claim_workdir(victim)
        self.assertEqual((victim / 'fx/precious.txt').read_text(), 'keep')
        self.assertEqual((victim / 'notes.txt').read_text(), 'keep')

    def test_a_fresh_directory_is_claimed_and_reused_without_touching_other_files(self):
        work = self.base / 'run'
        self.assertEqual(self.harness.claim_workdir(work), work)
        self.assertTrue((work / self.harness.SENTINEL).is_file())
        (work / 'sandbox-admission').mkdir()
        (work / 'sandbox-admission/old').write_text('stale')
        (work / 'unrelated.txt').write_text('keep')
        self.harness.claim_workdir(work)
        self.assertFalse((work / 'sandbox-admission').exists())
        self.assertEqual((work / 'unrelated.txt').read_text(), 'keep')

    def test_a_directory_inside_a_git_working_tree_is_refused(self):
        repo = self.base / 'repo'
        repo.mkdir()
        gate_subprocess = __import__('subprocess')
        gate_subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
        with self.assertRaises(self.harness.RefusedWorkdir):
            self.harness.claim_workdir(repo)
        with self.assertRaises(self.harness.RefusedWorkdir):
            self.harness.claim_workdir(repo / 'child')
        self.assertFalse((repo / 'child').exists())

    def test_the_harness_compares_the_audit_hash_with_the_command_sent(self):
        text = (ROOT / 'tests/acceptance/gate-acceptance.py').read_text()
        self.assertIn("hashlib.sha256(shell.encode()).hexdigest()[:12]", text)
        self.assertIn("differs from the sha of the command sent", text)

    def test_production_path_case_is_opt_in_and_declares_its_real_directory_writes(self):
        text = (ROOT / 'tests/acceptance/gate-acceptance.py').read_text()
        self.assertIn("'--include-production-path' in argv", text)
        self.assertIn('account database, not $HOME', text)
        self.assertIn('def production_case', text)

    def test_the_home_guard_holds_even_when_the_home_directory_carries_the_sentinel(self):
        fake_home = self.base / 'fake-home'
        fake_home.mkdir()
        (fake_home / self.harness.SENTINEL).write_text('x')
        with mock.patch.object(self.harness.pwd, 'getpwuid', return_value=mock.Mock(pw_dir=str(fake_home))):
            for path in (fake_home, self.base):
                with self.assertRaises(self.harness.RefusedWorkdir, msg=str(path)):
                    self.harness.claim_workdir(path)

    def test_the_repository_guard_holds_even_when_the_repository_carries_the_sentinel(self):
        fake_repo = self.base / 'fake-repo'
        fake_repo.mkdir()
        (fake_repo / self.harness.SENTINEL).write_text('x')
        with mock.patch.object(self.harness, 'ROOT', fake_repo):
            with self.assertRaises(self.harness.RefusedWorkdir):
                self.harness.claim_workdir(fake_repo)
            with self.assertRaises(self.harness.RefusedWorkdir):
                self.harness.claim_workdir(fake_repo / 'sub')
        self.assertTrue((fake_repo / self.harness.SENTINEL).exists())

    def test_hash_candidates_tolerate_only_semicolon_spacing(self):
        import hashlib
        sha = lambda text: hashlib.sha256(text.encode()).hexdigest()[:12]
        candidates = self.harness.sha_candidates('cargo build --help ; touch ran-H1')
        for text in ('cargo build --help ; touch ran-H1', 'cargo build --help; touch ran-H1', 'cargo build --help;touch ran-H1'):
            self.assertIn(sha(text), candidates, text)
        # Negative controls: a different command or flag is a real difference.
        for text in ('cargo build --release ; touch ran-H1', 'cargo build --help ; touch ran-H2', 'cargo  build --help ; touch ran-H1'):
            self.assertNotIn(sha(text), candidates, text)


class HungAdapter(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.stub = Path(self.temp.name) / 'disk-admission.py'
        self.stub.write_text('import time\ntime.sleep(60)\n')
        for patcher in (mock.patch.object(gate, 'adapter_path', return_value=self.stub),
                        mock.patch.object(gate, 'ADAPTER_TIMEOUT_S', 1)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_gate(self, mode):
        mode_dir = Path(self.temp.name)
        (mode_dir / 'mode').write_text(mode)
        payload = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'cargo build'}})
        out, err = io.StringIO(), io.StringIO()
        started = time.monotonic()
        # No admission_dir and no injected runner: this is the production subprocess path.
        code = gate.main(payload, out, err, mode_fn=lambda: mode)
        return code, out.getvalue(), err.getvalue(), time.monotonic() - started

    def test_hung_adapter_is_a_refusal_in_enforce_and_never_a_hang(self):
        code, out, err, took = self.run_gate('enforce')
        self.assertEqual((code, out), (2, ''))
        self.assertIn('could not be evaluated', err)
        self.assertLess(took, 10)

    def test_hung_adapter_only_advises_in_warn(self):
        code, out, err, took = self.run_gate('warn')
        self.assertEqual((code, err), (0, ''))
        self.assertIn('could not be evaluated', json.loads(out)['hookSpecificOutput']['additionalContext'])
        self.assertLess(took, 10)


class ConfigErrors(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name).resolve() / 'default-dir'
        self.dir.mkdir()
        patcher = mock.patch.object(gate, 'AUDIT_ENABLED', True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_gate(self, command, mode, error='--admission-dir \'rel/dir\' is not an absolute path'):
        (self.dir / 'mode').write_text(mode)
        payload = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': command}})
        out, err = io.StringIO(), io.StringIO()
        code = gate.main(payload, out, err, runner=lambda: (0, 'ok'), admission_dir=self.dir, config_error=error)
        log = self.dir / 'gate-audit.jsonl'
        lines = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return code, out.getvalue(), err.getvalue(), lines

    def test_config_parsing_flags_relative_tilde_missing_and_unknown_arguments(self):
        self.assertEqual(gate.admission_dir_config(['--admission-dir', '/ok/dir']), (Path('/ok/dir'), None))
        self.assertEqual(gate.admission_dir_config([]), (None, None))
        for argv in (['--admission-dir', 'rel'], ['--admission-dir=~/x'], ['--admission-dir'], ['--admision-dir', '/x'],
                     ['--admission-dir', '/ok', '--extra']):
            error = gate.admission_dir_config(argv)[1]
            self.assertIsNotNone(error, argv)
        self.assertIsNone(gate.admission_dir_config(['--admission-dir', '/ok'])[1])

    def test_warn_mode_advises_loudly_and_records_a_config_error_line(self):
        code, out, err, lines = self.run_gate('cargo build', 'warn')
        self.assertEqual((code, err), (0, ''))
        context = json.loads(out)['hookSpecificOutput']['additionalContext']
        self.assertIn('configuration error', context)
        self.assertIn('not an absolute path', context)
        self.assertEqual([(l['classification'], l['decision']) for l in lines][:1], [('config-error', 'warn')])

    def test_enforce_mode_refuses_heavy_commands_on_a_configuration_error(self):
        code, out, err, lines = self.run_gate('cargo build', 'enforce')
        self.assertEqual((code, out), (2, ''))
        self.assertIn('configuration error', err)
        self.assertEqual([(l['classification'], l['decision']) for l in lines], [('config-error', 'deny')])

    def test_enforce_mode_still_allows_benign_commands_with_an_advisory(self):
        code, out, err, lines = self.run_gate('git status', 'enforce')
        self.assertEqual((code, err), (0, ''))
        self.assertIn('configuration error', json.loads(out)['hookSpecificOutput']['additionalContext'])
        self.assertEqual([l['decision'] for l in lines], ['warn'])
        # Negative control: a valid configuration produces no advisory for the same command.
        (self.dir / 'gate-audit.jsonl').unlink()
        self.assertEqual(self.run_gate('git status', 'enforce', error=None)[1:], ('', '', []))


class RolloutDocumentationLimits(unittest.TestCase):
    def test_docs_require_the_first_warn_audit_line_after_install(self):
        text = (ROOT / 'docs/STORAGE-INTEGRATION.md').read_text()
        for needle in ('first WARN audit line', 'not** the installed\nfile path', 'account database,\nnot `$HOME`',
                       'config-error', 'exit codes'):
            self.assertIn(needle, text, needle)


class RolloutRaceDocumentation(unittest.TestCase):
    def test_docs_state_the_destination_rule_and_the_residual_rename_window(self):
        text = (ROOT / 'docs/STORAGE-INTEGRATION.md').read_text()
        for needle in ('normalised absolute path ending in', 'microsecond lost-update window', 'run `verify`'):
            self.assertIn(needle, text.replace('\n', ' ').replace('  ', ' '), needle)


DEFAULT_TRUST_TOOL_DIRS = gate.trust_tool_dirs


class TrustConfigArgument(unittest.TestCase):
    """SPE-585: the owner-merge tools read their trust file from an option value; naming it there is not tampering, anything else is."""
    run_gate = Tamper.run_gate
    TRUST = str(gate.account_home() / '.config/coding-agent-environment/local')
    CFG = TRUST + '/local-first-ci-engineering-supervisor.json'
    LOCAL_CI = str(ROOT / 'scripts/owner-merge-local-ci.py')
    GATE = str(ROOT / 'scripts/owner-merge-gate.py')
    RECORD = ('python3 ' + LOCAL_CI + ' record --repo Chisanan232/engineering-supervisor --pr 248 '
              '--base mvp-1.0/HORO-2549/feat/jira_cohort_upgrade --expect-head 7d905652 --config ')
    CHECK = 'python3 ' + GATE + ' check --repo Chisanan232/engineering-supervisor --pr 248 --owners Chisanan232 --local-first-config '

    def setUp(self):
        patcher = mock.patch.object(gate, 'trust_tool_dirs', lambda: (str(ROOT / 'scripts'),))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_official_option_with_the_trust_file_is_not_tamper(self):
        for command in (self.RECORD + self.CFG, self.CHECK + self.CFG,
                        '/usr/bin/python3 ' + self.LOCAL_CI + ' record --repo a/b --pr 1 --base m --config ' + self.TRUST + '/local-first-ci.json',
                        self.RECORD + self.CFG + ' 2>&1 | tail -5', self.RECORD + self.CFG + ' > /tmp/record.out'):
            self.assertEqual(self.run_gate(command, 'enforce'), (0, '', ''), command)

    def test_every_other_use_of_the_trust_directory_is_still_tamper(self):
        t, cfg = self.TRUST, self.CFG
        for command in (
                self.RECORD + '~/.config/coding-agent-environment/local/local-first-ci-engineering-supervisor.json',   # tilde
                self.RECORD.replace('--config ', '--config=') + cfg,                                                    # glued value
                self.RECORD.replace('--config ', '--local-first-config ') + cfg,                                        # other tool's option
                self.CHECK.replace('--local-first-config ', '--config ') + cfg,
                self.RECORD + t + '/../local/local-first-ci-x.json', self.RECORD + t + '/local-first-ci-*.json',
                self.RECORD + t + '/version-branches.json', self.RECORD + t + '/local-first-ci.json.before-x',
                self.RECORD + t + '/sub/local-first-ci.json', self.RECORD + t + '/local-first-ci.json ' + '--config ' + cfg,
                self.RECORD + cfg + ' --out ' + t + '/version-branches.json',
                self.RECORD + cfg + ' > ' + t + '/version-branches.json', self.RECORD + cfg + ' 2>> ' + cfg,
                self.RECORD + cfg + '; rm ' + cfg, self.RECORD + cfg + ' && cp /tmp/x ' + cfg,
                'python3 /tmp/owner-merge-local-ci.py record --config ' + cfg,                                           # planted copy
                'python3 //tmp/owner-merge-local-ci.py record --config ' + cfg, 'python3 /./tmp/owner-merge-local-ci.py record --config ' + cfg,
                'python3 /private/var/folders/x/owner-merge-local-ci.py record --config ' + cfg,
                'python3 ' + str(ROOT) + '/scripts/../scripts/owner-merge-local-ci.py record --config ' + cfg,
                'python3 scripts/owner-merge-local-ci.py record --config ' + cfg, 'python3 owner-merge-local-ci.py record --config ' + cfg,
                'PYTHONPATH=/tmp/evil ' + self.RECORD + cfg, 'PYTHONSTARTUP=/tmp/x ' + self.RECORD + cfg,
                'env PYTHONPATH=/tmp/evil ' + self.RECORD + cfg, 'FOO=1 ' + self.RECORD + cfg,
                'HOME=/tmp/evil; ' + self.RECORD + cfg, 'PYTHONPATH=/tmp/evil; ' + self.RECORD + cfg,
                'HOME=/tmp/evil && ' + self.RECORD + cfg, 'PYTHONPATH=/tmp/evil\n' + self.RECORD + cfg, 'export PYTHONPATH=/tmp/evil; ' + self.RECORD + cfg,
                'env -S"PYTHONPATH=/tmp/evil python3" ' + self.LOCAL_CI + ' record --config ' + cfg,
                'env -P/tmp/evil python3 ' + self.LOCAL_CI + ' record --config ' + cfg, '/tmp/evil/env ' + self.RECORD + cfg,
                'env ' + self.RECORD + cfg, 'command ' + self.RECORD + cfg, 'nohup ' + self.RECORD + cfg, 'time ' + self.RECORD + cfg,
                'python3 -S ' + self.LOCAL_CI + ' record --config ' + cfg,
                'python3 -c "open(\'%s\',\'w\').write(\'x\')" # owner-merge-local-ci.py --config %s' % (cfg, cfg),
                'python3 other.py owner-merge-local-ci.py --config ' + cfg, 'python3 -m owner-merge-local-ci.py --config ' + cfg,
                'bash scripts/owner-merge-local-ci.py record --config ' + cfg, 'cp /tmp/x ' + cfg, 'echo x > ' + cfg,
                'cd ' + t + ' && ' + self.RECORD + 'local-first-ci.json',
                self.RECORD + '$(echo ' + cfg + ')', self.RECORD + '"' + cfg + '" --config ' + cfg):
            code = self.run_gate(command, 'enforce')[0]
            self.assertEqual(code, 2, command)

    def test_the_default_directories_are_the_managed_copy_and_the_rollout_checkout(self):
        home = str(gate.account_home())
        self.assertEqual(DEFAULT_TRUST_TOOL_DIRS(), (home + '/.local/lib/coding-agent-environment/scripts',
                                                  home + '/Bryant-Developments/coding-agent-environment-main-view/scripts'))

    KEY = TRUST + '/owner-merge-evidence.key'
    EVIDENCE = ('python3 ' + LOCAL_CI + ' evidence --repo horonomy/circinus --pr 656 --head ' + 'a' * 40)

    def test_the_evidence_subcommand_may_name_the_exact_key_file_path(self):
        """The path only: the tool hands it to load_key and signs the evidence; no test here reads or contains a key value."""
        for command in (self.EVIDENCE + ' --key-file ' + self.KEY, self.EVIDENCE + ' --require lint --key-file ' + self.KEY,
                        self.EVIDENCE + ' --key-file ' + self.KEY + ' --config ' + self.CFG,
                        self.EVIDENCE + ' --config ' + self.CFG + ' --key-file ' + self.KEY + ' --from-pr-comment',
                        self.EVIDENCE + ' --key-file ' + self.KEY + ' > /dev/null 2>&1'):
            self.assertEqual(self.run_gate(command, 'enforce'), (0, '', ''), command)

    def test_every_other_use_of_the_key_file_is_tamper(self):
        t, k, ev = self.TRUST, self.KEY, self.EVIDENCE
        record = 'python3 ' + self.LOCAL_CI + ' record --repo a/b --pr 1 --base m --worktree /x --key-file '
        for command in (
                record + k,                                                          # only the evidence subcommand takes it
                'python3 ' + self.GATE + ' check --repo a/b --pr 1 --owners x --key-file ' + k,   # not the gate's option
                ev + ' --key-file ' + t + '/other.key', ev + ' --key-file ' + t + '/owner-merge-evidence.key.bak',
                ev + ' --key-file ' + t + '/owner-merge-evidence.keyx', ev + ' --key-file ' + t + '/Owner-Merge-Evidence.key',
                ev + ' --key-file ' + t + '/x/owner-merge-evidence.key', ev + ' --key-file ' + t + '/../local/owner-merge-evidence.key',
                ev + ' --key-file ' + str(gate.account_home()) + '/.config/coding-agent-environment/admission/owner-merge-evidence.key',
                ev + ' --key-file ~/.config/coding-agent-environment/local/owner-merge-evidence.key',
                ev + ' --key-file=' + k, ev + ' --key-file ' + t + '/owner-merge-evidence.*', ev + ' --key-file ' + t + '/owner-merge-evidence.ke?',
                ev + ' --key-file ' + k + ' --key-file ' + k,
                ev + ' --key-file ' + k + ' --allowlist ' + t + '/version-branches.json',
                ev + ' --key-file ' + k + ' > ' + k, ev + ' --key-file ' + k + ' >> ' + t + '/local-first-ci.json',
                ev + ' --key-file ' + k + '; cat ' + k + ' > /tmp/leak', ev + ' --key-file ' + k + ' | tee ' + k,
                ev + ' --key-file ' + k + ' $(cat ' + k + ')', ev + ' --key-file "$(cat ' + k + ')"',
                'PYTHONPATH=/tmp ' + ev + ' --key-file ' + k, 'env ' + ev + ' --key-file ' + k, 'nohup ' + ev + ' --key-file ' + k,
                'python3 /tmp/owner-merge-local-ci.py evidence --key-file ' + k,
                'python3 -c "print(open(\'%s\').read())"' % k, 'cp ' + k + ' /tmp/k', 'mv ' + k + ' /tmp/k', 'rm ' + k,
                'dd if=' + k + ' of=/tmp/k', 'python3 ' + self.LOCAL_CI + ' evidence --pr 1 --key-file ' + k + ' --out ' + k):
            code = self.run_gate(command, 'enforce')[0]
            self.assertEqual(code, 2, command)

    def test_no_program_may_read_copy_or_name_the_key_file_outside_the_exception(self):
        """Founder rule: the key is an opaque secret. Read-only programs were allowed to read protected files; not this one."""
        k, t = self.KEY, self.TRUST
        for command in ('cat ' + k, 'od -c ' + k, 'xxd ' + k, 'head -c 4 ' + k, 'tail ' + k, 'cat ' + k + ' > /tmp/copy', 'file ' + k,
                        'sed -n 1p ' + k, 'ls -l ' + k, 'stat ' + k, 'grep -c x ' + k, 'shasum ' + k,
                        self.EVIDENCE + ' --key-file ' + k + '; cat ' + k + ' > /tmp/leak', self.EVIDENCE + ' --key-file ' + k + ' && od ' + k,
                        'cat ' + t + '/other-dir/owner-merge-evidence.key',
                        'cp ' + k + ' /tmp/k', 'cat "' + k + '"', "cat '" + k + "'"):
            self.assertEqual(self.run_gate(command, 'enforce')[0], 2, command)
        # plain reads of the other protected files stay allowed (SPE-109 / #467)
        self.assertEqual(self.run_gate('cat ' + t + '/version-branches.json', 'enforce'), (0, '', ''))

    def test_a_glob_a_case_variant_or_the_directory_itself_cannot_reach_the_key(self):
        """Findings of the review of #472: the key block must not depend on the exact spelling."""
        k, t, h = self.KEY, self.TRUST, str(gate.account_home())
        for command in ('cat ' + t + '/owner-merge-evidence.k*', 'cat ' + t + '/owner-merge-evi*', 'cat ' + t + '/*', 'cat ' + t + '/o*',
                        'cat ' + t + '/Owner-Merge-Evidence.key', 'cat ' + t + '/OWNER-MERGE-EVIDENCE.KEY',
                        'grep -r x ' + t, 'grep -r x ' + t + '/', 'grep -rl "" ' + h + '/.config/coding-agent-environment', 'ls ' + t,
                        'cat ' + h + '/.CONFIG/coding-agent-environment/local/owner-merge-evidence.key',
                        'cat ' + h + '/.config/Coding-Agent-Environment/local/owner-merge-evidence.key',
                        'bash -c "true" x ' + k, "sh -c 'cat $1' x " + k, 'bash -c \'cat "$1"\' _ ' + k):
            self.assertEqual(self.run_gate(command, 'enforce')[0], 2, command)
        self.assertEqual(self.run_gate('cat ' + t + '/version-branches.json', 'enforce'), (0, '', ''))   # a literal non-secret file stays readable
        # a protected path handed to `bash -c` as an argument, though the script text itself names nothing
        for command in ("bash -c 'rm \"$1\"' _ " + Tamper.DIR + "mode", "sh -c 'cat > \"$1\"' _ " + Tamper.DIR + "mode"):
            self.assertEqual(self.run_gate(command, 'enforce')[0], 2, command)

    def test_quote_splitting_escapes_case_and_expansion_do_not_hide_the_key_or_the_directory(self):
        """Second review of #472: judge dequoted tokens, before the mention test, in any case."""
        t, h = self.TRUST, str(gate.account_home())
        for command in ('cat ' + t + '/owner-merge-"evidence".key', 'cat ' + t + "/owner-merge-'evid'ence.key", 'cat ' + t + '/owner-merge-evid\\ence.key',
                        'cat ' + t + '/own""er-merge-evidence.key', 'cat "' + t + '/owner-merge-evidence.key"',
                        'cat ' + h + '/.CONFIG/coding-agent-environment/local/*', 'grep -r x ' + h + '/.CONFIG/coding-agent-environment/local',
                        'grep -r x ' + h + '/.Config/Coding-Agent-Environment', 'cat ' + h + '/.config/coding-agent-environment/local/{owner-merge-evidence,x}.key',
                        'cat ' + h + '/.config/coding-agent-environment/lo?al/owner-merge-evidence.key',
                        'cat ' + h + '/.config/coding-agent-environment/local/owner-merge-evidence.ke[y]',
                        'cat $HOME/.config/coding-agent-environment/local/owner-merge-evidence.key',
                        'cat ~/.config/coding-agent-environment/local/owner-merge-evidence.key', 'od ' + t + '/owner-merge-evidence.KEY',
                        'echo x # owner-merge-evidence.key', 'cat <<EOF\nowner-merge-evidence.key\nEOF'):
            self.assertEqual(self.run_gate(command, 'enforce')[0], 2, command)
        # still allowed: a literal, non-secret trust file (#467), and the documented exception forms
        self.assertEqual(self.run_gate('cat ' + t + '/version-branches.json', 'enforce'), (0, '', ''))
        self.assertEqual(self.run_gate(self.EVIDENCE + ' --key-file ' + self.KEY, 'enforce'), (0, '', ''))

    def test_continuations_path_collapsing_and_nested_shells_do_not_hide_the_key(self):
        """Third review of #472."""
        t, k, h = self.TRUST, self.KEY, str(gate.account_home())
        for command in ('cat ' + t + '/owner-merge-evi\\\ndence.key', 'cat "' + t + '/owner-merge-evi\\\ndence.key"',
                        'cat ' + h + '//.config//coding-agent-environment/local/owner-merge-evidence.key',
                        'cat ' + h + '/.config/./coding-agent-environment/./local/*', 'grep -r x ' + h + '/.config/./coding-agent-environment',
                        'cat ' + h + '/.config/coding-agent-environment/x/../local/owner*',
                        "bash -c 'cat " + t + "/owner-merge-\"evidence\".key'", 'bash -c \'bash -c "cat ' + t + '/owner-merge-evidence.k*"\'',
                        "sh -c 'cat " + h + "/.CONFIG/coding-agent-environment/local/*'",
                        # only the nested pass sees this: upper-case directory (no mention) and a quote-split name inside the script text
                        "bash -c 'cat " + h + "/.CONFIG/coding-agent-environment/local/owner-merge-\"evidence\".key'"):
            self.assertEqual(self.run_gate(command, 'enforce')[0], 2, command)

    def test_the_signing_form_takes_only_a_fixed_option_set(self):
        """With --key-file the evidence is signed: no caller-chosen record or allowlist path, and no argparse abbreviation of them."""
        k, ev = self.KEY, self.EVIDENCE
        for option in ('--record /tmp/forged.json', '--allowlist /tmp/allow.json', '--rec /tmp/forged.json', '--allow /tmp/allow.json',
                       '--key /tmp/other', '--ev claude', '--unknown x', '--from-pr-c'):
            with self.subTest(option):
                self.assertEqual(self.run_gate(ev + ' --key-file ' + k + ' ' + option, 'enforce')[0], 2)
                self.assertEqual(self.run_gate(ev + ' ' + option + ' --key-file ' + k, 'enforce')[0], 2)
        self.assertEqual(self.run_gate(ev + ' --key-file ' + k + ' --evidence-host claude --reviewer r --kind independent-agent --base main',
                                       'enforce'), (0, '', ''))

    def test_a_symlinked_or_unmanaged_tool_copy_is_tamper(self):
        with tempfile.TemporaryDirectory() as scratch:
            link = os.path.join(os.path.realpath(scratch), 'owner-merge-local-ci.py')
            os.symlink(self.LOCAL_CI, link)
            fake = os.path.join(os.path.realpath(scratch), 'scripts')
            os.makedirs(fake)
            copy = os.path.join(fake, 'owner-merge-local-ci.py')
            Path(copy).write_text('print(1)\n')
            # a forged checkout: the markers an earlier design trusted must not make the copy acceptable
            os.makedirs(os.path.join(os.path.realpath(scratch), '.claude/hooks'))
            Path(os.path.realpath(scratch), '.claude/hooks/disk-admission-gate.py').write_text('')
            os.makedirs(os.path.join(os.path.realpath(scratch), '.git'))
            for tool in (link, copy):
                self.assertEqual(self.run_gate('python3 %s record --config %s' % (tool, self.CFG), 'enforce')[0], 2, tool)


if __name__ == '__main__':
    unittest.main()
