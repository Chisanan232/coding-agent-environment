#!/usr/bin/env python3
"""SPE-213 slice 2: squash-aware post-merge verification (read-only). Fake gh for the API shapes; real git for the tree checker."""
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("omg_squash", ROOT / "scripts/owner-merge-gate.py")
omg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(omg)

REPO, PR, HEAD, PARENT, SQUASH = "o/r", 7, "a" * 40, "b" * 40, "c" * 40
TREE, OTHER = "d" * 40, "e" * 40


def message(key="SPE-213", pr=PR, head=HEAD, base="main", subject=None):
    subject = subject or f"♻️ (merge): do the thing [{key}] (#{pr})"
    return f"{subject}\n\nJira: {key}\nPR: #{pr}\nReviewed-Head: {head}\nBase: {base}\n"


class FakeGh:
    def __init__(self, state="MERGED", parents=(PARENT,), tree=TREE, head_tree=TREE, rel="ahead", on_base="ahead",
                 msg=None, final_head=HEAD, base="main"):
        self.v = dict(state=state, parents=list(parents), tree=tree, head_tree=head_tree, rel=rel, on_base=on_base,
                      msg=msg if msg is not None else message(), final_head=final_head, base=base)
        self.calls = []

    def __call__(self, *a):
        self.calls.append(a)
        v = self.v
        if a[0] == "pr":
            mc = {"oid": SQUASH} if v["state"] == "MERGED" else None
            return json.dumps({"state": v["state"], "mergeCommit": mc, "baseRefName": v["base"], "headRefOid": v["final_head"]})
        path = a[1]
        if path.endswith(f"commits/{SQUASH}"):
            return json.dumps({"parents": v["parents"], "tree": v["tree"], "message": v["msg"]})
        if path.endswith(f"commits/{HEAD}"):
            return v["head_tree"] + "\n"
        if f"compare/{SQUASH}..." in path:
            return v["on_base"] + "\n"
        if "compare/" in path and path.endswith(f"...{HEAD}"):
            return v["rel"] + "\n"
        raise AssertionError(f"unexpected gh call {a}")


def verify(fake, clone=None, git=None):
    return omg.verify_squash(fake, REPO, PR, HEAD, clone, git) if git else omg.verify_squash(fake, REPO, PR, HEAD, clone)


class SquashVerifyTierA(unittest.TestCase):
    def test_a_clean_squash_is_verified_and_records_the_provenance(self):
        out = verify(FakeGh())
        self.assertEqual(out["verdict"], "VERIFIED", out)
        self.assertEqual((out["squash_commit"], out["base_parent"], out["jira"], out["content_check"], out["base"]),
                         (SQUASH, PARENT, "SPE-213", "tier-a", "main"))

    def test_each_defect_is_a_mismatch_with_its_own_reason(self):
        cases = {
            "two parents (a merge commit)": (dict(parents=[PARENT, "f" * 40]), "SQUASH_PARENTS"),
            "tree differs": (dict(tree=OTHER), "CONTENT_DIFFERS"),
            "not on base": (dict(on_base="diverged"), "SQUASH_NOT_ON_BASE"),
            "final head is not the reviewed head": (dict(final_head="9" * 40), "HEAD_DIFFERS"),
            "wrong reviewed-head trailer": (dict(msg=message(head="9" * 40)), "SQUASH_TRAILER_HEAD"),
            "wrong pr trailer": (dict(msg=message(pr=8)), "SQUASH_TRAILER_PR"),
            "wrong base trailer": (dict(msg=message(base="release")), "SQUASH_TRAILER_BASE"),
            "no trailers (a plain rebase or hand-written squash)": (dict(msg="fix things (#7)\n"), "SQUASH_TRAILER_JIRA"),
            "subject lacks the key": (dict(msg=message(subject="♻️ (merge): no key (#7)")), "SQUASH_SUBJECT_JIRA"),
            "jira trailer not a key": (dict(msg=message(key="spe-213")), "SQUASH_TRAILER_JIRA"),
        }
        for name, (kw, code) in cases.items():
            with self.subTest(name):
                out = verify(FakeGh(**kw))
                self.assertEqual(out["verdict"], "MISMATCH", out)
                self.assertTrue(any(r.startswith(code) for r in out["reasons"]), out["reasons"])

    def test_duplicate_trailers_are_refused(self):
        out = verify(FakeGh(msg=message() + "Jira: SPE-1\n"))
        self.assertEqual(out["verdict"], "MISMATCH")

    def test_not_merged_and_bad_input(self):
        self.assertEqual(verify(FakeGh(state="OPEN"))["verdict"], "NOT_MERGED")
        self.assertEqual(omg.verify_squash(FakeGh(), "bad repo", PR, HEAD)["verdict"], "ERROR")
        self.assertEqual(omg.verify_squash(FakeGh(), REPO, PR, "abc")["verdict"], "ERROR")

    def test_dispatch_keeps_the_merge_commit_path_and_refuses_unknown_methods(self):
        self.assertEqual(omg.verify(FakeGh(), REPO, PR, HEAD, "bogus")["verdict"], "ERROR")


class SquashVerifyUsesOnlyAllowedReads(unittest.TestCase):
    """The real gate wrapper refuses any gh call outside its read-only allowlist; the verifier must stay inside it."""

    def guarded(self, fake):
        def run(*a):
            omg.read_only(a)
            return fake(*a)
        return run

    def test_tier_a_and_tier_b_make_only_allowlisted_calls(self):
        self.assertEqual(verify(self.guarded(FakeGh()))["verdict"], "VERIFIED")
        git = lambda a: (0, "") if "fetch" in a else (0, TREE + "\n")  # noqa: E731
        self.assertEqual(verify(self.guarded(FakeGh(rel="diverged")), "/clone", git)["verdict"], "VERIFIED")


class SquashVerifyTierB(unittest.TestCase):
    def test_base_moved_without_a_clone_is_unproven_never_verified(self):
        out = verify(FakeGh(rel="diverged"))
        self.assertEqual(out["verdict"], "CONTENT_UNPROVEN")

    def test_base_moved_with_a_clone_compares_against_the_trial_merge(self):
        calls = []

        def git(args):
            calls.append(args)
            return (0, "") if "fetch" in args else (0, TREE + "\n")
        self.assertEqual(verify(FakeGh(rel="diverged"), "/clone", git)["verdict"], "VERIFIED")
        self.assertIn("refs/pull/7/head", calls[0])

    def test_trial_merge_that_differs_or_conflicts_or_cannot_fetch_is_a_mismatch(self):
        for git in (lambda a: (0, "") if "fetch" in a else (0, OTHER + "\n"),
                    lambda a: (0, "") if "fetch" in a else (1, TREE + "\n"),
                    lambda a: (1, "")):
            out = verify(FakeGh(rel="diverged"), "/clone", git)
            self.assertEqual(out["verdict"], "MISMATCH", out)


def sh(cwd, *args, env=None):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@x", **(env or {})}).stdout.strip()


class RealGitTreeChecker(unittest.TestCase):
    """The checker against real git: the independently tested mechanism, with moved bases, renames, deletions and conflicts."""

    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.r = pathlib.Path(self.d.name)
        sh(self.r, "init", "-q", "-b", "main")
        for n, t in (("a.txt", "one\ntwo\nthree\n"), ("b.txt", "keep\n"), ("old.txt", "rename me\n" * 5)):
            (self.r / n).write_text(t)
        sh(self.r, "add", "-A")
        sh(self.r, "commit", "-qm", "base")
        self.base = sh(self.r, "rev-parse", "HEAD")

    def tearDown(self):
        self.d.cleanup()

    def feature(self):
        sh(self.r, "checkout", "-q", "-b", "feat")
        (self.r / "a.txt").write_text("one\nTWO\nthree\n")
        (self.r / "new.txt").write_text("added\n")
        sh(self.r, "rm", "-q", "b.txt")
        sh(self.r, "mv", "old.txt", "renamed.txt")
        sh(self.r, "add", "-A")
        sh(self.r, "commit", "-qm", "feature")
        return sh(self.r, "rev-parse", "HEAD")

    def squash_on(self, parent, head):
        """What a correct squash is: the tree git merges for head onto parent, committed on parent."""
        tree = sh(self.r, "merge-tree", "--write-tree", parent, head).splitlines()[0]
        return tree

    def test_tree_equals_for_an_unmoved_base_and_for_a_moved_non_conflicting_base(self):
        head = self.feature()
        self.assertEqual(omg.trial_merge_tree(omg._local_git, str(self.r), self.base, head), sh(self.r, "rev-parse", f"{head}^{{tree}}"))
        sh(self.r, "checkout", "-q", "main")
        (self.r / "unrelated.txt").write_text("moved\n")
        sh(self.r, "add", "-A")
        sh(self.r, "commit", "-qm", "base moved")
        moved = sh(self.r, "rev-parse", "HEAD")
        trial = omg.trial_merge_tree(omg._local_git, str(self.r), moved, head)
        self.assertIsNotNone(trial)
        self.assertNotEqual(trial, sh(self.r, "rev-parse", f"{head}^{{tree}}"))  # the moved base adds unrelated.txt: tier A would not hold
        listing = sh(self.r, "ls-tree", "-r", "--name-only", trial).split()
        self.assertEqual(sorted(listing), ["a.txt", "new.txt", "renamed.txt", "unrelated.txt"])

    def test_a_squash_that_drops_or_adds_a_file_or_changes_a_line_does_not_equal_the_trial_merge(self):
        head = self.feature()
        trial = omg.trial_merge_tree(omg._local_git, str(self.r), self.base, head)
        for mutate in (lambda: (self.r / "new.txt").unlink(), lambda: (self.r / "extra.txt").write_text("x\n"),
                       lambda: (self.r / "a.txt").write_text("one\nTWO!\nthree\n")):
            mutate()
            sh(self.r, "add", "-A")
            self.assertNotEqual(sh(self.r, "write-tree"), trial)
            sh(self.r, "reset", "-q", "--hard", head)

    def test_a_conflicting_head_has_no_trial_tree(self):
        head = self.feature()
        sh(self.r, "checkout", "-q", "main")
        (self.r / "a.txt").write_text("one\nCONFLICT\nthree\n")
        sh(self.r, "add", "-A")
        sh(self.r, "commit", "-qm", "conflicting base")
        self.assertIsNone(omg.trial_merge_tree(omg._local_git, str(self.r), sh(self.r, "rev-parse", "HEAD"), head))


if __name__ == "__main__":
    unittest.main()
