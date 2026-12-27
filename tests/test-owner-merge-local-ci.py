#!/usr/bin/env python3
"""Tests for scripts/owner-merge-local-ci.py (SPE-135) against disposable LOCAL git repositories.

The recorder runs the owner's configured argv with no shell and prints one OWNER-MERGE-LOCAL-CI line. Nothing leaves the machine,
no GitHub resource is touched and no real owner config or evidence directory is read or written.
"""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


omg = load("omg", "scripts/owner-merge-gate.py")
rec = load("omlc", "scripts/owner-merge-local-ci.py")
runner_mod = rec.runner
ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t",
           GIT_COMMITTER_EMAIL="t@example.invalid", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
REPO = "Chisanan232/r"


def git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, env=ENV, capture_output=True, text=True, check=True).stdout.strip()


def py(code):
    return [sys.executable, "-c", code]


class Recorder(unittest.TestCase):
    def log_names(self):
        return sorted(n for n in os.listdir(self.logs) if n.endswith(".log"))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = os.path.realpath(self.tmp.name)
        self.wt, self.logs = os.path.join(base, "wt"), os.path.join(base, "logs")
        os.mkdir(self.wt)
        git(self.wt, "init", "-q", "-b", "main")
        pathlib.Path(self.wt, "a.txt").write_text("a")
        git(self.wt, "add", "a.txt")
        git(self.wt, "commit", "-q", "-m", "base")
        git(self.wt, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.base_sha = git(self.wt, "rev-parse", "HEAD")
        git(self.wt, "checkout", "-q", "-b", "feat")
        pathlib.Path(self.wt, "b.txt").write_text("b")
        git(self.wt, "add", "b.txt")
        git(self.wt, "commit", "-q", "-m", "change")
        self.head = git(self.wt, "rev-parse", "HEAD")
        self.marker = os.path.join(base, "marker")
        self.pr_info = {"headRefName": "feat/x", "headRefOid": self.head, "title": "feat: x"}
        self.gh_calls = []
        patcher = mock.patch.object(rec.gate, "gh", self.fake_gh)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_gh(self, *args):
        self.gh_calls.append(args)
        if isinstance(self.pr_info, Exception):
            raise self.pr_info
        return json.dumps(self.pr_info)

    def tearDown(self):
        self.tmp.cleanup()

    def entry(self, *commands, env=None):
        return {"checks": [(f"c{i}", tuple(argv)) for i, argv in enumerate(commands)], "max_age_hours": 24, "pinned_paths": (), "not_covered": [],
                "env": env or {}}

    def record(self, *commands, expect_head=None, env=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rec.record(REPO, 7, "main", self.wt, self.entry(*commands, env=env), self.logs, expect_head)
        return code, out.getvalue(), err.getvalue()

    def record_from_cli(self, host_args=()):
        args = ["record", "--repo", REPO, "--pr", "7", "--base", "main", "--worktree", self.wt, *host_args]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": self.tmp.name}), \
                mock.patch.object(rec, "load_entry", return_value=self.entry(py(f"open({self.marker!r}, 'w').write('ran')"))), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rec.main(args)
        return code, out.getvalue(), err.getvalue()

    def test_clean_tree_prints_one_unfenced_line_the_gate_accepts(self):
        code, out, _ = self.record(py("print('ok')"), py("import sys; sys.exit(0)"))
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("OWNER-MERGE-LOCAL-CI {"))
        parsed = json.loads(lines[0].split(" ", 1)[1])
        omg.parse_local_record(parsed)
        self.assertEqual((parsed["repo"], parsed["pr"], parsed["base"], parsed["head"], parsed["base_sha"]),
                         (REPO, 7, "main", self.head, self.base_sha))
        self.assertEqual([c["exit_code"] for c in parsed["commands"]], [0, 0])
        self.assertEqual([c["name"] for c in parsed["commands"]], ["c0", "c1"])

    def test_evidence_host_defaults_to_existing_claude_location(self):
        code, out, _ = self.record_from_cli()
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(self.marker))
        self.assertTrue(os.path.isdir(os.path.join(self.tmp.name, ".claude", "owner-merge-evidence")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, ".codex", "owner-merge-evidence")))
        self.assertTrue(out.startswith("OWNER-MERGE-LOCAL-CI {"))

    def test_explicit_codex_host_uses_only_codex_evidence_location(self):
        os.mkdir(os.path.join(self.tmp.name, ".codex"), 0o755)
        code, out, _ = self.record_from_cli(("--evidence-host", "codex"))
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(self.marker))
        evidence = os.path.join(self.tmp.name, ".codex", "owner-merge-evidence")
        self.assertTrue(os.path.isdir(evidence))
        self.assertEqual(stat.S_IMODE(os.stat(evidence).st_mode), 0o700)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, ".claude")))
        self.assertTrue(out.startswith("OWNER-MERGE-LOCAL-CI {"))

    def test_evidence_host_does_not_accept_an_arbitrary_path(self):
        out, err = io.StringIO(), io.StringIO()
        args = ["record", "--repo", REPO, "--pr", "7", "--base", "main", "--worktree", self.wt,
                "--evidence-host", self.logs]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as raised:
                rec.main(args)
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertFalse(os.path.exists(self.marker))

    def test_codex_symlinked_host_root_refuses_without_fallback_or_execution(self):
        outside = os.path.join(self.tmp.name, "outside")
        os.mkdir(outside, 0o700)
        os.symlink(outside, os.path.join(self.tmp.name, ".codex"))
        os.makedirs(os.path.join(self.tmp.name, ".claude", "owner-merge-evidence"), mode=0o700)
        code, out, _ = self.record_from_cli(("--evidence-host", "codex"))
        self.assertEqual((code, out), (2, ""))
        self.assertFalse(os.path.exists(self.marker))
        self.assertEqual(os.listdir(os.path.join(self.tmp.name, ".claude", "owner-merge-evidence")), [])

    def test_codex_wrong_host_root_mode_refuses_without_execution(self):
        root = os.path.join(self.tmp.name, ".codex")
        os.mkdir(root, 0o777)
        os.chmod(root, 0o777)
        code, out, _ = self.record_from_cli(("--evidence-host", "codex"))
        self.assertEqual((code, out), (2, ""))
        self.assertFalse(os.path.exists(self.marker))

    def test_codex_wrong_host_root_owner_refuses_without_execution(self):
        os.mkdir(os.path.join(self.tmp.name, ".codex"), 0o755)
        with mock.patch.object(rec.os, "getuid", return_value=os.getuid() + 1):
            code, out, _ = self.record_from_cli(("--evidence-host", "codex"))
        self.assertEqual((code, out), (2, ""))
        self.assertFalse(os.path.exists(self.marker))

    def test_codex_symlinked_evidence_dir_refuses_without_execution(self):
        root = os.path.join(self.tmp.name, ".codex")
        os.mkdir(root, 0o755)
        outside = os.path.join(self.tmp.name, "outside")
        os.mkdir(outside, 0o700)
        os.symlink(outside, os.path.join(root, "owner-merge-evidence"))
        code, out, _ = self.record_from_cli(("--evidence-host", "codex"))
        self.assertEqual((code, out), (2, ""))
        self.assertFalse(os.path.exists(self.marker))
        self.assertEqual(os.listdir(outside), [])

    def test_codex_wrong_evidence_mode_refuses_without_execution(self):
        root = os.path.join(self.tmp.name, ".codex")
        os.mkdir(root, 0o755)
        evidence = os.path.join(root, "owner-merge-evidence")
        os.mkdir(evidence, 0o755)
        code, out, _ = self.record_from_cli(("--evidence-host", "codex"))
        self.assertEqual((code, out), (2, ""))
        self.assertFalse(os.path.exists(self.marker))

    def test_codex_existing_log_symlink_refuses_before_any_check(self):
        root = os.path.join(self.tmp.name, ".codex")
        os.mkdir(root, 0o755)
        evidence = os.path.join(root, "owner-merge-evidence")
        os.mkdir(evidence, 0o700)
        log = rec.log_path(evidence, "c0", self.head, f"{REPO.replace('/', '__')}-7")
        os.symlink(self.marker, log)
        code, out, _ = self.record_from_cli(("--evidence-host", "codex"))
        self.assertEqual((code, out), (2, ""))
        self.assertFalse(os.path.exists(self.marker))

    def test_logs_are_private_and_their_digest_is_recorded(self):
        _, out, _ = self.record(py("print('hello')"))
        cmd = json.loads(out.split(" ", 1)[1])["commands"][0]
        logs = [os.path.join(self.logs, n) for n in self.log_names()]
        self.assertEqual(len(logs), 1)
        self.assertEqual(stat.S_IMODE(os.stat(logs[0]).st_mode), 0o600)
        import hashlib
        self.assertEqual(cmd["log_sha256"], hashlib.sha256(pathlib.Path(logs[0]).read_bytes()).hexdigest())
        self.assertIn(b"hello", pathlib.Path(logs[0]).read_bytes())

    def test_a_dirty_tree_refuses_before_running_anything(self):
        pathlib.Path(self.wt, "untracked.txt").write_text("x")
        code, out, err = self.record(py(f"open({self.marker!r}, 'w')"))
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")
        self.assertFalse(os.path.exists(self.marker))
        self.assertIn("not clean", err)

    def test_a_command_that_dirties_the_tree_gets_no_record(self):
        code, out, _ = self.record(py(f"open({os.path.join(self.wt, 'made.txt')!r}, 'w')"))
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")

    def test_a_head_other_than_the_expected_one_refuses(self):
        code, out, _ = self.record(py("pass"), expect_head="c" * 40)
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")
        self.assertEqual(self.record(py("pass"), expect_head=self.head)[0], 0)

    def test_failures_are_still_printed_and_later_commands_still_run(self):
        code, out, _ = self.record(py("import sys; sys.exit(3)"), py(f"open({self.marker!r}, 'w')"))
        self.assertEqual(code, 1)
        self.assertEqual([c["exit_code"] for c in json.loads(out.split(" ", 1)[1])["commands"]], [3, 0])
        self.assertTrue(os.path.exists(self.marker))

    def platform_entry(self, command, platform="linux"):
        e = self.entry(command)
        e["platforms"] = {"c0": platform}
        return e

    def record_declared(self, command, platform="linux"):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rec.record(REPO, 7, "main", self.wt, self.platform_entry(command, platform), self.logs)
        return code, out.getvalue(), err.getvalue()

    def probe(self, platform="linux", nonce_expr="os.environ['OWNER_MERGE_PLATFORM_NONCE']", extra=""):
        return py(f"import os; {extra}print('OWNER-MERGE-PLATFORM ' + {nonce_expr} + ' {platform}')")

    def test_a_declared_platform_is_recorded_only_when_the_owner_probe_proves_it(self):
        code, out, _ = self.record_declared(self.probe())
        self.assertEqual(code, 0)
        command = json.loads(out.split(" ", 1)[1])["commands"][0]
        self.assertEqual((command["exit_code"], command["platform"]), (0, "linux"))
        omg.parse_local_record(json.loads(out.split(" ", 1)[1]))

    def test_a_declared_platform_without_a_probe_line_is_recorded_as_failed(self):
        code, out, _ = self.record_declared(py("print('no probe')"))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.split(" ", 1)[1])["commands"][0]["exit_code"], rec.PROBE_EXIT)

    def test_a_probe_for_another_platform_or_with_a_guessed_nonce_is_recorded_as_failed(self):
        for label, command in {"other platform": self.probe("darwin"),
                               "guessed nonce": self.probe(nonce_expr="'0' * 32"),
                               "conflicting lines": self.probe(extra="print('OWNER-MERGE-PLATFORM ' + os.environ['OWNER_MERGE_PLATFORM_NONCE'] + ' darwin'); ")}.items():
            with self.subTest(label):
                code, out, _ = self.record_declared(command)
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(out.split(" ", 1)[1])["commands"][0]["exit_code"], rec.PROBE_EXIT)

    def test_a_failing_declared_check_stays_failing_and_is_never_upgraded_by_a_probe(self):
        code, out, _ = self.record_declared(py("import os, sys; print('OWNER-MERGE-PLATFORM ' + os.environ['OWNER_MERGE_PLATFORM_NONCE'] + ' linux'); sys.exit(4)"))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.split(" ", 1)[1])["commands"][0]["exit_code"], 4)

    def test_the_nonce_is_fresh_each_run_and_only_given_to_declared_checks(self):
        seen = []
        for _ in range(2):
            marker = os.path.join(self.tmp.name, f"nonce{len(seen)}")
            self.record_declared(py(f"import os; open({marker!r}, 'w').write(os.environ['OWNER_MERGE_PLATFORM_NONCE'])"))
            seen.append(pathlib.Path(marker).read_text())
            git(self.wt, "status", "--porcelain")
        self.assertNotEqual(seen[0], seen[1])
        self.assertRegex(seen[0], r"^[0-9a-f]{32}$")
        _, out, _ = self.record(py("import os; print('NONCE' in ''.join(os.environ))"))
        self.assertNotIn("OWNER_MERGE_PLATFORM_NONCE", out)

    def test_a_declared_platform_needs_an_absolute_program_outside_the_worktree(self):
        for label, argv in {"relative": ["python3", "-c", "pass"], "inside worktree": [os.path.join(self.wt, "run.sh")]}.items():
            with self.subTest(label):
                code, out, err = self.record_declared(argv)
                self.assertEqual((code, out), (2, ""))
                self.assertIn("declares a platform", err)

    def test_an_undeclared_check_records_no_platform(self):
        _, out, _ = self.record(py("print('x')"))
        self.assertNotIn("platform", json.loads(out.split(" ", 1)[1])["commands"][0])

    # SPE-259: a check may also declare the CPU architecture its probe proves (four-token probe line).
    NONCE = "os.environ['OWNER_MERGE_PLATFORM_NONCE']"

    def record_arch(self, command, platform="linux", arch="x86_64"):
        e = self.entry(command)
        e["platforms"], e["archs"] = {"c0": platform}, {"c0": arch}
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rec.record(REPO, 7, "main", self.wt, e, self.logs)
        return code, out.getvalue(), err.getvalue()

    def arch_probe(self, tail=" linux x86_64", nonce_expr=NONCE, extra=""):
        return py(f"import os; {extra}print('OWNER-MERGE-PLATFORM ' + {nonce_expr} + '{tail}')")

    def arch_exit(self, out):
        return json.loads(out.split(" ", 1)[1])["commands"][0]["exit_code"]

    def test_a_declared_arch_is_recorded_only_when_the_four_token_probe_proves_it(self):
        code, out, _ = self.record_arch(self.arch_probe())
        self.assertEqual(code, 0)
        record = json.loads(out.split(" ", 1)[1])
        self.assertEqual({k: record["commands"][0][k] for k in ("exit_code", "platform", "arch")}, {"exit_code": 0, "platform": "linux", "arch": "x86_64"})
        omg.parse_local_record(record)
        code, out, _ = self.record_arch(self.arch_probe(" linux aarch64"), arch="aarch64")
        self.assertEqual((code, json.loads(out.split(" ", 1)[1])["commands"][0]["arch"]), (0, "aarch64"))

    def test_a_declared_arch_is_not_proven_by_a_wrong_missing_or_forged_probe(self):
        cases = {"three-token line only": self.arch_probe(" linux"),
                 "aarch64 container for an x86_64 declaration": self.arch_probe(" linux aarch64"),
                 "wrong platform": self.arch_probe(" darwin x86_64"),
                 "unnormalized arch": self.arch_probe(" linux amd64"),
                 "guessed nonce": self.arch_probe(nonce_expr="'0' * 32"),
                 "no probe": py("print('no probe')"),
                 "extra token": self.arch_probe(" linux x86_64 extra"),
                 "conflicting arch line": self.arch_probe(extra="print('OWNER-MERGE-PLATFORM ' + os.environ['OWNER_MERGE_PLATFORM_NONCE'] + ' linux aarch64'); "),
                 "extra three-token line": self.arch_probe(extra="print('OWNER-MERGE-PLATFORM ' + os.environ['OWNER_MERGE_PLATFORM_NONCE'] + ' linux'); ")}
        for label, command in cases.items():
            with self.subTest(label):
                code, out, _ = self.record_arch(command)
                self.assertEqual(code, 1)
                self.assertEqual(self.arch_exit(out), rec.PROBE_EXIT)

    def test_a_failed_arch_probe_never_records_a_pass_and_a_failing_check_keeps_its_exit(self):
        code, out, _ = self.record_arch(self.arch_probe(" linux aarch64"))
        self.assertNotEqual(self.arch_exit(out), 0)
        code, out, _ = self.record_arch(py("import os, sys; print('OWNER-MERGE-PLATFORM ' + os.environ['OWNER_MERGE_PLATFORM_NONCE'] + ' linux x86_64'); sys.exit(4)"))
        self.assertEqual(self.arch_exit(out), 4)

    def test_the_four_token_line_does_not_prove_a_platform_only_declaration(self):
        code, out, _ = self.record_declared(self.arch_probe(" linux x86_64"))
        self.assertEqual((code, self.arch_exit(out)), (1, rec.PROBE_EXIT))

    def test_platform_only_checks_record_no_arch(self):
        _, out, _ = self.record_declared(self.probe())
        self.assertNotIn("arch", json.loads(out.split(" ", 1)[1])["commands"][0])

    def test_argv_is_never_given_to_a_shell(self):
        _, out, _ = self.record(py(f"import sys; print(sys.argv)") + [f"; touch {self.marker}", f"$(touch {self.marker})", "`id`"])
        self.assertFalse(os.path.exists(self.marker))
        self.assertEqual(json.loads(out.split(" ", 1)[1])["commands"][0]["exit_code"], 0)

    def test_secret_shaped_argv_refuses_and_nothing_runs(self):
        for bad in (["tool", "--token=abcdef"], ["tool", "password: hunter2"], ["tool", "ghp_" + "A" * 30], ["tool", "AKIA" + "A" * 16],
                    ["tool", "-----BEGIN PRIVATE KEY-----"]):
            with self.subTest(bad=bad[1][:10]):
                code, out, _ = self.record(py(f"open({self.marker!r}, 'w')"), bad)
                self.assertNotEqual(code, 0)
                self.assertEqual(out, "")
                self.assertFalse(os.path.exists(self.marker))

    def test_checks_run_with_a_scrubbed_environment_plus_the_owners_env(self):
        from unittest import mock
        dump = py("import os, sys; sys.stdout.write(','.join(sorted(os.environ)))")
        hostile = {"PYTHONPATH": "/x", "PYTHONHOME": "/x", "NODE_PATH": "/x", "VIRTUAL_ENV": "/x", "PYTHONSTARTUP": "/x", "PIP_INDEX_URL": "/x",
                   "LD_PRELOAD": "/x", "DYLD_INSERT_LIBRARIES": "/x", "SOME_TOKEN": "t", "CARGO_HOME": "/x", "RUSTFLAGS": "-C link-arg=x",
                   "RUST_LOG": "trace"}
        with mock.patch.dict(os.environ, hostile):
            self.record(dump, env={"OWNER_FIXED": "1"})
        log = pathlib.Path(self.logs, self.log_names()[0]).read_text().split(",")
        for key in hostile:
            self.assertNotIn(key, log)
        for key in ("PATH", "HOME", "OWNER_FIXED"):
            self.assertIn(key, log)

    def test_absent_resource_caps_keep_standalone_behavior(self):
        inherited = {key: value for key, value in os.environ.items()
                     if key not in ("CARGO_BUILD_JOBS", "RUST_TEST_THREADS", "NEXTEST_TEST_THREADS")}
        code = "import os; print(*(os.environ.get(k, '<unset>') for k in ('CARGO_BUILD_JOBS','RUST_TEST_THREADS','NEXTEST_TEST_THREADS')), sep='\\n')"
        with mock.patch.dict(os.environ, inherited, clear=True):
            result, _, err = self.record(py(code))
        self.assertEqual(result, 0)
        self.assertEqual(self.log_text().splitlines(), ["<unset>", "<unset>", "<unset>"])
        self.assertIn("none (standalone behavior)", err)

    def test_inherited_resource_caps_are_forwarded_without_broad_cargo_or_rust_environment(self):
        code = "import os; print(*(os.environ.get(k, '<unset>') for k in ('CARGO_BUILD_JOBS','RUST_TEST_THREADS','NEXTEST_TEST_THREADS','CARGO_HOME','RUSTFLAGS','RUST_LOG')), sep='\\n')"
        caps = {"CARGO_BUILD_JOBS": "3", "RUST_TEST_THREADS": "3", "NEXTEST_TEST_THREADS": "3"}
        with mock.patch.dict(os.environ, {**caps, "CARGO_HOME": "/private", "RUSTFLAGS": "-C link-arg=x", "RUST_LOG": "trace"}):
            result, out, err = self.record(py(code))
        self.assertEqual(result, 0)
        self.assertEqual(self.log_text().splitlines(), ["3", "3", "3", "<unset>", "<unset>", "<unset>"])
        self.assertIn("CARGO_BUILD_JOBS=3", err)
        self.assertIn("RUST_TEST_THREADS=3", err)
        self.assertIn("NEXTEST_TEST_THREADS=3", err)

    def test_configured_resource_limits_are_minimized_with_inherited_caps(self):
        code = "import os; print(*(os.environ.get(k, '<unset>') for k in ('CARGO_BUILD_JOBS','RUST_TEST_THREADS','NEXTEST_TEST_THREADS')), sep='\\n')"
        caps = {"CARGO_BUILD_JOBS": "8", "RUST_TEST_THREADS": "6", "NEXTEST_TEST_THREADS": "4"}
        configured = {"CARGO_BUILD_JOBS": "3", "RUST_TEST_THREADS": "9", "NEXTEST_TEST_THREADS": "2"}
        with mock.patch.dict(os.environ, caps):
            result, out, err = self.record(py(code), env=configured)
        self.assertEqual(result, 0)
        self.assertEqual(self.log_text().splitlines(), ["3", "6", "2"])
        self.assertEqual(json.loads(out.split(" ", 1)[1])["env"], configured)
        self.assertIn("CARGO_BUILD_JOBS=3", err)
        self.assertIn("RUST_TEST_THREADS=6", err)
        self.assertIn("NEXTEST_TEST_THREADS=2", err)

    def test_inherited_resource_caps_are_snapshotted_once_across_checks(self):
        code = "import os; print(os.environ.get('CARGO_BUILD_JOBS','<unset>'))"
        original = rec.run_check
        calls = []
        def change_after_first(*args, **kwargs):
            result = original(*args, **kwargs)
            calls.append(True)
            if len(calls) == 1:
                os.environ["CARGO_BUILD_JOBS"] = "1"
            return result
        with mock.patch.dict(os.environ, {"CARGO_BUILD_JOBS": "3"}), mock.patch.object(rec, "run_check", change_after_first):
            result, _, _ = self.record(py(code), py(code))
        self.assertEqual(result, 0)
        logs = [pathlib.Path(self.logs, name).read_text().strip() for name in self.log_names()]
        self.assertEqual(logs, ["3", "3"])

    def test_invalid_inherited_caps_refuse_before_execution_and_log_truncation(self):
        bad_values = ("", "0", "-1", "+2", "1.5", "2x", " 2", "２", "1025", "9" * 100)
        for key in ("CARGO_BUILD_JOBS", "RUST_TEST_THREADS", "NEXTEST_TEST_THREADS"):
            for value in bad_values:
                with self.subTest(key=key, value=value):
                    os.makedirs(self.logs, mode=0o700, exist_ok=True)
                    path = rec.log_path(self.logs, "c0", self.head, f"{REPO.replace('/', '__')}-7")
                    pathlib.Path(path).write_bytes(b"preserve existing log")
                    os.chmod(path, 0o600)
                    with mock.patch.dict(os.environ, {key: value}):
                        code, out, _ = self.record(py(f"open({self.marker!r}, 'w')"))
                    self.assertEqual((code, out), (2, ""))
                    self.assertFalse(os.path.exists(self.marker))
                    self.assertEqual(pathlib.Path(path).read_bytes(), b"preserve existing log")

    def test_invalid_configured_resource_limits_refuse_before_execution_and_log_truncation(self):
        for key in ("CARGO_BUILD_JOBS", "RUST_TEST_THREADS", "NEXTEST_TEST_THREADS"):
            for value in ("", "0", "-2", "+3", " 3", "3x", "３", "1025", "9" * 100):
                with self.subTest(key=key, value=value):
                    os.makedirs(self.logs, mode=0o700, exist_ok=True)
                    path = rec.log_path(self.logs, "c0", self.head, f"{REPO.replace('/', '__')}-7")
                    pathlib.Path(path).write_bytes(b"preserve existing log")
                    os.chmod(path, 0o600)
                    code, out, _ = self.record(py(f"open({self.marker!r}, 'w')"), env={key: value})
                    self.assertEqual((code, out), (2, ""))
                    self.assertFalse(os.path.exists(self.marker))
                    self.assertEqual(pathlib.Path(path).read_bytes(), b"preserve existing log")

    def test_a_failure_is_still_printed_when_the_checks_also_dirtied_the_tree(self):
        made = os.path.join(self.wt, "made.txt")
        code, out, _ = self.record(py(f"open({made!r}, 'w'); raise SystemExit(4)"))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.split(" ", 1)[1])["commands"][0]["exit_code"], 4)

    def test_the_evidence_directory_is_made_private_and_log_files_are_checked(self):
        os.mkdir(self.logs, 0o755)
        self.assertEqual(self.record(py("pass"))[0], 0)
        self.assertEqual(stat.S_IMODE(os.stat(self.logs).st_mode), 0o700)
        name = self.log_names()[0]
        os.chmod(os.path.join(self.logs, name), 0o644)
        code, out, _ = self.record(py(f"open({self.marker!r}, 'w')"))   # same head and check name: the existing log has another mode
        self.assertEqual((code, out), (2, ""))
        self.assertFalse(os.path.exists(self.marker))
        os.remove(os.path.join(self.logs, name))
        os.symlink(self.marker, os.path.join(self.logs, name))
        self.assertEqual(self.record(py("pass"))[0], 2)

    def test_the_directory_must_be_owned_by_the_caller_and_not_a_symlink(self):
        real = os.path.join(self.tmp.name, "elsewhere")
        os.mkdir(real, 0o700)
        os.symlink(real, self.logs)
        self.assertEqual(self.record(py("pass"))[0], 2)

    def test_ambient_git_variables_cannot_redirect_the_recorders_git_calls(self):
        from unittest import mock
        other = os.path.join(os.path.realpath(self.tmp.name), "b")
        os.mkdir(other)
        git(other, "init", "-q", "-b", "main")
        pathlib.Path(other, "dirty.txt").write_text("x")
        env = {"GIT_DIR": os.path.join(self.wt, ".git"), "GIT_WORK_TREE": self.wt, "GIT_INDEX_FILE": os.path.join(self.wt, ".git", "index")}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rec.record(REPO, 7, "main", other, self.entry(py(f"open({self.marker!r}, 'w')")), self.logs)
        self.assertEqual((code, out.getvalue()), (2, ""))
        self.assertFalse(os.path.exists(self.marker))

    def test_the_worktree_must_be_the_top_of_its_repository(self):
        sub = os.path.join(self.wt, "sub")
        os.mkdir(sub)
        pathlib.Path(sub, "f.txt").write_text("x")
        git(self.wt, "add", "sub/f.txt")
        git(self.wt, "commit", "-q", "-m", "sub")
        self.pr_info["headRefOid"] = git(self.wt, "rev-parse", "HEAD")
        code, out, err = self.record(py("pass"))
        self.assertEqual(code, 0)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(rec.record(REPO, 7, "main", sub, self.entry(py("pass")), self.logs), 2)
        self.assertEqual(out.getvalue(), "")

    def test_the_owners_env_is_written_into_the_record(self):
        _, out, _ = self.record(py("pass"), env={"CI": "1"})
        parsed = json.loads(out.split(" ", 1)[1])
        self.assertEqual(parsed["env"], {"CI": "1"})
        omg.parse_local_record(parsed)

    def test_two_checks_sharing_a_log_name_are_refused(self):
        entry = {"checks": [("a b", ("true",)), ("a_b", ("true",))], "max_age_hours": 24, "pinned_paths": (), "not_covered": [], "env": {}}
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(rec.record(REPO, 7, "main", self.wt, entry, self.logs), 2)
        self.assertEqual(out.getvalue(), "")

    def test_a_config_outside_the_owner_config_root_is_refused(self):
        cfg = os.path.join(os.path.realpath(self.tmp.name), "local-first-ci.json")
        pathlib.Path(cfg).write_text(json.dumps({"schema": 1, "repos": {REPO: {"checks": [{"name": "c0", "argv": ["true"]}]}}}))
        os.chmod(cfg, 0o600)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()) as out:
            code = rec.main(["record", "--repo", REPO, "--pr", "7", "--base", "main", "--worktree", self.wt, "--config", cfg])
        self.assertEqual((code, out.getvalue()), (2, ""))

    def test_a_repo_missing_from_the_trust_file_is_refused(self):
        cfg = os.path.join(os.path.realpath(self.tmp.name), "local")
        os.mkdir(cfg, 0o700)
        path = os.path.join(cfg, "local-first-ci.json")
        pathlib.Path(path).write_text(json.dumps({"schema": 1, "repos": {"Chisanan232/other": {"checks": [{"name": "c0", "argv": ["true"]}]}}}))
        os.chmod(path, 0o600)
        with self.assertRaises(ValueError):
            rec.load_entry(REPO, path, cfg)

    def log_text(self):
        return pathlib.Path(self.logs, self.log_names()[0]).read_text()

    def test_a_ticket_keyed_pr_is_recorded_with_the_key_masked_but_the_checks_see_the_true_values(self):
        """The Jira GitHub app edits any comment naming an issue key, which the gate then refuses as edited: the posted record must carry none."""
        self.pr_info.update(headRefName="mvp-1.0/HORO-2549/feat/x", title="[HORO-2549] feat: x")
        dump = py("import os; print(*(os.environ.get(k, '<unset>') for k in ('PULL_BRANCH', 'PR_TITLE')), sep='\\n')")
        code, out, err = self.record(dump)
        self.assertEqual(code, 0)
        self.assertEqual(self.log_text().split("\n")[:2], ["mvp-1.0/HORO-2549/feat/x", "[HORO-2549] feat: x"])   # checks run with the true values
        self.assertIsNone(omg.ISSUE_KEY_RE.search(out), out)
        parsed = json.loads(out.split(" ", 1)[1])
        self.assertEqual(parsed["context"], {"PULL_BRANCH": "mvp-1.0/HORO_2549/feat/x", "PR_TITLE": "[HORO_2549] feat: x", "GIT_BASE": self.base_sha})
        omg.parse_local_record(parsed)
        tag = "%s-7" % REPO.replace("/", "__")
        persisted = json.loads(pathlib.Path(rec.record_path(self.logs, self.head, tag)).read_text())
        self.assertEqual(persisted, parsed)   # the standing-admin check requires the private record to equal the posted one

    def test_checks_get_the_hosted_context_and_the_record_carries_it(self):
        dump = py("import os; print(*(os.environ.get(k, '<unset>') for k in ('PULL_BRANCH', 'PR_TITLE', 'GIT_BASE', 'CARGO_TARGET_DIR')), sep='\\n')")
        code, out, err = self.record(dump)
        self.assertEqual(code, 0)
        self.assertEqual(self.log_text().split("\n")[:4], ["feat/x", "feat: x", self.base_sha, os.path.join(self.wt, "target")])
        parsed = json.loads(out.split(" ", 1)[1])
        self.assertEqual(parsed["context"], {"PULL_BRANCH": "feat/x", "PR_TITLE": "feat: x", "GIT_BASE": self.base_sha})
        omg.parse_local_record(parsed)
        self.assertEqual(self.gh_calls, [("pr", "view", "7", "--repo", REPO, "--json", "headRefName,headRefOid,title")])
        self.assertIn("CARGO_TARGET_DIR", err)
        self.assertNotIn("feat: x", err)   # names only

    def test_ambient_context_variables_are_not_forwarded(self):
        dump = py("import os; print(*(os.environ.get(k, '<unset>') for k in ('PULL_BRANCH', 'PR_TITLE', 'GIT_BASE', 'CARGO_TARGET_DIR')), sep='\\n')")
        ambient = {"PULL_BRANCH": "evil", "PR_TITLE": "evil", "GIT_BASE": "evil", "CARGO_TARGET_DIR": "/evil"}
        with mock.patch.dict(os.environ, ambient):
            self.assertEqual(self.record(dump)[0], 0)
        text = self.log_text()
        self.assertNotIn("evil", text)
        self.assertIn("feat/x", text)

    def test_a_pr_head_other_than_the_worktree_head_refuses(self):
        self.pr_info = dict(self.pr_info, headRefOid="c" * 40)
        code, out, err = self.record(py(f"open({self.marker!r}, 'w')"))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("not the worktree HEAD", err)
        self.assertFalse(os.path.exists(self.marker))

    def test_a_gh_failure_refuses_before_any_check(self):
        self.pr_info = RuntimeError("gh pr view failed: boom")
        code, out, err = self.record(py(f"open({self.marker!r}, 'w')"))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("cannot read the PR", err)
        self.assertFalse(os.path.exists(self.marker))

    def test_malformed_pr_fields_refuse(self):
        good = dict(self.pr_info)
        for label, bad in (("ref space", {"headRefName": "a b"}), ("ref empty", {"headRefName": ""}), ("ref long", {"headRefName": "a" * 201}),
                           ("ref type", {"headRefName": 5}), ("title empty", {"title": ""}), ("title long", {"title": "t" * 501}),
                           ("title newline", {"title": "a\nb"}), ("title control", {"title": "a\x1bb"}), ("title type", {"title": None}),
                           ("missing ref", {"headRefName": None})):
            with self.subTest(label):
                self.pr_info = dict(good, **bad)
                code, out, _ = self.record(py(f"open({self.marker!r}, 'w')"))
                self.assertEqual((code, out), (2, ""))
                self.assertFalse(os.path.exists(self.marker))
        self.pr_info = ["not", "a", "dict"]
        self.assertEqual(self.record(py("pass"))[0], 2)


REVIEWER = "claude-independent-agent"


class Evidence(unittest.TestCase):
    """`evidence` builds the runner's review-evidence file from a persisted record, in a temp HOME (no live state is touched)."""
    entry, fake_gh, tearDown = Recorder.entry, Recorder.fake_gh, Recorder.tearDown

    def setUp(self):
        Recorder.setUp(self)
        self.home = os.path.join(self.tmp.name, "home")
        self.logs = os.path.join(self.home, ".claude", "owner-merge-evidence")
        self.allow = os.path.join(self.home, ".claude", "owner-merge-runner-allowlist.json")
        os.makedirs(os.path.dirname(self.allow), mode=0o700)
        self.write_allow(["c0", "c1"])
        self.review_at = rec.stamp(time.time() - 60)
        self.comments = [{"author": {"login": "me"}, "createdAt": self.review_at,
                          "body": f"OWNER-MERGE-REVIEW head={self.head} verdict=PASS blocking=0 reviewer={REVIEWER}"}]
        self.live = {"headRefOid": self.head, "baseRefName": "main", "headRefName": "feat/x", "title": "feat: x"}
        self.live_base = self.base_sha
        self.gql = []
        patcher = mock.patch.object(runner_mod, "dir_chain_problems", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.checks = (py("print('one')"), py("print('two')"))
        self.record_it()

    def write_allow(self, required, **extra):
        cfg = {"required_checks": [], "reviewers": [REVIEWER], "required_local_checks": required, **extra}
        if os.path.lexists(self.allow):
            os.unlink(self.allow)
        with open(self.allow, "w") as f:
            json.dump({"repos": {REPO: cfg}}, f)
        os.chmod(self.allow, 0o600)

    def record_it(self, *checks):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": self.home}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.code = rec.record(REPO, 7, "main", self.wt, self.entry(*(checks or self.checks)), "~/.claude/owner-merge-evidence")
        self.printed = out.getvalue()
        self.tag = f"{REPO.replace('/', '__')}-7"
        self.record_file = rec.record_path(self.logs, self.head, self.tag)
        self.evidence_file = os.path.join(self.logs, f"{self.tag}-{self.head[:12]}.json")

    def run_gh(self, *args):
        if args[:2] == ("api", "user"):
            return "me\n"
        if args[:2] == ("pr", "view"):
            if args[-1].endswith("comments"):
                return json.dumps({"headRefOid": self.live["headRefOid"], "comments": self.gql, "files": [], "statusCheckRollup": []})
            return json.dumps(self.live)
        if args[0] == "api" and "/compare/" in args[1]:
            return self.live_base + "\n"
        if args[0] == "api" and "comments" in args[1]:
            return json.dumps(self.comments)
        if args[:2] == ("api", "graphql") and "timelineItems" in " ".join(args) and getattr(self, "timeline", None) is not None:
            omg.read_only(args)
            nodes = [dict(c, databaseId=100 + i) for i, c in enumerate(self.timeline)]
            return json.dumps({"data": {"repository": {"pullRequest": {"timelineItems": {
                "filteredCount": len(nodes), "pageInfo": {"hasNextPage": False}, "nodes": nodes}}}}})
        raise AssertionError(args)

    def evidence(self, *extra, now=None, entry=None, run=None):
        argv = ["evidence", "--repo", REPO, "--pr", "7", "--head", self.head, "--allowlist", self.allow, *extra]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": self.home}), mock.patch.object(rec, "load_entry", return_value=entry or self.entry(*self.checks)), \
                mock.patch.object(rec.time, "time", return_value=now) if now else contextlib.nullcontext(), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rec.main(argv, run=run or self.run_gh)
        return code, out.getvalue(), err.getvalue()

    def refused(self, why, *extra, **kw):
        code, out, err = self.evidence(*extra, **kw)
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn(why, err)
        return err

    def test_record_file_is_private_and_equals_the_printed_line(self):
        self.assertEqual(self.code, 0)
        self.assertEqual(stat.S_IMODE(os.stat(self.record_file).st_mode), 0o600)
        self.assertEqual("OWNER-MERGE-LOCAL-CI " + pathlib.Path(self.record_file).read_text().strip(), self.printed.strip())
        self.assertEqual([n for n in os.listdir(self.logs) if n.endswith(".tmp")], [])

    def test_a_ticket_keyed_pr_evidence_takes_the_masked_record_and_refuses_the_unmasked_one(self):
        keyed = {"headRefName": "mvp-1.0/HORO-2549/feat/x", "title": "[HORO-2549] feat: x"}
        self.pr_info.update(keyed)
        self.live.update(keyed)
        os.unlink(self.record_file)
        self.record_it()
        self.assertEqual(self.code, 0)
        code, out, err = self.evidence()
        self.assertEqual(code, 0, err)
        raw = json.loads(pathlib.Path(self.record_file).read_text())
        self.assertEqual(raw["context"]["PULL_BRANCH"], "mvp-1.0/HORO_2549/feat/x")
        raw["context"].update(PULL_BRANCH=keyed["headRefName"], PR_TITLE=keyed["title"])
        os.unlink(self.record_file)
        pathlib.Path(self.record_file).write_text(json.dumps(raw, separators=(",", ":")) + "\n")
        os.chmod(self.record_file, 0o600)
        self.refused("PR head ref")

    def test_a_symlinked_record_target_is_refused_before_any_check_runs(self):
        os.unlink(self.record_file)
        os.symlink(self.marker, self.record_file)
        self.record_it(py(f"open({self.marker!r}, 'w')"))
        self.assertEqual(self.code, 2)
        self.assertFalse(os.path.exists(self.marker))

    def test_positive_path_passes_the_runners_own_validation(self):
        code, out, err = self.evidence()
        self.assertEqual(code, 0, err)
        path, digest = re.match(r"owner-merge-local-ci: evidence written (\S+) sha256 ([0-9a-f]{64})$", out.strip()).groups()
        self.assertEqual(path, self.evidence_file)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        cfg = runner_mod.repo_config(runner_mod.load_allowlist(self.allow), REPO)
        got, local = runner_mod.load_evidence(path, self.head, REPO, "7", "main", cfg, None, time.time())
        self.assertEqual((got, local), (digest, {"c0": 0, "c1": 0}))
        self.assertEqual(json.loads(pathlib.Path(path).read_text())["reviewer"], REVIEWER)

    def test_without_the_record_the_runner_refuses_what_the_old_flow_produced(self):
        ev = omg.evidence_json(REPO, 7, "main", self.head, REVIEWER, reviewed_at=self.review_at)
        pathlib.Path(self.evidence_file).write_text(json.dumps(ev))
        cfg = runner_mod.repo_config(runner_mod.load_allowlist(self.allow), REPO)
        with self.assertRaises(runner_mod.Refused):
            runner_mod.load_evidence(self.evidence_file, self.head, REPO, "7", "main", cfg, None, time.time())

    def test_idempotent_for_an_unchanged_record_and_upgrades_an_evidence_file_without_local_ci(self):
        pathlib.Path(self.evidence_file).write_text(json.dumps(omg.evidence_json(REPO, 7, "main", self.head, REVIEWER, reviewed_at=self.review_at)))
        os.chmod(self.evidence_file, 0o600)
        self.assertIn("replaced", self.evidence()[1])
        first = pathlib.Path(self.evidence_file).read_bytes()
        code, out, _ = self.evidence()
        self.assertEqual(code, 0)
        self.assertIn("unchanged", out)
        self.assertEqual(pathlib.Path(self.evidence_file).read_bytes(), first)

    def test_log_digest_mismatch_refuses(self):
        log = rec.log_path(self.logs, "c0", self.head, self.tag)
        pathlib.Path(log).write_text("tampered")
        self.refused("does not match the recorded SHA-256")
        self.assertFalse(os.path.exists(self.evidence_file))

    def test_missing_log_and_symlinked_log_refuse(self):
        log = rec.log_path(self.logs, "c1", self.head, self.tag)
        os.rename(log, log + ".moved")
        self.refused("cannot be opened")
        os.symlink(log + ".moved", log)
        self.refused("cannot be opened")

    def test_head_mismatch_with_the_live_pr_refuses(self):
        self.live["headRefOid"] = "1" * 40
        self.refused("live PR head")

    def test_head_argument_must_equal_the_recorded_head(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": self.home}), contextlib.redirect_stderr(err):
            code = rec.main(["evidence", "--repo", REPO, "--pr", "7", "--head", "2" * 40, "--allowlist", self.allow], run=self.run_gh)
        self.assertEqual(code, 2)

    def test_base_and_head_ref_mismatches_refuse(self):
        self.live["baseRefName"] = "develop"
        self.refused("base")
        self.live["baseRefName"] = "main"
        self.live["headRefName"] = "other"
        self.refused("different PR head ref")
        self.live["headRefName"] = "feat/x"
        self.refused("base", "--base", "develop")

    def test_wrong_repo_or_pr_in_the_record_refuses(self):
        data = json.loads(pathlib.Path(self.record_file).read_text())
        for field, value in (("repo", "Chisanan232/other"), ("pr", 8)):
            with self.subTest(field):
                pathlib.Path(self.record_file).write_text(json.dumps(dict(data, **{field: value})))
                self.refused("another repo, PR or head")

    def test_missing_required_name_refuses(self):
        self.write_allow(["c0", "c1", "c2"])
        self.refused("lacks required local checks: c2")
        self.write_allow(["c0"])
        self.refused("lacks required", "--require", "ghost")

    def test_nonzero_exit_refuses(self):
        self.record_it(py("print('one')"), py("import sys; sys.exit(3)"))
        self.assertEqual(self.code, 1)
        self.checks = (py("print('one')"), py("import sys; sys.exit(3)"))
        self.refused("did not pass: c1")

    def test_record_that_differs_from_the_trust_file_refuses(self):
        self.refused("differ from the owner's trust file", entry=self.entry(*self.checks, py("print('extra')")))
        self.refused("differ from the owner's trust file", entry=self.entry(*self.checks, env={"X": "1"}))

    def test_a_forged_extra_command_is_refused(self):
        data = json.loads(pathlib.Path(self.record_file).read_text())
        data["commands"].append(dict(data["commands"][0], name="c9"))
        pathlib.Path(self.record_file).write_text(json.dumps(data))
        self.refused("differ from the owner's trust file")

    def declared_checks(self):
        probe = py("import os; print('OWNER-MERGE-PLATFORM ' + os.environ['OWNER_MERGE_PLATFORM_NONCE'] + ' linux')")
        return (py("print('one')"), probe)

    def declared_entry(self, platforms=None):
        e = self.entry(*self.declared_checks())
        e["platforms"] = {"c1": "linux"} if platforms is None else platforms
        return e

    def record_declared(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": self.home}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.code = rec.record(REPO, 7, "main", self.wt, self.declared_entry(), "~/.claude/owner-merge-evidence")
        self.assertEqual(self.code, 0)

    def test_a_proven_platform_flows_into_evidence_and_the_runner_accepts_it(self):
        self.record_declared()
        code, out, err = self.evidence(entry=self.declared_entry())
        self.assertEqual(code, 0, err)
        checks = json.loads(pathlib.Path(self.evidence_file).read_text())["local_ci"]["checks"]
        self.assertEqual(checks, [{"name": "c0", "exit_code": 0, "tests": 0}, {"name": "c1", "exit_code": 0, "tests": 0, "platform": "linux"}])
        cfg = runner_mod.repo_config(runner_mod.load_allowlist(self.allow), REPO)
        _, local = runner_mod.load_evidence(self.evidence_file, self.head, REPO, "7", "main", cfg, None, time.time())
        self.assertEqual(local.platforms, {"c1": "linux"})

    def test_evidence_refuses_when_recorded_platforms_differ_from_the_trust_file(self):
        self.record_declared()
        self.refused("platforms differ", entry=self.declared_entry(platforms={}))
        self.refused("platforms differ", entry=self.declared_entry(platforms={"c1": "darwin"}))

    def test_a_forged_platform_in_the_record_is_refused(self):
        data = json.loads(pathlib.Path(self.record_file).read_text())
        data["commands"][1]["platform"] = "linux"
        pathlib.Path(self.record_file).write_text(json.dumps(data))
        self.refused("platforms differ")

    def arch_checks(self, tail=" linux x86_64"):
        probe = py(f"import os; print('OWNER-MERGE-PLATFORM ' + os.environ['OWNER_MERGE_PLATFORM_NONCE'] + '{tail}')")
        return (py("print('one')"), probe)

    def arch_entry(self, archs=None, tail=" linux x86_64"):
        e = self.entry(*self.arch_checks(tail))
        e["platforms"] = {"c1": "linux"}
        e["archs"] = {"c1": "x86_64"} if archs is None else archs
        return e

    def record_arch(self, entry):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": self.home}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = rec.record(REPO, 7, "main", self.wt, entry, "~/.claude/owner-merge-evidence")
        return code

    def test_a_proven_arch_flows_into_signed_evidence_and_the_runner_reads_it(self):
        self.assertEqual(self.record_arch(self.arch_entry()), 0)
        code, out, err = self.evidence(entry=self.arch_entry())
        self.assertEqual(code, 0, err)
        checks = json.loads(pathlib.Path(self.evidence_file).read_text())["local_ci"]["checks"]
        self.assertEqual(checks[1], {"name": "c1", "exit_code": 0, "tests": 0, "platform": "linux", "arch": "x86_64"})
        self.assertNotIn("arch", checks[0])
        cfg = runner_mod.repo_config(runner_mod.load_allowlist(self.allow), REPO)
        _, local = runner_mod.load_evidence(self.evidence_file, self.head, REPO, "7", "main", cfg, None, time.time())
        self.assertEqual((local.platforms, local.archs), ({"c1": "linux"}, {"c1": "x86_64"}))

    def test_evidence_refuses_when_recorded_archs_differ_from_the_trust_file(self):
        self.assertEqual(self.record_arch(self.arch_entry()), 0)
        self.refused("architectures differ", entry=self.arch_entry(archs={}))
        self.refused("architectures differ", entry=self.arch_entry(archs={"c1": "aarch64"}))

    def test_a_forged_arch_in_the_record_is_refused(self):
        data = json.loads(pathlib.Path(self.record_file).read_text())
        data["commands"][1]["arch"] = "x86_64"   # an arch without a platform is not even a well-formed record
        pathlib.Path(self.record_file).write_text(json.dumps(data))
        self.refused("malformed")
        data["commands"][1]["platform"] = "linux"
        pathlib.Path(self.record_file).write_text(json.dumps(data))
        self.refused("platforms differ")

    def test_an_aarch64_run_does_not_become_x86_64_evidence(self):
        self.assertEqual(self.record_arch(self.arch_entry(archs={"c1": "aarch64"}, tail=" linux aarch64")), 0)
        self.refused("architectures differ", entry=self.arch_entry(archs={"c1": "x86_64"}, tail=" linux aarch64"))

    def test_stale_record_refuses(self):
        self.refused("stale", now=time.time() + 25 * 3600)
        self.write_allow(["c0", "c1"], max_evidence_age_hours=1)
        self.refused("stale", now=time.time() + 2 * 3600)

    def test_record_file_must_be_private_and_not_a_link(self):
        os.chmod(self.record_file, 0o644)
        self.refused("mode 0600")
        os.chmod(self.record_file, 0o600)
        moved = self.record_file + ".moved"
        os.rename(self.record_file, moved)
        os.symlink(moved, self.record_file)
        self.refused("cannot be opened")

    def test_hand_edited_or_duplicate_key_record_refuses(self):
        text = pathlib.Path(self.record_file).read_text()
        pathlib.Path(self.record_file).write_text(text.replace('"schema":1', '"schema":1,"schema":1', 1))
        self.refused("not valid JSON")
        pathlib.Path(self.record_file).write_text("{}")
        self.refused("malformed")

    def test_missing_or_other_head_review_comment_refuses(self):
        self.comments = []
        self.refused("no OWNER-MERGE-REVIEW comment")
        self.comments = [{"author": {"login": "someone"}, "createdAt": self.review_at,
                          "body": f"OWNER-MERGE-REVIEW head={self.head} verdict=PASS blocking=0 reviewer={REVIEWER}"}]
        self.refused("no OWNER-MERGE-REVIEW comment")

    def test_a_failing_blocked_or_self_review_comment_never_becomes_pass_evidence(self):
        line = self.comments[0]["body"]
        for label, bodies in (("newest FAIL", [line, line.replace("verdict=PASS", "verdict=FAIL")]),
                              ("older FAIL", [line.replace("verdict=PASS", "verdict=FAIL"), line]),
                              ("blocking", [line.replace("blocking=0", "blocking=1")]),
                              ("self", [line.replace(REVIEWER, "self")]), ("login", [line.replace(REVIEWER, "me")])):
            with self.subTest(label):
                self.comments = [dict(self.comments[0], body=b, createdAt=rec.stamp(time.time() - 60 + i)) for i, b in enumerate(bodies)]
                self.refused("review comment")
                self.assertFalse(os.path.exists(self.evidence_file))

    def test_reviewer_comes_from_the_comment_and_is_never_invented(self):
        self.refused("--reviewer differs", "--reviewer", "someone-else")
        self.comments[0]["body"] = self.comments[0]["body"].replace(REVIEWER, "unlisted-reviewer")
        self.refused("not in the allowlisted reviewers")

    def test_existing_evidence_for_another_head_or_a_link_is_not_overwritten(self):
        other = omg.evidence_json(REPO, 7, "main", "3" * 40, REVIEWER)
        pathlib.Path(self.evidence_file).write_text(json.dumps(other))
        os.chmod(self.evidence_file, 0o600)
        self.refused("another repo, PR or head")
        self.assertEqual(json.loads(pathlib.Path(self.evidence_file).read_text())["head"], "3" * 40)
        os.unlink(self.evidence_file)
        os.symlink(self.marker, self.evidence_file)
        self.refused("cannot be opened")
        self.assertFalse(os.path.exists(self.marker))

    def test_signed_allowlist_needs_a_key_and_signs_with_it(self):
        self.write_allow(["c0", "c1"], require_signed_evidence=True)
        with open(self.allow) as f:
            data = json.load(f)
        data["evidence_key_file"] = os.path.join(self.home, "key")
        pathlib.Path(self.allow).write_text(json.dumps(data))
        key = pathlib.Path(self.home, "key")
        key.write_bytes(b"k" * 40)
        os.chmod(key, 0o600)
        self.refused("requires signed evidence")
        code, out, err = self.evidence("--key-file", str(key))
        self.assertEqual(code, 0, err)
        cfg = runner_mod.repo_config(runner_mod.load_allowlist(self.allow), REPO)
        runner_mod.load_evidence(self.evidence_file, self.head, REPO, "7", "main", cfg, runner_mod.load_key(str(key)), time.time())

    def posted(self, **over):
        return dict({"author": {"login": "me"}, "createdAt": rec.stamp(time.time() + 5), "body": self.printed.strip(),
                     "includesCreatedEdit": False, "isMinimized": False}, **over)

    def test_fallback_uses_only_the_line_the_authenticated_user_posted(self):
        os.unlink(self.record_file)
        self.refused("cannot be opened")
        for label, comment in (("other author", self.posted(author={"login": "intruder"})),
                               ("fenced", self.posted(body="```\n" + self.printed.strip() + "\n```")),
                               ("tilde fenced", self.posted(body="~~~\n" + self.printed.strip() + "\n~~~")),
                               ("edited", self.posted(includesCreatedEdit=True)), ("minimized", self.posted(isMinimized=True)),
                               ("no integrity flags (REST only)", {k: v for k, v in self.posted().items() if not k.startswith("i")}),
                               ("posted before it finished", self.posted(createdAt="2020-01-01T00:00:00Z"))):
            with self.subTest(label):
                self.gql = self.comments + [comment]
                self.refused("", "--from-pr-comment")
        self.gql = self.comments + [self.posted()]
        self.comments = self.gql
        code, out, err = self.evidence("--from-pr-comment")
        self.assertEqual(code, 0, err)

    def test_fallback_on_an_issues_disabled_repo_takes_the_flags_from_the_pr_timeline(self):
        # SPE-186b: pr-view comments are empty and REST has no flags; the timeline supplies them for the REST twin only.
        os.unlink(self.record_file)
        flagged_review = dict(self.comments[0], includesCreatedEdit=False, isMinimized=False)
        rest_only = {k: v for k, v in self.posted().items() if not k.startswith("i")}
        self.comments = [self.comments[0], rest_only]
        self.gql = []
        self.refused("", "--from-pr-comment")                      # no timeline answer: REST alone never qualifies
        for label, copy in (("edited", dict(rest_only, includesCreatedEdit=True, isMinimized=False)),
                            ("minimized", dict(rest_only, includesCreatedEdit=False, isMinimized=True))):
            with self.subTest(label):
                self.timeline = [flagged_review, copy]
                self.refused("", "--from-pr-comment")
        self.timeline = [flagged_review, dict(rest_only, includesCreatedEdit=False, isMinimized=False)]
        code, out, err = self.evidence("--from-pr-comment")
        self.assertEqual(code, 0, err)

    def test_fallback_newest_record_decides_and_must_itself_be_clean(self):
        os.unlink(self.record_file)
        good, bad = self.posted(createdAt=rec.stamp(time.time() + 5)), self.posted(createdAt=rec.stamp(time.time() + 6), isMinimized=True)
        self.comments = self.gql = [self.comments[0], good, bad]
        self.refused("minimized", "--from-pr-comment")

    def test_a_base_that_moved_since_recording_refuses_and_a_matching_base_passes(self):
        self.live_base = "9" * 40
        self.refused("base moved since recording")
        self.assertFalse(os.path.exists(self.evidence_file))
        self.live_base = self.base_sha
        self.assertEqual(self.evidence()[0], 0)

    def test_pr_title_or_context_drift_refuses(self):
        self.live["title"] = "feat: renamed"
        self.refused("differ from the PR now")

    def test_run_at_is_the_earliest_start_so_a_late_command_cannot_freshen_a_stale_record(self):
        data = json.loads(pathlib.Path(self.record_file).read_text())
        now = time.time()
        data["commands"][0]["started_at"], data["commands"][0]["finished_at"] = rec.stamp(now - 23 * 3600), rec.stamp(now - 23 * 3600 + 5)
        data["commands"][1]["started_at"], data["commands"][1]["finished_at"] = rec.stamp(now - 3600), rec.stamp(now - 3600 + 5)
        pathlib.Path(self.record_file).write_text(json.dumps(data))
        self.refused("stale", now=now + 2 * 3600)      # earliest start is 25h old; the latest start would be only 3h old
        code, _, err = self.evidence(now=now)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(pathlib.Path(self.evidence_file).read_text())["local_ci"]["run_at"], rec.stamp(now - 23 * 3600))


class ExternalCargoTarget(Recorder):
    """SPE-217 opt-in `record --cargo-target-dir`: honoured only for the target a heavy-run external proof admitted."""
    UUID = "11111111-2222-3333-4444-555555555555"

    def setUp(self):
        super().setUp()
        base = os.path.realpath(self.tmp.name)
        self.mount = os.path.join(base, "vol")
        self.targets = os.path.join(self.mount, "ncc-build-outputs", "targets")
        os.makedirs(self.targets)
        self.target = os.path.join(self.targets, rec.external_target_name(REPO, 7, self.head), "target")
        self.enrol = os.path.join(base, "enrol.json")
        pathlib.Path(self.enrol).write_text(json.dumps({"mount": self.mount, "uuid": self.UUID, "reservations": os.path.join(self.mount, "r")}))
        os.chmod(self.enrol, 0o600)
        self.resdir = os.path.join(self.mount, "r")
        os.makedirs(self.resdir)
        self.reserve(self.target, os.getpid())

    def reserve(self, target, pid, name="job"):
        path = os.path.join(self.resdir, name + ".res")
        pathlib.Path(path).write_text(json.dumps({"id": name, "gib": 10, "pid": pid, "ts": time.time(), "target": target}))
        os.chmod(path, 0o600)

    def check(self, path=None, exported=None, uuid=None, enrol=None):
        path = self.target if path is None else path
        env = {"CARGO_TARGET_DIR": self.target if exported is None else exported}
        return rec.external_cargo_target(path, env, enrol or self.enrol, uuid_of=lambda _mount: self.UUID if uuid is None else uuid)

    def test_the_admitted_target_inside_the_enrolled_volume_is_accepted(self):
        real, why = self.check()
        self.assertIsNone(why)
        self.assertEqual(real, os.path.realpath(self.target))

    def test_every_other_target_is_refused_with_no_fallback(self):
        cases = {
            "relative": dict(path="target"),
            "not what heavy-run exported": dict(exported=os.path.join(self.targets, "other", "target")),
            "nothing exported": dict(exported=""),
            "outside the volume": dict(path=os.path.join(self.tmp.name, "elsewhere", "target"), exported=os.path.join(self.tmp.name, "elsewhere", "target")),
            "the targets directory itself": dict(path=self.targets, exported=self.targets),
            "beside the targets directory": dict(path=os.path.join(self.mount, "ncc-build-outputs", "x", "target"),
                                                 exported=os.path.join(self.mount, "ncc-build-outputs", "x", "target")),
            "a protected name": dict(path=os.path.join(self.targets, "evidence-1", "target"), exported=os.path.join(self.targets, "evidence-1", "target")),
            "another volume mounted": dict(uuid="99999999-0000-0000-0000-000000000000"),
            "no volume mounted": dict(uuid=""),
        }
        for label, kwargs in cases.items():
            if kwargs.get("uuid") == "":
                real, why = rec.external_cargo_target(self.target, {"CARGO_TARGET_DIR": self.target}, self.enrol, uuid_of=lambda _m: None)
            else:
                real, why = self.check(**kwargs)
            self.assertIsNone(real, label)
            self.assertTrue(why, label)

    def test_a_missing_or_disabled_enrolment_refuses(self):
        self.assertIsNone(self.check(enrol=os.path.join(self.tmp.name, "absent.json"))[0])
        pathlib.Path(self.enrol).write_text(json.dumps({"mount": self.mount, "uuid": self.UUID, "reservations": self.mount, "enabled": False}))
        os.chmod(self.enrol, 0o600)
        self.assertIsNone(self.check()[0])

    def test_a_symlink_out_of_the_volume_is_refused(self):
        outside = os.path.join(self.tmp.name, "internal")
        os.makedirs(outside)
        link = os.path.join(self.targets, "escape")
        os.symlink(outside, link)
        real, why = self.check(path=os.path.join(link, "target"), exported=os.path.join(link, "target"))
        self.assertIsNone(real)
        self.assertTrue(why)

    def test_a_missing_dead_or_foreign_reservation_refuses(self):
        os.unlink(os.path.join(self.resdir, "job.res"))
        self.assertIsNone(self.check()[0])                                   # nothing reserved
        self.reserve(self.target, 2 ** 22 + 12345)
        self.assertIsNone(self.check()[0])                                   # owner process gone
        self.reserve(os.path.join(self.targets, "other", "target"), os.getpid())
        self.assertIsNone(self.check()[0])                                   # a hold for another target
        self.reserve(self.target, os.getpid())
        self.assertIsNone(self.check()[1])                                   # a live hold binding exactly this target is accepted

    def test_dotdot_trailing_slash_and_prefix_lookalikes_are_refused(self):
        for label, path in {"dotdot": os.path.join(self.targets, "wt-0123456789abcdef", "..", "..", "..", "x", "target"),
                            "lookalike sibling": os.path.join(self.mount, "ncc-build-outputs", "targets-evil", "wt", "target")}.items():
            real, why = self.check(path=path, exported=path)
            self.assertIsNone(real, label)
        real, why = self.check(path=self.target + "/")        # a trailing slash resolves to the same admitted directory
        self.assertEqual(real, os.path.realpath(self.target))

    def test_the_cli_refuses_with_exit_2_when_verification_itself_fails(self):
        with mock.patch.object(rec, "external_cargo_target", side_effect=OSError("boom")):
            code, _, err = self.record_from_cli(["--cargo-target-dir", self.target])
        self.assertEqual(code, 2)
        self.assertIn("could not be verified", err)
        self.assertFalse(os.path.exists(self.marker))

    def test_the_cli_runs_the_checks_in_the_admitted_target_when_everything_binds(self):
        with mock.patch.object(rec, "external_cargo_target", return_value=(os.path.realpath(self.target), None)):
            code, _, err = self.record_from_cli(["--cargo-target-dir", self.target])
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.exists(self.marker))
        self.assertIn("admitted external target", err)

    def printed_target(self, **kwargs):
        code, out, err = self.record(py("import os; print('T=' + os.environ['CARGO_TARGET_DIR'])"), **kwargs)
        self.assertEqual(code, 0, err)
        log = os.path.join(self.logs, [n for n in self.log_names()][0])
        return pathlib.Path(log).read_text()

    def test_without_the_flag_the_checks_still_build_in_the_worktree(self):
        self.assertIn("T=" + os.path.join(self.wt, "target"), self.printed_target())

    def test_with_the_flag_the_checks_build_in_the_admitted_external_target(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rec.record(REPO, 7, "main", self.wt, self.entry(py("import os; print('T=' + os.environ['CARGO_TARGET_DIR'])")), self.logs,
                              cargo_target=os.path.realpath(self.target))
        self.assertEqual(code, 0, err.getvalue())
        text = pathlib.Path(os.path.join(self.logs, self.log_names()[0])).read_text()
        self.assertIn("T=" + os.path.realpath(self.target), text)
        self.assertNotIn(os.path.join(self.wt, "target"), text)
        self.assertIn("admitted external target", err.getvalue())

    def test_the_recorder_refuses_a_target_not_isolated_to_this_repository_pr_and_head(self):
        other_head = os.path.join(self.targets, rec.external_target_name(REPO, 7, "f" * 40), "target")
        other_pr = os.path.join(self.targets, rec.external_target_name(REPO, 8, self.head), "target")
        other_repo = os.path.join(self.targets, rec.external_target_name("Chisanan232/other", 7, self.head), "target")
        shared_mirror = os.path.join(self.targets, ".cargo-0e4212c25785fa2c", "target")      # what default routing derives from a host-wide shared target
        for label, path in {"another head": other_head, "another PR": other_pr, "another repository": other_repo, "shared mirror": shared_mirror}.items():
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = rec.record(REPO, 7, "main", self.wt, self.entry(py(f"open({self.marker!r}, 'w')")), self.logs, cargo_target=os.path.realpath(path))
            self.assertEqual(code, 2, label)
            self.assertIn("directory of its own", err.getvalue(), label)
            self.assertFalse(os.path.exists(self.marker), label)                               # nothing ran
        self.assertTrue(rec.external_target_isolated(self.target, REPO, 7, self.head))

    def test_two_worktrees_or_heads_never_share_an_external_target_name(self):
        names = {rec.external_target_name(REPO, 7, "a" * 40), rec.external_target_name(REPO, 7, "b" * 40), rec.external_target_name(REPO, 8, "a" * 40),
                 rec.external_target_name("Chisanan232/other", 7, "a" * 40)}
        self.assertEqual(len(names), 4)
        self.assertFalse(rec.external_target_isolated("/x/y/target", REPO, 7, "a" * 40))
        self.assertFalse(rec.external_target_isolated(os.path.join("/x", rec.external_target_name(REPO, 7, "a" * 40), "target", "debug"), REPO, 7, "a" * 40))

    def test_default_routing_maps_a_shared_original_target_to_one_mirror_which_is_why_the_recorder_needs_its_own_name(self):
        spec = importlib.util.spec_from_file_location("ed_t", ROOT / "scripts/external_default.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        shared = "/Users/someone/.cargo/shared-target"
        self.assertEqual(mod.external_target_for(shared, "/V/ncc-build-outputs"), mod.external_target_for(shared, "/V/ncc-build-outputs"))
        self.assertFalse(rec.external_target_isolated(mod.external_target_for(shared, "/V/ncc-build-outputs"), REPO, 7, self.head))

    def test_the_cli_refuses_before_running_anything_when_the_target_is_not_admitted(self):
        code, _, err = self.record_from_cli(["--cargo-target-dir", os.path.join(self.tmp.name, "elsewhere", "target")])
        self.assertEqual(code, 2)
        self.assertIn("refused", err)
        self.assertFalse(os.path.exists(self.marker))
        self.assertEqual(self.gh_calls, [])


for _inherited in [n for n in dir(Recorder) if n.startswith("test_")]:   # reuse Recorder's helpers without re-running its tests
    setattr(ExternalCargoTarget, _inherited, None)


if __name__ == "__main__":
    unittest.main()
