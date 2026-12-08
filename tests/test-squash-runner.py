#!/usr/bin/env python3
"""SPE-213 slice 4: the runner's squash path (opt-in per repo), its fixed argv, its preflights and its audit record."""
import importlib.util
import json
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


base = load("omr_suite", "tests/test-owner-merge-runner.py")
omr, omg = base.omr, load("omg_sq", "scripts/owner-merge-gate.py")
HEAD, REPO = base.HEAD, base.REPO
BRANCH, TITLE = "phase1/SPE-213/feat/squash_runner", "[SPE-213] ✨ (merge): run a squash"
SUBJECT = "✨ (merge): run a squash [SPE-213] (#7)"
BODY = f"Jira: SPE-213\nPR: #7\nReviewed-Head: {HEAD}\nBase: main\n"
SQUASH_ARGV = ["pr", "merge", "7", "--repo", REPO, "--squash", "--subject", SUBJECT, "--body", BODY, "--match-head-commit", HEAD]


class SquashGh(base.FakeGh):
    def __init__(self, *a, default="main", allow_squash=True, meta_rc=0, **k):
        pr = k.pop("pr", None) or base.base_pr(headRefName=BRANCH, title=TITLE)
        super().__init__(pr, *a, **k)
        self.default, self.allow_squash, self.meta_rc = default, allow_squash, meta_rc
        self.meta_reads = 0

    def __call__(self, argv):
        if argv[:1] == ["api"] and len(argv) == 4 and argv[2] == "--jq":
            self.calls.append(list(argv))
            self.meta_reads += 1
            if self.meta_rc:
                return 1, "", "HTTP 500"
            return 0, json.dumps({"default_branch": self.default, "allow_squash_merge": self.allow_squash}), ""
        return super().__call__(argv)


class SquashBase(base.Base):
    def setUp(self):
        super().setUp()
        self.allow.write_text(json.dumps(base.allow_doc(merge_method="squash", jira_projects=["SPE"])))


class SquashHappyPath(SquashBase):
    def test_an_opted_in_repo_squashes_with_exactly_the_built_argv_and_audits_it(self):
        gh = SquashGh()
        code, rec = self.go(gh)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertEqual(gh.merges(), [SQUASH_ARGV])
        self.assertEqual((rec["outcome"], rec["merge_method"], rec["jira"]), ("MERGED", "squash", "SPE-213"))
        self.assertEqual(self.records()[-1]["merge_method"], "squash")
        self.assertEqual(omg.check_squash_message(SUBJECT + "\n\n" + BODY, 7, HEAD, "main"), ([], "SPE-213"))

    def test_dry_run_decides_but_never_merges(self):
        gh = SquashGh()
        code, rec = self.go(gh, dry=True)
        self.assertEqual((code, rec["outcome"], rec["merge_method"]), (omr.EXIT_OK, "DRY_RUN", "squash"))
        self.assertEqual(gh.merges(), [])

    def test_history_preserving_heads_keep_the_merge_commit_even_in_a_squash_repo(self):
        for head in ("fwdport/SPE-213/feat/x", "lineint/a", "promote/v2", "main"):
            with self.subTest(head=head):
                gh = SquashGh(pr=base.base_pr(headRefName=head, title="whatever"))
                code, rec = self.go(gh)
                self.assertEqual(code, omr.EXIT_OK, rec)
                self.assertEqual(gh.merges(), [["pr", "merge", "7", "--repo", REPO, "--merge", "--match-head-commit", HEAD]])
                self.assertEqual(rec["merge_method"], "merge")

    def test_the_default_repo_never_reads_repo_metadata(self):
        self.allow.write_text(json.dumps(base.allow_doc()))
        gh = SquashGh()
        self.assertEqual(self.go(gh)[0], omr.EXIT_OK)
        self.assertEqual(gh.meta_reads, 0)
        self.assertEqual(gh.merges()[0][5], "--merge")


class SquashRefusals(SquashBase):
    def test_squash_not_enabled_on_the_repository_refuses_before_any_merge_call(self):
        self.assertRefused(SquashGh(allow_squash=False), "SQUASH_NOT_ENABLED")

    def test_a_failed_repo_metadata_read_is_an_error_and_never_reaches_a_merge(self):
        gh = SquashGh(meta_rc=1)
        code, rec = self.go(gh)
        self.assertEqual((code, rec["outcome"]), (omr.EXIT_ERROR, "ERROR"), rec)
        self.assertEqual(gh.merges(), [])

    def test_metadata_without_a_default_branch_refuses(self):
        gh = SquashGh(default="")
        self.assertRefused(gh, "SQUASH_REPO_UNREADABLE")

    def test_ordinary_prs_without_a_consistent_verified_key_are_refused_not_merged(self):
        cases = {
            "SQUASH_KEY_MISSING": base.base_pr(headRefName="phase1/no-ticket/feat/x", title="[no-ticket] ✨ (merge): x"),
            "SQUASH_KEY_MISMATCH": base.base_pr(headRefName=BRANCH, title="[SPE-999] ✨ (merge): x"),
            "SQUASH_TITLE_UNSAFE": base.base_pr(headRefName=BRANCH, title="[SPE-213] ✨ (merge): a`b"),
        }
        for code, pr in cases.items():
            with self.subTest(code):
                self.assertRefused(SquashGh(pr=pr), code)

    def test_a_title_edited_between_the_two_passes_refuses(self):
        later = base.base_pr(headRefName=BRANCH, title="[SPE-213] ✨ (merge): a different title")
        self.assertRefused(SquashGh(later=later), "changed before execution")

    def test_a_branch_change_that_flips_the_method_between_passes_refuses(self):
        later = base.base_pr(headRefName="fwdport/SPE-213/feat/x", title=TITLE)
        self.assertRefused(SquashGh(later=later), "changed before execution")


class SquashArgvIsFixed(unittest.TestCase):
    def test_check_argv_accepts_exactly_the_built_shape(self):
        self.assertEqual(omr.check_argv(SQUASH_ARGV), "merge")
        self.assertEqual(omr.check_argv(omr.repo_meta_argv(REPO)), "repo-meta")

    def test_every_deviation_is_refused(self):
        def swap(i, v):
            a = list(SQUASH_ARGV)
            a[i] = v
            return a
        bad = {
            "extra --admin": SQUASH_ARGV + ["--admin"],
            "rebase": swap(5, "--rebase"),
            "merge flag with a subject": swap(5, "--merge"),
            "subject without the key": swap(7, "✨ (merge): run a squash (#7)"),
            "subject key not matching body": swap(7, "✨ (merge): run a squash [SPE-1] (#7)"),
            "subject pr differs": swap(7, "✨ (merge): run a squash [SPE-213] (#8)"),
            "ascii gitmoji": swap(7, "x (merge): run a squash [SPE-213] (#7)"),
            "body pr differs": swap(9, BODY.replace("PR: #7", "PR: #8")),
            "body head differs": swap(9, BODY.replace(HEAD, "b" * 40)),
            "body extra trailer": swap(9, BODY + "Co-Authored-By: x\n"),
            "body missing newline": swap(9, BODY.rstrip("\n")),
            "body base is an option": swap(9, BODY.replace("Base: main", "Base: --upload-pack=x")),
            "match head differs from body": swap(11, "b" * 40),
            "subject has newline": swap(7, SUBJECT.replace(" run", "\nrun")),
            "repo meta with other jq": ["api", f"repos/{REPO}", "--jq", ".token"],
        }
        for name, argv in bad.items():
            with self.subTest(name), self.assertRaises(RuntimeError):
                omr.check_argv(argv)

    def test_merge_argv_still_refuses_squash_so_the_two_shapes_cannot_blur(self):
        with self.assertRaises(KeyError):
            omr.merge_argv(REPO, "7", HEAD, "squash")


class AllowlistKeys(unittest.TestCase):
    def cfg(self, **over):
        c = {"required_checks": ["ci"], "reviewers": ["r"]}
        c.update(over)
        return omr.repo_config({"repos": {REPO.lower(): c}, "evidence_key_file": None}, REPO)

    def test_defaults_keep_the_merge_commit_and_no_projects(self):
        c = self.cfg()
        self.assertEqual((c["merge_method"], c["jira_projects"]), ("merge", []))

    def test_squash_needs_projects_and_only_squash_may_have_them(self):
        self.assertEqual(self.cfg(merge_method="squash", jira_projects=["SPE", "HORO"])["jira_projects"], ["SPE", "HORO"])
        for bad in (dict(merge_method="squash"), dict(merge_method="squash", jira_projects=[]), dict(merge_method="rebase"),
                    dict(merge_method="merge", jira_projects=["SPE"]), dict(merge_method="squash", jira_projects=["spe"]),
                    dict(merge_method="squash", jira_projects=["SPE", "SPE"]), dict(merge_method="squash", jira_projects="SPE"),
                    dict(merge_method="squash", jira_projects=["SPE-1"]), dict(merge_method=True)):
            with self.subTest(bad), self.assertRaises(omr.Refused):
                self.cfg(**bad)


if __name__ == "__main__":
    unittest.main()
