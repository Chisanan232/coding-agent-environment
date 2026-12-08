#!/usr/bin/env python3
"""SPE-213 slice 5: gate behaviour for squash repositories. Default repos must see no change and no extra gh call."""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("omg_gate5", ROOT / "scripts/owner-merge-gate.py")
omg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(omg)

REPO, HEAD = "o/r", "a" * 40
GOOD = {"repo": REPO, "pr": 7, "head": HEAD, "base": "main", "default_branch": "main",
        "head_ref": "phase1/SPE-213/feat/x", "title": "[SPE-213] ✨ (merge): do it"}


def home_with(**cfg):
    d = tempfile.TemporaryDirectory()
    p = pathlib.Path(d.name) / ".claude"
    p.mkdir()
    (p / "owner-merge-runner-allowlist.json").write_text(json.dumps({"repos": {REPO: {"required_checks": ["ci"], "reviewers": ["r"], **cfg}}}))
    return d


class NoGh:
    def __call__(self, *a):
        raise AssertionError(f"unexpected gh call {a}")


class ConfigRead(unittest.TestCase):
    def test_default_missing_or_broken_allowlists_mean_merge(self):
        with tempfile.TemporaryDirectory() as empty:
            self.assertEqual(omg.repo_merge_config(empty, REPO), ("merge", []))
        with home_with() as h:
            self.assertEqual(omg.repo_merge_config(h, REPO), ("merge", []))
            self.assertEqual(omg.repo_merge_config(h, "other/repo"), ("merge", []))
        with home_with(merge_method="rebase") as h:
            self.assertEqual(omg.repo_merge_config(h, REPO), ("merge", []))

    def test_squash_is_read_with_its_projects_case_insensitively(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            self.assertEqual(omg.repo_merge_config(h, "O/R"), ("squash", ["SPE"]))


class SquashGate(unittest.TestCase):
    def test_a_default_repo_gets_no_reasons_and_no_gh_call(self):
        with home_with() as h:
            self.assertEqual(omg.squash_gate(NoGh(), h, REPO, GOOD, "direct-gh"), ([], []))

    def test_an_ordinary_pr_must_go_through_the_runner(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            run = lambda *a: "[]"  # noqa: E731
            self.assertEqual(omg.squash_gate(run, h, REPO, GOOD, "owner-merge-runner"), ([], []))
            refuse, wait = omg.squash_gate(run, h, REPO, GOOD, "direct-gh")
            self.assertTrue(refuse[0].startswith("SQUASH_REQUIRES_RUNNER"), refuse)

    def test_history_heads_may_still_use_the_direct_merge_commit_command(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            for head in ("fwdport/SPE-1/feat/x", "lineint/a", "promote/v2", "dependabot/pip/x", "main"):
                self.assertEqual(omg.squash_gate(lambda *a: "[]", h, REPO, {**GOOD, "head_ref": head}, "direct-gh"), ([], []), head)

    def test_a_ticketless_or_mismatched_pr_is_refused_early_with_the_plan_reason(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            for facts, code in (({**GOOD, "title": "[no-ticket] ✨ (merge): x"}, "SQUASH_KEY_MISSING"),
                                ({**GOOD, "title": "[SPE-9] ✨ (merge): x"}, "SQUASH_KEY_MISMATCH"),
                                ({**GOOD, "title": "[SPE-213] ✨ (merge): a`b"}, "SQUASH_TITLE_UNSAFE")):
                refuse, _ = omg.squash_gate(lambda *a: "[]", h, REPO, facts, "owner-merge-runner")
                self.assertTrue(refuse[0].startswith(code), (code, refuse))

    def test_a_child_whose_parent_was_squash_merged_waits_for_a_retarget(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            calls = []

            def run(*a):
                calls.append(a)
                return json.dumps([{"number": 5, "mergeCommit": {"oid": "b" * 40}}])
            _, wait = omg.squash_gate(run, h, REPO, {**GOOD, "base": "phase1/SPE-212/feat/parent"}, "owner-merge-runner")
            self.assertTrue(wait[0].startswith("STACK_PARENT_SQUASHED: parent PR #5"), wait)
            self.assertIn("phase1/SPE-212/feat/parent", calls[0])
            self.assertEqual(omg.squash_gate(lambda *a: "[]", h, REPO, {**GOOD, "base": "phase1/SPE-212/feat/parent"}, "owner-merge-runner"), ([], []))

    def test_the_default_branch_target_never_looks_for_a_parent(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            self.assertEqual(omg.squash_gate(NoGh(), h, REPO, GOOD, "owner-merge-runner"), ([], []))

    def test_every_new_reason_code_is_in_the_decision_table(self):
        for code in ("SQUASH_KEY_MISSING", "SQUASH_KEY_MISMATCH", "SQUASH_TITLE_UNSAFE", "SQUASH_REQUIRES_RUNNER", "STACK_PARENT_SQUASHED"):
            self.assertIn(code, omg.REASON_TABLE)
            self.assertEqual(omg.REASON_TABLE[code][0], omg.ASK, code)


class CheckOutput(unittest.TestCase):
    """main(['check']) end to end with evaluate and the executor stubbed, so only the squash wiring is under test."""

    def run_check(self, home, executor="owner-merge-runner", facts=None, verdict="PASS"):
        facts = dict(GOOD if facts is None else facts)
        old_home, old_eval, old_sel = os.environ.get("HOME"), omg.evaluate, omg.select_executor
        os.environ["HOME"] = home
        omg.evaluate = lambda *a, **k: (verdict, [], dict(facts))
        omg.select_executor = lambda *a, **k: {"executor": executor, "command": "RUNNER-OR-GH", "host": "allow",
                                                **({"evidence_path": "/e.json"} if executor == "owner-merge-runner" else {})}
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                code = omg.main(["check", "--repo", REPO, "--pr", "7", "--owners", "o"], run=lambda *a: "[]")
        finally:
            omg.evaluate, omg.select_executor = old_eval, old_sel
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
        return code, json.loads(buf.getvalue())

    def test_a_squash_repo_prints_the_squash_verify_command_and_keeps_the_runner_command(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            code, out = self.run_check(h)
            self.assertEqual((code, out["verdict"], out["merge_method"]), (0, "PASS", "squash"))
            self.assertIn("--method squash", out["verify_command"])
            self.assertEqual(out["merge_command"], "RUNNER-OR-GH")

    def test_a_squash_repo_without_the_runner_prints_no_merge_command(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            code, out = self.run_check(h, executor="direct-gh")
            self.assertEqual((code, out["verdict"]), (1, "REFUSE"))
            self.assertNotIn("merge_command", out)
            self.assertTrue(out["reasons"][0].startswith("SQUASH_REQUIRES_RUNNER"))

    def test_a_default_repo_output_is_unchanged(self):
        with home_with() as h:
            code, out = self.run_check(h, executor="direct-gh")
            self.assertEqual((code, out["verdict"], out["merge_command"]), (0, "PASS", "RUNNER-OR-GH"))
            self.assertNotIn("merge_method", out)
            self.assertNotIn("verify_command", out)


if __name__ == "__main__":
    unittest.main()
