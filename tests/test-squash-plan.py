#!/usr/bin/env python3
"""SPE-213 slice 3: pure squash method selection and message builder, and their agreement with the squash verifier."""
import importlib.util
import pathlib
import sys
import inspect
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


omr = load("omr_plan", "scripts/owner-merge-runner.py")
omg = load("omg_plan", "scripts/owner-merge-gate.py")
SQ = {"merge_method": "squash", "jira_projects": ["SPE"]}
HEAD_REF, TITLE = "phase1/SPE-213/feat/squash_plan", "[SPE-213] ✨ (merge): choose the merge method"
HEAD, BASE = "a" * 40, "main"


def inspect_params(fn):
    return list(inspect.signature(fn).parameters)


def plan(cfg=SQ, head=HEAD_REF, title=TITLE, default="main", versions=(), prefixes=omr.HISTORY_HEAD_PREFIXES):
    return omr.merge_plan(cfg, head, title, default, versions, prefixes)


class MergePlan(unittest.TestCase):
    def test_the_target_branch_does_not_change_the_plan_only_the_kind_of_head_does(self):
        self.assertEqual(inspect_params(omr.merge_plan), ["cfg", "head_ref", "title", "default_branch", "version_branches", "history_prefixes"])
        self.assertEqual(plan(default="main", versions=("release/v1",)), ("squash", "SPE-213", []))

    def test_configured_history_prefixes_are_honoured_and_case_matters(self):
        self.assertEqual(plan(head="sync/SPE-213/feat/x", prefixes=("sync/",))[0], "merge")
        self.assertEqual(plan(head="Fwdport/SPE-213/feat/x")[0], "squash")  # refs are case-sensitive; release-line emits lowercase

    def test_gitmoji_must_be_non_ascii_and_free_of_format_controls(self):
        for bad in ("#", "-", ":", "@", "<", "|", ";", "%", "&", "\u202e", "\u200b", "\ufeff", "\u2066", "\u061c",
                    "é", "\u0301", "\ue000", "\u00a0", "\u3000", "\u3164", "\U000e0041", "\u200d", "✨\u200d", "\u200d✨",
                    "✨\u200d\u200d🐛", "\u2728" * 13):
            title = f"[SPE-213] {bad} (merge): x"
            self.assertEqual(plan(title=title)[0], "refuse", repr(bad))
        for good in ("✨", "🐛", "♻️", "🔒", "📝", "🔧", "✅", "🚨", "⬆️", "🗑️", "👨\u200d💻", "👨\u200d👩\u200d👧", "🇹🇼", "👍🏽"):
            self.assertEqual(plan(title=f"[SPE-213] {good} (merge): x")[0], "squash", good)
        self.assertEqual(plan(title="[SPE-213] ✨ (merge): a\u202eb")[0], "refuse")
        self.assertEqual(plan(title="[SPE-213] ✨ (merge): a\u2066b")[0], "refuse")
        self.assertEqual(plan(title="[SPE-213] ✨ (merge): a\u200db")[0], "refuse")  # a joiner is only legitimate inside the gitmoji
        self.assertEqual(plan(title="[SPE-213] ✨ (merge): a\u2028b")[0], "refuse")

    def test_a_trailing_newline_or_altered_gitmoji_is_refused(self):
        self.assertEqual(plan(title=TITLE + "\n")[0], "refuse")
        with self.assertRaises(ValueError):
            omr.squash_message("SPE-213", "[SPE-213] # (merge): x", 1, HEAD, BASE)

    def test_a_repo_that_has_not_opted_in_always_merges(self):
        for cfg in ({}, {"merge_method": "merge"}):
            self.assertEqual(plan(cfg), ("merge", None, []))
            self.assertEqual(plan(cfg, head="no/key/here", title="whatever")[0], "merge")

    def test_an_ordinary_ticketed_pr_in_a_squash_repo_is_squashed_with_its_key(self):
        self.assertEqual(plan(), ("squash", "SPE-213", []))

    def test_history_preserving_prs_keep_merge_commits(self):
        for head in ("fwdport/v1/SPE-1/x", "lineint/a", "promote/v2", "dependabot/pip/x", "renovate/y", "main", "release/v1"):
            self.assertEqual(plan(head=head, versions=("release/v1",))[0], "merge", head)

    def test_an_ordinary_pr_without_a_consistent_verified_key_is_refused_not_merged_another_way(self):
        cases = {
            "branch has no key": (dict(head="phase1/no-ticket/feat/x"), "SQUASH_KEY_MISSING"),
            "title has no key": (dict(title="✨ (merge): no key"), "SQUASH_KEY_MISSING"),
            "title is [no-ticket]": (dict(title="[no-ticket] ✨ (merge): x"), "SQUASH_KEY_MISSING"),
            "keys differ": (dict(title="[SPE-999] ✨ (merge): x"), "SQUASH_KEY_MISMATCH"),
            "project not allowed": (dict(head="phase1/HORO-1/feat/x", title="[HORO-1] ✨ (merge): x"), "SQUASH_KEY_MISMATCH"),
            "lowercase key": (dict(head="phase1/spe-213/feat/x", title="[spe-213] ✨ (merge): x"), "SQUASH_KEY_MISSING"),
        }
        for name, (kw, code) in cases.items():
            with self.subTest(name):
                method, key, reasons = plan(**kw)
                self.assertEqual((method, key), ("refuse", None))
                self.assertTrue(reasons[0].startswith(code), reasons)

    def test_unsafe_titles_are_refused(self):
        for bad in ("[SPE-213] ✨ (merge): a`b", "[SPE-213] ✨ (merge): $(x)", '[SPE-213] ✨ (merge): "q"', "[SPE-213] ✨ (merge): a\nb",
                    "[SPE-213] ✨ (merge): " + "x" * 200, "[SPE-213] ✨ (merge): it's"):
            with self.subTest(bad=bad):
                self.assertEqual(plan(title=bad)[0], "refuse")
                self.assertTrue(plan(title=bad)[2][0].startswith("SQUASH_TITLE_UNSAFE"))

    def test_jira_projects_missing_in_a_squash_repo_allows_nothing(self):
        self.assertEqual(plan({"merge_method": "squash"})[0], "refuse")


class SquashMessage(unittest.TestCase):
    def test_subject_and_trailers_are_exactly_what_verify_checks(self):
        subject, body = omr.squash_message("SPE-213", TITLE, 369, HEAD, BASE)
        self.assertEqual(subject, "✨ (merge): choose the merge method [SPE-213] (#369)")
        reasons, key = omg.check_squash_message(subject + "\n\n" + body, 369, HEAD, BASE)
        self.assertEqual((reasons, key), ([], "SPE-213"))

    def test_the_owners_skills_emoji_with_a_joiner_round_trips_through_the_verifier(self):
        title = "[SPE-213] 👨\u200d💻 (skills): tighten a skill"
        self.assertEqual(plan(title=title), ("squash", "SPE-213", []))
        subject, body = omr.squash_message("SPE-213", title, 5, HEAD, BASE)
        self.assertEqual(omg.check_squash_message(subject + "\n\n" + body, 5, HEAD, BASE), ([], "SPE-213"))

    def test_message_refuses_a_key_or_title_it_cannot_vouch_for(self):
        with self.assertRaises(ValueError):
            omr.squash_message("SPE-999", TITLE, 1, HEAD, BASE)
        with self.assertRaises(ValueError):
            omr.squash_message("SPE-213", "[SPE-213] ✨ (merge): a`b", 1, HEAD, BASE)

    def test_a_pr_body_cannot_inject_trailers_because_only_validated_parts_are_used(self):
        subject, body = omr.squash_message("SPE-213", TITLE, 1, HEAD, BASE)
        self.assertEqual(body.count("\n"), 4)
        self.assertEqual(sorted(l.split(":")[0] for l in body.strip().split("\n")), ["Base", "Jira", "PR", "Reviewed-Head"])


class VerifyBaseRefHardening(unittest.TestCase):
    def test_a_base_ref_that_could_be_an_option_or_path_trick_is_an_error_before_any_git_call(self):
        import json
        for base in ("-x", "--upload-pack=evil", "a/../b", "a b", "a#b", ""):
            def gh(*a, _b=base):
                if a[0] == "pr":
                    return json.dumps({"state": "MERGED", "mergeCommit": {"oid": "c" * 40}, "baseRefName": _b, "headRefOid": HEAD})
                raise AssertionError(f"no further call expected, got {a}")
            out = omg.verify_squash(gh, "o/r", 7, HEAD)
            self.assertEqual((out["verdict"], out["reasons"]), ("ERROR", ["BAD_BASE_REF"]), base)


if __name__ == "__main__":
    unittest.main()
