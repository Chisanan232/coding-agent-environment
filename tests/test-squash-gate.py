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
SQ = {"head_ref": "phase1/SPE-213/feat/x", "title": "[SPE-213] ✨ (merge): do it", "default_branch": "main"}
GOOD = {"repo": REPO, "pr": 7, "head": HEAD, "base": "main", "_squash": SQ}


def with_sq(**over):
    return {**GOOD, "_squash": {**SQ, **over}}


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

    def test_a_listed_repo_with_malformed_squash_keys_is_invalid_not_silently_merge(self):
        for cfg in (dict(merge_method="Squash"), dict(merge_method="squash"), dict(merge_method="squash", jira_projects="SPE"),
                    dict(merge_method="merge", jira_projects=["SPE"]), dict(merge_method=True)):
            with self.subTest(cfg), home_with(**cfg) as h:
                self.assertEqual(omg.repo_merge_config(h, REPO)[0], "invalid")
                refuse, _ = omg.squash_gate(NoGh(), h, REPO, GOOD, "direct-gh")
                self.assertTrue(refuse[0].startswith("SQUASH_CONFIG_INVALID"))

    def test_squash_is_read_with_its_projects_case_insensitively(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            self.assertEqual(omg.repo_merge_config(h, "O/R"), ("squash", ["SPE"]))


class SquashGateTests(unittest.TestCase):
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
                self.assertEqual(omg.squash_gate(lambda *a: "[]", h, REPO, with_sq(head_ref=head), "direct-gh"), ([], []), head)

    def test_a_ticketless_or_mismatched_pr_is_refused_early_with_the_plan_reason(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            for facts, code in ((with_sq(title="[no-ticket] ✨ (merge): x"), "SQUASH_KEY_MISSING"),
                                (with_sq(title="[SPE-9] ✨ (merge): x"), "SQUASH_KEY_MISMATCH"),
                                (with_sq(title="[SPE-213] ✨ (merge): a`b"), "SQUASH_TITLE_UNSAFE")):
                refuse, _ = omg.squash_gate(lambda *a: "[]", h, REPO, facts, "owner-merge-runner")
                self.assertTrue(refuse[0].startswith(code), (code, refuse))

    def stack_run(self, parent=None, parents_of_merge=1, tip=None, branch_gone=False, branch_error=False, calls=None):
        parent = parent if parent is not None else {"number": 5, "mergeCommit": {"oid": "b" * 40}, "baseRefName": "main", "headRefOid": "d" * 40}

        def run(*a):
            omg.read_only(a)  # the real gate wrapper's allowlist must accept every call this code makes
            if calls is not None:
                calls.append(a)
            if a[0] == "pr":
                return json.dumps([parent] if parent else [])
            if a[1].endswith(f"commits/{'b' * 40}"):
                return json.dumps(parents_of_merge)
            if "/branches/" in a[1]:
                if branch_gone:
                    raise RuntimeError("gh api branches failed: gh: Not Found (HTTP 404)")
                if branch_error:
                    raise RuntimeError("gh api branches failed: HTTP 502 Bad Gateway")
                return (tip or "d" * 40) + "\n"
            raise AssertionError(a)
        return run

    def test_a_child_still_sitting_on_a_squash_merged_parent_waits_for_a_retarget(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            calls = []
            _, wait = omg.squash_gate(self.stack_run(calls=calls), h, REPO, {**GOOD, "base": "phase1/SPE-212/feat/parent"}, "owner-merge-runner")
            self.assertTrue(wait[0].startswith("STACK_PARENT_SQUASHED: parent PR #5"), wait)
            self.assertIn("phase1/SPE-212/feat/parent", calls[0])

    def test_the_hold_is_bounded_so_a_reused_or_long_lived_branch_name_never_holds_forever(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            facts = {**GOOD, "base": "release/v1"}
            cases = {
                "no merged parent": self.stack_run(parent=False),
                "parent was merged with a merge commit (two parents)": self.stack_run(parents_of_merge=2),
                "branch has moved on since the parent merged": self.stack_run(tip="e" * 40),
                "branch is gone (GitHub retargets the child)": self.stack_run(branch_gone=True),
                "parent merged somewhere other than the default branch": self.stack_run(
                    parent={"number": 5, "mergeCommit": {"oid": "b" * 40}, "baseRefName": "release/v0", "headRefOid": "d" * 40}),
            }
            for name, run in cases.items():
                with self.subTest(name):
                    self.assertEqual(omg.squash_gate(run, h, REPO, facts, "owner-merge-runner"), ([], []))

    def test_a_transient_api_failure_is_an_error_not_a_silent_no_hold(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            with self.assertRaises(RuntimeError):
                omg.squash_gate(self.stack_run(branch_error=True), h, REPO, {**GOOD, "base": "phase1/SPE-212/feat/parent"}, "owner-merge-runner")

    def test_the_real_wrapper_allowlist_accepts_exactly_the_calls_the_squash_code_makes_and_nothing_wider(self):
        ok = [("pr", "list", "--repo", REPO, "--state", "merged", "--head", "phase1/SPE-212/feat/p", "--json", "number,mergeCommit,baseRefName,headRefOid"),
              ("api", f"repos/{REPO}/branches/phase1/SPE-212/feat/p", "--jq", ".commit.sha"),
              ("api", f"repos/{REPO}/commits/{'b' * 40}", "--jq", "[.parents[].sha]|length"),
              ("pr", "view", "7", "--repo", REPO, "--json", "state,mergeCommit,baseRefName,headRefOid"),
              ("api", f"repos/{REPO}/compare/{'b' * 40}...{'a' * 40}", "--jq", ".status")]
        for argv in ok:
            omg.read_only(argv)
        bad = [("pr", "list", "--repo", REPO, "--state", "open", "--head", "x", "--json", "number,mergeCommit,baseRefName,headRefOid"),
               ("pr", "list", "--repo", REPO, "--state", "merged", "--head", "../x", "--json", "number,mergeCommit,baseRefName,headRefOid"),
               ("pr", "list", "--repo", REPO, "--state", "merged", "--head", "x", "--json", "number,mergeCommit,baseRefName,headRefOid", "--limit", "5"),
               ("pr", "list", "--repo", REPO, "--state", "merged", "--head", "x", "--json", "body"),
               ("pr", "list", "--repo", REPO, "--state", "merged", "--head", "x", "--json", "number,mergeCommit,baseRefName,headRefOid", "--web"),
               ("api", f"repos/{REPO}/branches/../x", "--jq", ".name"),
               ("api", f"repos/{REPO}/branches/x", "--method", "DELETE")]
        for argv in bad:
            with self.subTest(argv=argv), self.assertRaises(RuntimeError):
                omg.read_only(argv)

    def test_a_history_preserving_head_never_looks_for_a_parent(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            self.assertEqual(omg.squash_gate(NoGh(), h, REPO, {**with_sq(head_ref="promote/v2"), "base": "release/v1"}, "direct-gh"), ([], []))

    def test_an_unsafe_base_name_holds_instead_of_reaching_an_api_path(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            _, wait = omg.squash_gate(NoGh(), h, REPO, {**GOOD, "base": "a b"}, "owner-merge-runner")
            self.assertTrue(wait[0].startswith("STACK_PARENT_SQUASHED"))

    def test_the_default_branch_target_never_looks_for_a_parent(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            self.assertEqual(omg.squash_gate(NoGh(), h, REPO, GOOD, "owner-merge-runner"), ([], []))

    def test_every_new_reason_code_is_in_the_decision_table(self):
        for code in ("SQUASH_KEY_MISSING", "SQUASH_KEY_MISMATCH", "SQUASH_TITLE_UNSAFE", "SQUASH_REQUIRES_RUNNER", "SQUASH_CONFIG_INVALID", "STACK_PARENT_SQUASHED"):
            self.assertIn(code, omg.REASON_TABLE)
            self.assertEqual(omg.REASON_TABLE[code][0], omg.ASK, code)


class CheckOutput(unittest.TestCase):
    """main(['check']) end to end with evaluate and the executor stubbed, so only the squash wiring is under test."""

    def run_check(self, home, executor="owner-merge-runner", facts=None, verdict="PASS", run=None):
        facts = dict(GOOD if facts is None else facts)
        old_home, old_eval, old_sel = os.environ.get("HOME"), omg.evaluate, omg.select_executor
        os.environ["HOME"] = home
        omg.evaluate = lambda *a, **k: (verdict, [], dict(facts))
        omg.select_executor = lambda *a, **k: {"executor": executor, "command": "RUNNER-OR-GH", "host": "allow",
                                                **({"evidence_path": "/e.json"} if executor == "owner-merge-runner" else {})}
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                code = omg.main(["check", "--repo", REPO, "--pr", "7", "--owners", "o"], run=run or (lambda *a: "[]"))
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

    def test_a_default_repo_output_is_unchanged_and_never_echoes_squash_planning_facts(self):
        with home_with() as h:
            code, out = self.run_check(h, executor="direct-gh")
            self.assertEqual((code, out["verdict"], out["merge_command"]), (0, "PASS", "RUNNER-OR-GH"))
            for key in ("merge_method", "verify_command", "_squash", "title", "head_ref", "default_branch"):
                self.assertNotIn(key, out)
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            self.assertNotIn("_squash", self.run_check(h)[1])

    def test_a_stacked_child_exits_wait_without_a_merge_command(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            code, out = self.run_check(h, facts={**GOOD, "base": "phase1/SPE-212/feat/parent"}, run=SquashGateTests.stack_run(SquashGateTests, None))
            self.assertEqual((code, out["verdict"]), (2, "WAIT"))
            self.assertNotIn("merge_command", out)

    def test_a_malformed_squash_config_refuses_instead_of_printing_a_direct_merge(self):
        with home_with(merge_method="Squash") as h:
            code, out = self.run_check(h, executor="direct-gh")
            self.assertEqual((code, out["verdict"]), (1, "REFUSE"))
            self.assertNotIn("merge_command", out)


class QueueAndHostDenied(unittest.TestCase):
    """The two other commands that print a merge command must follow the same squash rules as check."""

    def queue(self, home, executor, facts=None, run=None):
        facts = dict(GOOD if facts is None else facts, **{"class": "A"})
        old = (omg.evaluate, omg.select_executor, os.environ.get("HOME"))
        os.environ["HOME"] = home
        omg.evaluate = lambda *a, **k: ("PASS", [], dict(facts))
        omg.select_executor = lambda *a, **k: {"executor": executor, "command": "THE-COMMAND", "host": "allow"}
        try:
            return omg.queue_report(run or (lambda *a: "[]"), REPO, [7], ["o"], False, None)
        finally:
            omg.evaluate, omg.select_executor = old[0], old[1]
            os.environ["HOME"] = old[2] if old[2] is not None else ""

    def test_queue_in_a_squash_repo_does_not_offer_a_direct_command_for_an_ordinary_pr(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            text = self.queue(h, "direct-gh")
            self.assertIn("REFUSE", text)
            self.assertIn("SQUASH_REQUIRES_RUNNER", text)
            self.assertNotIn("THE-COMMAND", text)
            self.assertIn("THE-COMMAND", self.queue(h, "owner-merge-runner"))

    def test_queue_for_a_default_repo_is_unchanged(self):
        with home_with() as h:
            text = self.queue(h, "direct-gh")
            self.assertIn("#7 PASS", text)
            self.assertIn("THE-COMMAND", text)

    def test_host_denied_names_the_runner_in_a_squash_repo_and_the_direct_merge_otherwise(self):
        with home_with(merge_method="squash", jira_projects=["SPE"]) as h:
            out = omg.host_denied(REPO, 7, HEAD, "denied", home=h)
            self.assertIn("owner-merge-runner", out["blocked_operation"])
            self.assertNotIn("--merge", out["blocked_operation"])
        with home_with() as h:
            out = omg.host_denied(REPO, 7, HEAD, "denied", home=h)
            self.assertEqual(out["blocked_operation"], f"gh pr merge 7 --repo {REPO} --merge --match-head-commit {HEAD}")
        with home_with(merge_method="Squash") as h:
            self.assertIn("owner-merge-runner", omg.host_denied(REPO, 7, HEAD, "denied", home=h)["blocked_operation"])


if __name__ == "__main__":
    unittest.main()
