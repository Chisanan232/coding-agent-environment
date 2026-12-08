#!/usr/bin/env python3
"""SPE-213 slice 6: a squash-merged PR is a plain single-parent commit to release-line.py. Forward-port accounts for it, keeps its
provenance, stays idempotent, and never re-ports the port. Reuses the SPE-183 forward-port harness (real git, fake gh, no network)."""
import importlib.util
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location("rl_fp_tests_sq", ROOT / "tests/test-release-line-forward-port.py")
fp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fp)
REPO = fp.REPO


class SquashSource(fp.FP):
    def squash_fix(self, fname, text="fixed\n", onto="integration/v0.x", jira="SPE-213", pr=99):
        """What an opted-in repo's squash merge leaves on the line: one commit, one parent, the four trailers, no merge commit."""
        self.w("fetch", "-q", "--tags", "origin")
        self.w("checkout", "-q", "-B", onto, "origin/" + onto)
        (self.work / fname).write_text(text)
        self.w("add", ".")
        reviewed = "a" * 40
        self.w("commit", "-q", "-m", f"🐛 (fix): repair {fname} [{jira}] (#{pr})\n\nJira: {jira}\nPR: #{pr}\nReviewed-Head: {reviewed}\nBase: {onto}")
        self.w("push", "-q", "origin", onto)
        return self.w("rev-parse", "HEAD")

    def test_a_squash_commit_is_one_parent_and_is_planned_like_a_plain_source(self):
        s = self.squash_fix("fix.txt")
        self.assertEqual(len(self.w("rev-list", "--parents", "-n", "1", s).split()), 2)
        rc, out, _ = self.fp("plan", "--merge", s)
        self.assertEqual((rc, out["status"]), (0, "NOT_RUN"), out)
        src = next(x for x in out["steps"] if x["step"] == f"source:{s[:12]}")["evidence"]
        self.assertEqual((src["merge"], src["line"], src["range"]), (False, "v0", None))
        self.assertEqual({k: v["state"] for k, v in self.targets(out).items()}, {"v0.4.0": "pending", "v0.5.0": "pending"})
        self.clean_clone()

    def test_the_port_keeps_the_source_squash_provenance_and_the_jira_trailers(self):
        s = self.squash_fix("fix.txt")
        rc, out, _ = self.fp("run", "--merge", s, execute=True)
        self.assertEqual((rc, out["status"]), (0, "DEFERRED"), out)
        head = self.remote(f"refs/heads/fwdport/v0.4.0/{s[:12]}")
        msg = self.w("log", "-1", "--format=%B", head)
        self.assertIn("(cherry picked from commit " + s + ")", msg)
        self.assertIn("Jira: SPE-213", msg)
        self.assertEqual(self.trailers_of(head)["Source"], s)
        self.assertEqual(self.trailers_of(head)["Kind"], "forward-port")
        self.assertEqual(self.w("rev-parse", f"{head}^"), self.remote("refs/heads/integration/v0.4.0"))
        self.assertIn("fix.txt", self.w("show", "--name-only", "--format=", head))
        self.assert_no_force_push()

    def test_rerun_is_idempotent_and_the_merged_ports_complete_the_accounting_without_reporting_the_port_again(self):
        s = self.squash_fix("fix.txt")
        self.fp("run", "--merge", s, execute=True)
        pushes, prs = len(self.pushes()), len(self.prs())
        rc, out, _ = self.fp("run", "--merge", s, execute=True)
        self.assertEqual({k: v["evidence"]["code"] for k, v in self.targets(out).items()}, {"v0.4.0": "PR_OPEN", "v0.5.0": "PR_OPEN"})
        self.assertEqual((len(self.pushes()), len(self.prs())), (pushes, prs))
        self.gate_merge(1)
        mc = self.remote("refs/heads/integration/v0.4.0")
        self.gate_merge(2)
        rc, out, _ = self.fp("run", "--merge", s, execute=True)
        self.assertEqual((rc, out["status"]), (0, "PASS"), out)
        self.assertEqual({v["evidence"]["code"] for v in self.targets(out).values()}, {"PORTED"})
        acc = next(x for x in out["steps"] if x["step"].startswith("accounting:"))
        self.assertEqual((acc["state"], acc["evidence"]["complete"]), ("COMPLETE", True))
        rc, out, _ = self.fp("plan", "--merge", mc)
        self.assertIn("LOOP_PREVENTED", self.codes(out))
        self.assertEqual(self.targets(out), {})

    def test_a_second_squash_of_a_different_change_is_a_separate_source(self):
        a, b = self.squash_fix("a.txt", pr=90), self.squash_fix("b.txt", pr=91, jira="SPE-214")
        self.assertNotEqual(a, b)
        for s in (a, b):
            rc, out, _ = self.fp("run", "--merge", s, execute=True)
            self.assertEqual((rc, out["status"]), (0, "DEFERRED"), out)
        self.assertEqual(len(self.heads("fwdport/")), 4)

    def test_pr_mode_accounts_a_squash_pr_through_its_merge_commit_field(self):
        s = self.squash_fix("fix.txt")
        self.set_gh(prs=[{"number": 7, "state": "MERGED", "headRefName": "phase1/SPE-213/fix/x", "baseRefName": "integration/v0.x",
                          "mergeOid": s, "url": "u"}])
        rc, out, _ = self.cli("forward-port", "plan", "--clone", str(self.work), "--pr", "7")
        self.assertEqual((rc, out["status"]), (0, "NOT_RUN"), out)
        src = next(x for x in out["steps"] if x["step"] == f"source:{s[:12]}")["evidence"]
        self.assertEqual((src["sha"], src["pr"], src["merge"]), (s, 7, False))
        self.assertEqual({k: v["state"] for k, v in self.targets(out).items()}, {"v0.4.0": "pending", "v0.5.0": "pending"})


if __name__ == "__main__":
    unittest.main()
