#!/usr/bin/env python3
"""SPE-213 slice 1: the merge method is one named value in the gate and the runner, and 'merge' stays the only accepted one."""
import importlib.util
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gate = load("omg_plumbing", "scripts/owner-merge-gate.py")
runner = load("omr_plumbing", "scripts/owner-merge-runner.py")
HEAD, REPO = "a" * 40, "o/r"


class MergeMethodPlumbing(unittest.TestCase):
    def test_default_argv_and_command_are_the_historical_merge_commit_shape(self):
        self.assertEqual(runner.merge_argv(REPO, "7", HEAD), ["pr", "merge", "7", "--repo", REPO, "--merge", "--match-head-commit", HEAD])
        self.assertEqual(gate.merge_command({"pr": 7, "repo": REPO, "head": HEAD}),
                         f"gh pr merge 7 --repo {REPO} --merge --match-head-commit {HEAD}")

    def test_host_denied_prints_exactly_the_command_check_would_have_printed(self):
        out = gate.host_denied(REPO, 7, HEAD, "denied")
        self.assertEqual(out["blocked_operation"], gate.merge_command({"pr": 7, "repo": REPO, "head": HEAD}))

    def test_gate_and_runner_agree_on_every_method_the_gate_can_print(self):
        # The runner knows squash (it builds the argv itself); the gate prints a squash command only once its wiring lands.
        for method, flag in gate.MERGE_METHOD_FLAGS.items():
            self.assertEqual(runner.MERGE_METHOD_FLAGS[method], flag)

    def test_an_unknown_method_is_refused_not_guessed(self):
        for method in ("squash", "rebase", "", "--squash"):
            with self.assertRaises(KeyError):  # even squash: its argv carries a subject and body and has its own builder
                runner.merge_argv(REPO, "7", HEAD, method)
            with self.assertRaises(KeyError):
                gate.merge_command({"pr": 7, "repo": REPO, "head": HEAD, "merge_method": method})

    def test_the_runner_still_refuses_a_squash_shaped_argv(self):
        squash = ["pr", "merge", "7", "--repo", REPO, "--squash", "--match-head-commit", HEAD]
        with self.assertRaises(RuntimeError):
            runner.check_argv(squash)


if __name__ == "__main__":
    unittest.main()
