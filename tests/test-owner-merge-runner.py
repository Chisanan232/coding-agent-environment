#!/usr/bin/env python3
"""Unit tests for scripts/owner-merge-runner.py (SPE-118 Option A) with an injected fake gh.

No real gh, no real PR, no network. The fake is passed through the module API; the CLI has no
way to select an alternate gh executable.
"""
import contextlib
import inspect
import re
import signal
from unittest import mock
import importlib.util
import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("omr", ROOT / "scripts/owner-merge-runner.py")
omr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(omr)

HEAD = "a" * 40
OTHER = "b" * 40
MERGE_SHA = "c" * 40
REPO = "Chisanan232/demo-repo"
ME = "chisanan232"


REQUIRED = ["ci", "SonarCloud Code Analysis"]


def green():
    return [{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"__typename": "StatusContext", "context": "SonarCloud Code Analysis", "state": "SUCCESS"}]


def server_rules(names=REQUIRED, rid=11):
    return [{"type": "required_status_checks", "ruleset_id": rid,
             "parameters": {"required_status_checks": [{"context": n} for n in names]}}]


NOW = 1792497600  # 2026-10-20T12:00:00Z; every test run uses this clock


def allow_doc(**cfg):
    c = {"required_checks": REQUIRED, "reviewers": ["independent-1"]}
    c.update(cfg)
    return {"repos": {REPO: c}}


def base_pr(**over):
    pr = {"state": "OPEN", "isDraft": False, "author": {"login": ME}, "baseRefName": "main",
          "headRefName": "feature/x", "headRefOid": HEAD, "isCrossRepository": False,
          "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "",
          "reviews": [], "statusCheckRollup": green(), "files": [{"path": "a.txt"}]}
    pr.update(over)
    return pr


APPROVED_BY_ME = [{"author": {"login": ME}, "state": "APPROVED", "authorAssociation": "MEMBER", "commit": {"oid": HEAD}}]


COLLABORATOR_APPROVAL = [{"author": {"login": "rev"}, "state": "APPROVED", "authorAssociation": "MEMBER", "commit": {"oid": HEAD}}]


def bot_pr(**over):
    """A genuine dependency-bot PR: bot flag, bot login and branch, same-repo head, bot-only commits, manifest-only files."""
    pr = base_pr(author={"login": "app/dependabot", "is_bot": True}, headRefName="dependabot/npm/x",
                 commits=[{"authors": [{"login": "dependabot[bot]"}]}],
                 files=[{"path": "package-lock.json"}, {"path": "web/package.json"}])
    pr.update(over)
    return pr


class FakeGh:
    def __init__(self, pr=None, merge_rc=0, merge_err="", merged=True, later=None, user=ME,
                 rules=None, protection=(1, "HTTP 404: Not Found"), ruleset=None, jobs=None, plan_limited=False):
        self.pr = pr if pr is not None else base_pr()
        self.merge_rc, self.merge_err, self.merged = merge_rc, merge_err, merged
        self.later = later  # PR facts returned from the second full fetch (the pre-exec re-check) on
        self.user = user
        self.rules = server_rules() if rules is None else rules
        self.ruleset = (0, json.dumps({"id": 11, "bypass_actors": []})) if ruleset is None else ruleset
        self.protection = protection  # (rc, stdout-or-stderr) for the branch-protection read
        self.plan_limited = plan_limited
        self.runs = None  # optional callable(name) -> check-runs body
        self.annotations = {}  # job id -> annotation messages; the default is GitHub's billing text (SPE-259)
        self.actions = {}  # "<run id>" or "<run id>/jobs?per_page=100" -> (rc, body); SPE-159 path-filter proof
        self.jobs = jobs if jobs is not None else {}  # job id -> (rc, job dict); a callable is invoked per read
        self.fetches = 0
        self.readback_base = None
        self.overrides = {}  # fetch number -> PR facts for that single PR-facts read
        self.on_fetch = None  # called with the fetch number before each PR-facts read
        self.on_ruleset = None
        self.on_merge = None
        self.calls = []
        self.views = 0

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv == ["api", "user"]:
            return 0, json.dumps({"login": self.user}), ""
        if argv[:2] == ["pr", "view"]:
            fields = argv[6]
            if fields == omr.PR_FIELDS:
                self.fetches += 1
                if self.on_fetch:
                    self.on_fetch(self.fetches)
                pr = self.later if (self.later is not None and self.fetches >= 3) else self.pr
                pr = self.overrides.get(self.fetches, pr)
                return 0, json.dumps(pr), ""
            if fields == omr.READBACK_FIELDS:
                if self.merged:
                    return 0, json.dumps({"state": "MERGED", "mergeCommit": {"oid": MERGE_SHA},
                                          "baseRefName": self.readback_base or self.pr["baseRefName"]}), ""
                return 0, json.dumps({"state": "OPEN", "mergeCommit": None, "baseRefName": self.pr["baseRefName"]}), ""
        if argv[0] == "api" and "/check-runs?check_name=" in argv[1]:
            name = urllib.parse.unquote(argv[1].split("check_name=")[1].split("&")[0])
            body = self.runs(name) if self.runs else {"total_count": 1, "check_runs": [
                {"name": name, "head_sha": HEAD, "app": {"slug": "github-actions"}}]}
            return 0, json.dumps(body), ""
        if argv[0] == "api" and "/annotations?" in argv[1]:
            msgs = self.annotations.get(argv[1].split("/check-runs/")[1].split("/")[0], [omr.BILLING_TEXT.capitalize()])
            return 0, json.dumps([{"message": m} for m in msgs]), ""
        if argv[0] == "api" and "/actions/runs/" in argv[1]:
            rc, body = self.actions.get(argv[1].split("/actions/runs/")[1], (1, None))
            return (0, json.dumps(body), "") if rc == 0 else (1, "", "HTTP 500")
        if argv[0] == "api" and "/actions/jobs/" in argv[1]:
            job = self.jobs[argv[1].rsplit("/", 1)[1]]
            rc, body = job() if callable(job) else job
            return (0, json.dumps(body), "") if rc == 0 else (1, "", "HTTP 500")
        if argv[0] == "api" and "/rulesets/" in argv[1]:
            if self.on_ruleset:
                self.on_ruleset()
            rc, text = self.ruleset
            return (0, text, "") if rc == 0 else (1, "", text)
        if self.plan_limited and argv[0] == "api" and ("/rules/branches/" in argv[1] or argv[1].endswith("/protection")):
            return 1, "", "gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)"
        if argv[0] == "api" and "/rules/branches/" in argv[1]:
            return 0, json.dumps(self.rules), ""
        if argv[0] == "api" and argv[1].endswith("/protection"):
            rc, text = self.protection
            return (0, text, "") if rc == 0 else (1, "", text)
        if argv[:2] == ["pr", "merge"]:
            if self.on_merge:
                self.on_merge()
            return self.merge_rc, "", self.merge_err
        raise AssertionError(f"unexpected argv {argv}")

    def merges(self):
        return [c for c in self.calls if c[:2] == ["pr", "merge"]]


DROP = object()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = pathlib.Path(os.path.realpath(self.tmp.name))
        self.tmp_real = d
        self.allow = d / "allow.json"
        self.allow.write_text(json.dumps(allow_doc()))
        self.evidence = d / "evidence.json"
        self.write_evidence()
        self.audit = d / "audit" / "log.jsonl"

    def write_evidence(self, **over):
        ev = {"repo": REPO, "pr": 7, "base": "main", "head": HEAD, "verdict": "PASS", "reviewer": "independent-1",
              "reviewer_kind": "independent-agent", "reviewed_at": "2026-10-20T10:00:00Z"}
        ev.update(over)
        for k in [k for k, v in ev.items() if v is DROP]:
            del ev[k]
        self.evidence.write_text(json.dumps(ev))

    def go(self, gh, repo=REPO, pr="7", head=HEAD, dry=False, allow=None, evidence=None, clock=lambda: NOW):
        return omr.run(repo, pr, head, str(evidence or self.evidence), str(allow or self.allow),
                       str(self.audit), dry, gh, clock=clock)

    def records(self):
        return [json.loads(x) for x in self.audit.read_text().splitlines()]

    def assertRefused(self, gh, needle, **kw):
        code, rec = self.go(gh, **kw)
        self.assertEqual(code, omr.EXIT_REFUSED, rec)
        self.assertEqual(gh.merges(), [], "a refusal must never reach gh pr merge")
        self.assertIn(needle, " | ".join(rec["reasons"]))
        return rec


    def assertBlocked(self, gh, needle, **kw):
        """Like assertRefused, but also accepts the audit-failed code when the audit shares the tampered tree."""
        code, rec = self.go(gh, **kw)
        self.assertIn(code, (omr.EXIT_REFUSED, omr.EXIT_AUDIT), rec)
        self.assertEqual(gh.merges(), [])
        self.assertIn(needle, " | ".join(rec["reasons"]))


class HappyPath(Base):
    def test_merge_uses_exactly_one_fixed_argv_and_reads_back(self):
        gh = FakeGh()
        code, rec = self.go(gh)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertEqual(gh.merges(), [["pr", "merge", "7", "--repo", REPO, "--merge", "--match-head-commit", HEAD]])
        self.assertEqual((rec["outcome"], rec["class"]), ("MERGED", "A"))
        flat = [t for c in gh.calls for t in c]
        for forbidden in ("--admin", "--squash", "--rebase", "--auto", "--delete-branch", "-d"):
            self.assertNotIn(forbidden, flat)

    def test_dry_run_validates_but_never_merges(self):
        gh = FakeGh()
        code, rec = self.go(gh, dry=True)
        self.assertEqual((code, rec["outcome"]), (omr.EXIT_OK, "DRY_RUN"))
        self.assertEqual(gh.merges(), [])

    def test_class_b_bot_needs_owner_approval_at_head(self):
        pr = bot_pr()
        self.assertRefused(FakeGh(pr), "class B needs")
        pr["reviews"] = APPROVED_BY_ME
        code, rec = self.go(FakeGh(pr))
        self.assertEqual((code, rec["class"]), (omr.EXIT_OK, "B"))

    def test_class_b_requires_bot_branch(self):
        pr = bot_pr(headRefName="feature/x", reviews=APPROVED_BY_ME)
        self.assertRefused(FakeGh(pr), "provenance")

    def test_bad_provenance_bot_pr_is_class_c_and_needs_my_approval(self):
        human = lambda login: {"login": login, "is_bot": False}
        cases = {
            "human named renovate": dict(author=human("renovate"), headRefName="renovate/x"),
            "human named dependabot": dict(author=human("dependabot")),
            "bot flag on a non-allowlisted login": dict(author={"login": "app/other-helper", "is_bot": True}),
            "bot login without the bot flag": dict(author={"login": "app/dependabot"}),
            "human commit on the bot branch": dict(commits=[{"authors": [{"login": "dependabot[bot]"}]},
                                                            {"authors": [{"login": "mallory"}]}]),
            "workflow file": dict(files=[{"path": "package-lock.json"}, {"path": ".github/workflows/ci.yml"}]),
            "non-manifest path": dict(files=[{"path": "src/app.py"}]),
            "commits field missing": dict(commits=DROP),
            "commits empty": dict(commits=[]),
            "commits truncated": dict(commits=[{"authors": [{"login": "dependabot[bot]"}]}] * 100),
            "commit without authors list": dict(commits=[{}]),
            "non-dict commit entry": dict(commits=["x"]),
            "None author login": dict(commits=[{"authors": [{"login": None}]}]),
            "non-str author login": dict(commits=[{"authors": [{"login": 7}]}]),
            "non-dict author entry": dict(commits=[{"authors": ["dependabot"]}]),
            "non-dict file entry": dict(files=["package-lock.json"]),
            "file entry without path": dict(files=[{}]),
            "non-str file path": dict(files=[{"path": 3}]),
            "commits not a list": dict(commits="x"),
            "files empty": dict(files=[]),
            "files truncated": dict(files=[{"path": "package-lock.json"}] * 100),
        }
        for name, over in cases.items():
            def make(reviews):
                pr = bot_pr(reviews=reviews)
                for k, v in over.items():
                    if v is DROP:
                        pr.pop(k, None)
                    else:
                        pr[k] = v
                return pr
            with self.subTest(name):
                self.setUp()
                code, rec = self.go(FakeGh(make(APPROVED_BY_ME)))  # the authenticated user's approval, as before
                self.assertEqual((code, rec["class"]), (omr.EXIT_OK, "C"), name)
                self.setUp()
                self.assertRefused(FakeGh(make([])), "bot PR failing provenance needs")
                self.setUp()
                self.assertRefused(FakeGh(make(COLLABORATOR_APPROVAL)), "bot PR failing provenance needs")

    def test_bad_branch_or_fork_bot_pr_stays_refused_even_with_my_approval(self):
        for name, over in {"fork head": dict(isCrossRepository=True), "non-bot branch": dict(headRefName="feature/x"),
                           "human named renovate on a plain branch": dict(author={"login": "renovate", "is_bot": False},
                                                                          headRefName="feature/x")}.items():
            for reviews in (APPROVED_BY_ME, COLLABORATOR_APPROVAL):
                with self.subTest((name, len(reviews))):
                    self.setUp()
                    self.assertRefused(FakeGh(bot_pr(reviews=reviews, **over)), "bot PR")

    def test_genuine_bot_pr_is_class_b_with_unchanged_owner_approval_rule(self):
        self.assertRefused(FakeGh(bot_pr()), "class B needs")
        code, rec = self.go(FakeGh(bot_pr(reviews=APPROVED_BY_ME)))
        self.assertEqual((code, rec["class"]), (omr.EXIT_OK, "B"))

    def test_gate_and_runner_pin_the_same_bot_provenance_constants(self):
        spec = importlib.util.spec_from_file_location("omg_pin_bot", ROOT / "scripts/owner-merge-gate.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        self.assertEqual(gate.BOT_LOGINS, omr.BOT_LOGINS)
        self.assertEqual(gate.BOT_BRANCH.pattern, omr.BOT_BRANCH.pattern)
        self.assertEqual(gate.DEP_FILES.pattern, omr.DEP_FILES.pattern)
        self.assertEqual(gate.norm_bot("App/Renovate[bot]"), omr.norm_bot("App/Renovate[bot]"))
        for field in ("commits", "files", "author", "isCrossRepository", "headRefName"):
            self.assertIn(field, omr.PR_FIELDS.split(","))
            self.assertIn(field, gate.PR_FIELDS.split(","))

    def test_runner_and_gate_bot_provenance_agree_on_the_same_fixtures(self):
        spec = importlib.util.spec_from_file_location("omg_diff_bot", ROOT / "scripts/owner-merge-gate.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        bot = {"authors": [{"login": "dependabot[bot]"}]}
        wf = [{"path": ".github/workflows/ci.yml"}]
        fixtures = {
            "genuine": {}, "renovate bot": dict(commits=[{"authors": [{"login": "renovate[bot]"}]}]),
            "empty authors": dict(commits=[{"authors": []}]),
            "non-bot branch": dict(headRefName="feature/x"), "fork": dict(isCrossRepository=True),
            "human commit": dict(commits=[bot, {"authors": [{"login": "mallory"}]}]),
            "no commits": dict(commits=[]), "truncated commits": dict(commits=[bot] * 100),
            "no files": dict(files=[]), "truncated files": dict(files=[{"path": "uv.lock"}] * 100),
            "workflow": dict(files=wf), "non-manifest": dict(files=[{"path": "src/a.py"}]),
        }
        for name, over in fixtures.items():
            pr = bot_pr(**over)
            with self.subTest(name):
                self.assertEqual(bool(omr.bot_provenance(pr, pr["headRefName"], pr["isCrossRepository"])),
                                 bool(gate.bot_provenance(pr, gate.BOT_LOGINS)), name)
        # Malformed entries: the runner must be at least as strict as the gate (the gate may raise, which also fails closed).
        for name, over in {"non-dict commit": dict(commits=["x"]), "None login": dict(commits=[{"authors": [{"login": None}]}]),
                           "non-str login": dict(commits=[{"authors": [{"login": 7}]}]), "non-dict file": dict(files=["uv.lock"]),
                           "commit authors null": dict(commits=[{"authors": None}]), "commits dict": dict(commits={})}.items():
            pr = bot_pr(**over)
            with self.subTest(name):
                self.assertTrue(omr.bot_provenance(pr, pr["headRefName"], pr["isCrossRepository"]), name)

    def test_bot_provenance_never_raises_on_wrongly_typed_fields(self):
        for name, over in {"author not a dict": dict(author="app/dependabot"), "author None": dict(author=None),
                           "commits int": dict(commits=5), "commits dict": dict(commits={"a": 1}),
                           "commits None": dict(commits=None), "files int": dict(files=5), "files None": dict(files=None),
                           "files str": dict(files="uv.lock")}.items():
            pr = bot_pr(**over)
            with self.subTest(name):
                self.assertTrue(omr.bot_provenance(pr, pr["headRefName"], pr["isCrossRepository"]), name)

    def test_class_c_needs_nonauthor_approval_at_head(self):
        pr = base_pr(author={"login": "someone"})
        self.assertRefused(FakeGh(pr), "class C needs")
        pr["reviews"] = [{"author": {"login": "someone"}, "state": "APPROVED", "authorAssociation": "MEMBER", "commit": {"oid": HEAD}}]
        self.assertRefused(FakeGh(pr), "class C needs")  # self-approval does not count
        pr["reviews"] = [{"author": {"login": "rev"}, "state": "APPROVED", "authorAssociation": "MEMBER", "commit": {"oid": OTHER}}]
        self.assertRefused(FakeGh(pr), "class C needs")  # stale approval
        pr["reviews"] = [{"author": {"login": "rev"}, "state": "APPROVED", "authorAssociation": "MEMBER", "commit": {"oid": HEAD}}]
        code, rec = self.go(FakeGh(pr))
        self.assertEqual((code, rec["class"]), (omr.EXIT_OK, "C"))


class Refusals(Base):
    def test_wrong_expected_head(self):
        self.write_evidence(head=OTHER)  # isolate the head pin from the evidence check
        self.assertRefused(FakeGh(), "observed head differs", head=OTHER)

    def test_head_moved_between_check_and_exec(self):
        self.assertRefused(FakeGh(later=base_pr(headRefOid=OTHER)), "changed before execution")

    def test_full_recheck_before_exec_catches_every_stale_fact(self):
        bad_roll = green() + [{"__typename": "CheckRun", "name": "late", "status": "COMPLETED", "conclusion": "FAILURE"}]
        cases = {"changes requested": base_pr(reviews=[{"author": {"login": "rev"}, "state": "CHANGES_REQUESTED",
                                                         "commit": {"oid": HEAD}}]),
                 "check failed": base_pr(statusCheckRollup=bad_roll),
                 "required check vanished": base_pr(statusCheckRollup=green()[:1]),
                 "not clean": base_pr(mergeStateStatus="BLOCKED"),
                 "draft": base_pr(isDraft=True), "closed": base_pr(state="CLOSED"),
                 "class changed": base_pr(author={"login": "stranger"})}
        for name, later in cases.items():
            gh = FakeGh(later=later)
            code, rec = self.go(gh)
            self.assertEqual(code, omr.EXIT_REFUSED, name)
            self.assertEqual(gh.merges(), [], name)
            self.assertIn("changed before execution", " ".join(rec["reasons"]), name)
            self.assertEqual(gh.fetches, 3, name)

    def test_server_side_protection_required_by_default(self):
        self.assertRefused(FakeGh(rules=[{"type": "pull_request"}]), "no server-side required status checks")
        self.assertRefused(FakeGh(rules=[], protection=(0, json.dumps({"enforce_admins": {"enabled": True}, "required_status_checks": None}))),
                           "no server-side required status checks")

    def test_server_side_set_must_cover_every_allowlisted_required_check(self):
        self.assertRefused(FakeGh(rules=server_rules(["ci"])), "SonarCloud Code Analysis is not required server-side")
        self.assertRefused(FakeGh(rules=server_rules(["other"])), "is not required server-side")
        gh = FakeGh(rules=server_rules(REQUIRED + ["extra-job"]))  # a superset is fine
        self.assertEqual(self.go(gh)[0], omr.EXIT_OK)

    def test_empty_or_malformed_server_side_definitions_refuse(self):
        bad_rules = [server_rules([]), [{"type": "required_status_checks", "ruleset_id": 11}],
                     [{"type": "required_status_checks", "ruleset_id": 11, "parameters": {"required_status_checks": "ci"}}],
                     [{"type": "required_status_checks", "ruleset_id": 11,
                       "parameters": {"required_status_checks": [{"integration_id": 1}]}}],
                     [{"type": "required_status_checks", "ruleset_id": 11,
                       "parameters": {"required_status_checks": [{"context": ""}]}}],
                     [{"type": "required_status_checks", "ruleset_id": "11",
                       "parameters": {"required_status_checks": [{"context": "ci"}]}}],
                     [{"type": "required_status_checks", "ruleset_id": True,
                       "parameters": {"required_status_checks": [{"context": "ci"}]}}], ["x"]]
        for rules in bad_rules:
            self.assertRefused(FakeGh(rules=rules), "malformed" if rules == ["x"] else "empty or malformed")
        for prot in ({"required_status_checks": {"contexts": [], "checks": []}}, {"required_status_checks": {}},
                     {"required_status_checks": "ci"}, {"required_status_checks": {"contexts": "ci"}},
                     {"required_status_checks": {"contexts": [1]}}, {"required_status_checks": {"checks": [{"app_id": 1}]}},
                     [1]):
            self.assertRefused(FakeGh(rules=[], protection=(0, json.dumps(prot))), "")

    def test_branch_protection_contexts_and_checks_are_parsed_and_unioned_with_rulesets(self):
        prot = {"enforce_admins": {"enabled": True}, "required_status_checks": {"contexts": ["ci"], "checks": [{"context": "SonarCloud Code Analysis", "app_id": 1}]}}
        code, rec = self.go(FakeGh(rules=[], protection=(0, json.dumps(prot))))
        self.assertEqual(code, omr.EXIT_OK)
        self.assertEqual(rec["server_side"]["contexts"], sorted(REQUIRED))
        mixed = FakeGh(rules=server_rules(["ci"]), protection=(0, json.dumps(
            {"enforce_admins": {"enabled": True}, "required_status_checks": {"contexts": ["SonarCloud Code Analysis"]}})))
        self.assertEqual(self.go(mixed)[0], omr.EXIT_OK)

    def test_server_side_read_error_fails_closed(self):
        gh = FakeGh(rules=[], protection=(1, "HTTP 403: Resource not accessible"))
        code, _ = self.go(gh)
        self.assertEqual((code, gh.merges()), (omr.EXIT_ERROR, []))

    def test_unreadable_protection_refuses_by_default_and_is_waived_only_by_accept(self):
        gh = FakeGh(protection=(1, "HTTP 403: Resource not accessible"))
        self.assertRefused(gh, "enforce_admins is unverified")
        self.allow.write_text(json.dumps(allow_doc(accept_bypass_actors=True)))
        code, rec = self.go(FakeGh(protection=(1, "HTTP 403: Resource not accessible")))
        self.assertEqual((code, rec["server_side"]["protection"]), (omr.EXIT_OK, "unreadable"))

    def test_every_bypass_actor_type_refuses_unless_accepted(self):
        for typ in ("User", "Team", "OrganizationAdmin", "RepositoryRole", "EnterpriseOwner", "EnterpriseRole",
                    "DeployKey", "Integration", "SomethingNew", None):
            actor = {"actor_type": typ, "actor_id": 1}
            gh = FakeGh(ruleset=(0, json.dumps({"id": 11, "bypass_actors": [actor]})))
            self.assertRefused(gh, "allows bypass")
        self.allow.write_text(json.dumps(allow_doc(accept_bypass_actors=True)))
        gh = FakeGh(ruleset=(0, json.dumps({"id": 11, "bypass_actors": [{"actor_type": "User", "actor_id": 5}]})))
        code, rec = self.go(gh)
        self.assertEqual((code, rec["server_side"]["bypass"]), (omr.EXIT_OK, "accepted"))

    def test_empty_bypass_list_is_the_only_none(self):
        code, rec = self.go(FakeGh())
        self.assertEqual((code, rec["server_side"]["bypass"], rec["server_side"]["waivers"]), (omr.EXIT_OK, "none", []))
        self.assertEqual(rec["server_side"]["enforce_admins"], "n/a")

    def test_accepting_with_nothing_to_waive_records_none(self):
        self.allow.write_text(json.dumps(allow_doc(accept_bypass_actors=True)))
        code, rec = self.go(FakeGh())
        self.assertEqual((rec["server_side"]["bypass"], rec["server_side"]["waivers"]), ("none", []))

    def test_exercised_waivers_are_recorded_truthfully_never_none(self):
        self.allow.write_text(json.dumps(allow_doc(accept_bypass_actors=True)))
        ok_prot = {"enforce_admins": {"enabled": True}}
        cases = {
            "protection unreadable": (FakeGh(protection=(1, "HTTP 403: nope")), "protection-waiver-accepted",
                                      "unverified-accepted", ["protection_unreadable"]),
            "enforce_admins false": (FakeGh(protection=(0, json.dumps({"enforce_admins": {"enabled": False}}))),
                                     "protection-waiver-accepted", "false-accepted", ["enforce_admins_false"]),
            "ruleset detail unreadable": (FakeGh(ruleset=(1, "HTTP 403")), "unreadable-accepted", "n/a",
                                          ["bypass_unreadable"]),
            "ruleset bypass_actors malformed": (FakeGh(ruleset=(0, json.dumps({"bypass_actors": "x"}))),
                                                "unreadable-accepted", "n/a", ["bypass_unreadable"]),
            "bypass actors present": (FakeGh(ruleset=(0, json.dumps({"bypass_actors": [
                {"actor_type": "User", "actor_id": 1}, {"actor_type": "Team", "actor_id": 2}]}))), "accepted", "n/a",
                ["bypass_actors_present:Team,User"]),
            "two rulesets with bypass actors": (FakeGh(rules=server_rules(REQUIRED, 11) + server_rules(["ci"], 12),
                                              ruleset=(0, json.dumps({"bypass_actors": [{"actor_type": "User"}]}))),
                                       "accepted", "n/a", ["bypass_actors_present:User"]),
        }
        for name, (gh, bypass, admins, waivers) in cases.items():
            code, rec = self.go(gh)
            ss = rec["server_side"]
            self.assertEqual(code, omr.EXIT_OK, name)
            self.assertNotEqual(ss["bypass"], "none", name)
            self.assertEqual((ss["bypass"], ss["enforce_admins"], ss["waivers"]), (bypass, admins, waivers), name)
            self.assertEqual(self.records()[-1]["server_side"]["waivers"], waivers, name)

    def test_enforce_admins_must_be_true_on_classic_protection(self):
        prot = lambda ea: (0, json.dumps({"enforce_admins": ea, "required_status_checks": {"contexts": REQUIRED}}))
        for ea in ({"enabled": False}, {}, None, "true", {"enabled": "true"}):
            self.assertRefused(FakeGh(rules=[], protection=prot(ea)), "enforce_admins")
        self.assertEqual(self.go(FakeGh(rules=[], protection=prot({"enabled": True})))[0], omr.EXIT_OK)
        self.allow.write_text(json.dumps(allow_doc(accept_bypass_actors=True)))
        code, rec = self.go(FakeGh(rules=[], protection=prot({"enabled": False})))
        self.assertEqual((code, rec["server_side"]["enforce_admins"], rec["server_side"]["bypass"]),
                         (omr.EXIT_OK, "false-accepted", "protection-waiver-accepted"))
        self.assertEqual(rec["server_side"]["waivers"], ["enforce_admins_false"])

    def test_enforce_admins_checked_even_when_rulesets_also_cover(self):
        prot = (0, json.dumps({"enforce_admins": {"enabled": False}}))
        self.assertRefused(FakeGh(protection=prot), "enforce_admins")

    def test_unreadable_or_malformed_bypass_metadata_refuses_by_default(self):
        for ruleset in ((1, "HTTP 403"), (0, json.dumps({"id": 11})), (0, json.dumps({"bypass_actors": "x"})),
                        (0, json.dumps({"bypass_actors": ["x"]})), (0, json.dumps([])), (0, "null")):
            self.assertRefused(FakeGh(ruleset=ruleset), "unreadable or malformed")

    def test_accept_bypass_actors_waives_unreadable_bypass_metadata(self):
        self.allow.write_text(json.dumps(allow_doc(accept_bypass_actors=True)))
        for ruleset in ((1, "HTTP 403"), (0, json.dumps({"id": 11}))):
            code, rec = self.go(FakeGh(ruleset=ruleset))
            self.assertEqual((code, rec["server_side"]["bypass"]), (omr.EXIT_OK, "unreadable-accepted"), ruleset)

    def test_server_side_protection_explicit_waiver(self):
        self.allow.write_text(json.dumps(allow_doc(require_server_side_protection=False)))
        code, rec = self.go(FakeGh(rules=[]))
        self.assertEqual((code, rec["server_side"]), (omr.EXIT_OK, {"waived": True}))
        self.allow.write_text(json.dumps(allow_doc(require_server_side_protection="false")))
        self.assertRefused(FakeGh(rules=[]), "invalid")

    def test_missing_checks(self):
        self.assertRefused(FakeGh(base_pr(statusCheckRollup=[])), "required check ci is missing")

    def test_each_required_check_must_be_present(self):
        self.assertRefused(FakeGh(base_pr(statusCheckRollup=green()[:1])), "required check SonarCloud")
        self.assertRefused(FakeGh(base_pr(statusCheckRollup=green()[1:])), "required check ci is missing")
        # only an unrelated green check: no required name present
        other = [{"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        self.assertRefused(FakeGh(base_pr(statusCheckRollup=other)), "required check")

    def test_extra_unnamed_failing_check_refuses(self):
        roll = green() + [{"__typename": "CheckRun", "name": "extra", "status": "COMPLETED", "conclusion": "FAILURE"}]
        self.assertRefused(FakeGh(base_pr(statusCheckRollup=roll)), "check extra is FAILURE")
        roll = green() + [{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}]
        self.assertRefused(FakeGh(base_pr(statusCheckRollup=roll)), "check ci is FAILURE")  # duplicate name

    def test_malformed_rollup_entries_refuse(self):
        for bad in ({}, {"name": "x"}, {"name": "x", "status": "COMPLETED"}, {"status": "COMPLETED", "conclusion": "SUCCESS"},
                    {"name": "", "status": "COMPLETED", "conclusion": "SUCCESS"},
                    {"__typename": "StatusContext", "state": "SUCCESS"}, {"__typename": "StatusContext", "context": "x"},
                    {"__typename": "CheckRun", "name": "x", "status": 5}, "string", None):
            self.assertRefused(FakeGh(base_pr(statusCheckRollup=green() + [bad])), "malformed check entry")

    def test_allowlist_repo_config_must_name_required_checks_and_reviewers(self):
        for cfg in ({"required_checks": [], "reviewers": ["a"]}, {"reviewers": ["a"]}, {"required_checks": ["ci"]},
                    {"required_checks": ["ci"], "reviewers": []}, {"required_checks": [""], "reviewers": ["a"]},
                    {"required_checks": "ci", "reviewers": ["a"]}, {"required_checks": ["ci"], "reviewers": ["a"], "x": 1}, []):
            self.allow.write_text(json.dumps({"repos": {REPO: cfg}}))
            self.assertRefused(FakeGh(), "invalid")

    def test_unresolved_changes_requested(self):
        rv = [{"author": {"login": "rev"}, "state": "CHANGES_REQUESTED", "commit": {"oid": HEAD}}]
        self.assertRefused(FakeGh(base_pr(reviews=rv)), "CHANGES_REQUESTED")
        self.assertRefused(FakeGh(base_pr(reviewDecision="CHANGES_REQUESTED")), "CHANGES_REQUESTED")

    def test_changes_requested_superseded_by_later_approval_is_not_blocking(self):
        rv = [{"author": {"login": "rev"}, "state": "CHANGES_REQUESTED", "commit": {"oid": HEAD}},
              {"author": {"login": "rev"}, "state": "APPROVED", "authorAssociation": "MEMBER", "commit": {"oid": HEAD}}]
        code, _ = self.go(FakeGh(base_pr(reviews=rv)))
        self.assertEqual(code, omr.EXIT_OK)

    def test_not_clean(self):
        for mss in ("BLOCKED", "BEHIND", "DIRTY", "UNSTABLE", "UNKNOWN"):
            self.assertRefused(FakeGh(base_pr(mergeStateStatus=mss)), "mergeStateStatus")
        self.assertRefused(FakeGh(base_pr(mergeable="CONFLICTING")), "mergeable")

    def test_wrong_author_is_class_c_without_approval(self):
        self.assertRefused(FakeGh(base_pr(author={"login": "stranger"})), "class C needs")

    def test_repo_not_allowlisted(self):
        self.allow.write_text(json.dumps({"repos": {"Other/repo": allow_doc()["repos"][REPO]}}))
        self.assertRefused(FakeGh(), "not on the allowlist")
        self.allow.write_text(json.dumps({"repos": [REPO]}))  # the old list format is not accepted
        self.assertRefused(FakeGh(), "allowlist must map")

    def test_allowlist_missing_or_empty_is_refused(self):
        self.assertRefused(FakeGh(), "allowlist", allow=self.tmp_real / "nope.json")
        self.allow.write_text(json.dumps({"repos": {}}))
        self.assertRefused(FakeGh(), "allowlist must map")

    def test_missing_pr_fields_fail_closed(self):
        for key in ("state", "isDraft", "author", "headRefOid", "mergeable", "mergeStateStatus", "reviews",
                    "statusCheckRollup", "files", "reviewDecision", "baseRefName"):
            pr = base_pr()
            del pr[key]
            self.assertRefused(FakeGh(pr), "missing or malformed")

    def test_evidence_head_mismatch_fail_and_missing(self):
        self.write_evidence(head=OTHER)
        self.assertRefused(FakeGh(), "evidence head")
        self.write_evidence(verdict="FAIL")
        self.assertRefused(FakeGh(), "verdict")
        self.write_evidence(pr=8)
        self.assertRefused(FakeGh(), "evidence pr")
        self.write_evidence(repo="Other/repo")
        self.assertRefused(FakeGh(), "evidence repo mismatch")
        self.assertRefused(FakeGh(), "evidence missing", evidence=self.tmp_real / "none.json")
        self.evidence.write_text("not json")
        self.assertRefused(FakeGh(), "unparseable")

    def test_evidence_requires_every_bound_field_with_the_right_type(self):
        for key in ("repo", "pr", "head", "verdict", "reviewer", "reviewed_at", "reviewer_kind"):
            self.write_evidence(**{key: DROP})
            self.assertRefused(FakeGh(), "evidence")
        for key, bad in (("reviewer", 5), ("reviewer", ""), ("reviewed_at", 123), ("reviewer_kind", ["x"]),
                         ("repo", None), ("pr", True), ("pr", 7.5), ("pr", [7])):
            self.write_evidence(**{key: bad})
            self.assertRefused(FakeGh(), "evidence")

    def test_evidence_pr_may_be_int_or_digit_string(self):
        self.write_evidence(pr="7")
        self.assertEqual(self.go(FakeGh(), dry=True)[0], omr.EXIT_OK)

    def test_evidence_reviewer_must_be_allowlisted_for_the_repo(self):
        self.write_evidence(reviewer="someone-else")
        self.assertRefused(FakeGh(), "not in the allowlisted reviewers")
        self.write_evidence(reviewer="Independent-1")  # exact match only
        self.assertRefused(FakeGh(), "not in the allowlisted reviewers")

    def test_claude_and_codex_role_ids_with_separate_provenance_pass_and_the_run_id_never_decides(self):
        """SPE-152: the runner decides on the allowlisted role id only; provenance fields are carried but never authority."""
        self.allow.write_text(json.dumps(allow_doc(reviewers=["claude-independent-agent", "codex-independent"])))
        for role, harness, session in (("claude-independent-agent", "claude", "a0816cb3b8b0e75bc"), ("codex-independent", "codex", "019e4a6c-run")):
            self.write_evidence(reviewer=role, reviewer_harness=harness, reviewer_session=session)
            self.assertEqual(self.go(FakeGh(), dry=True)[0], omr.EXIT_OK, role)
        # the Fornax #365 shape: a per-run id in the role field is refused by the allowlist, whatever provenance accompanies it
        self.write_evidence(reviewer="independent-subagent-a470e4a8", reviewer_harness="claude", reviewer_session="a470e4a8")
        self.assertRefused(FakeGh(), "not in the allowlisted reviewers")
        # a role that is not enrolled for this repository is refused even though it is a well-formed role id
        self.allow.write_text(json.dumps(allow_doc(reviewers=["claude-independent-agent"])))
        self.write_evidence(reviewer="codex-independent", reviewer_harness="codex", reviewer_session="abc123")
        self.assertRefused(FakeGh(), "not in the allowlisted reviewers")

    def test_evidence_kind_and_timestamp_validated(self):
        self.write_evidence(reviewer_kind="self")
        self.assertRefused(FakeGh(), "reviewer_kind")
        for ts in ("yesterday", "2026-10-20 10:00:00", "2026-13-40T99:00:00Z", "2999-01-01T00:00:00Z"):
            self.write_evidence(reviewed_at=ts)
            self.assertRefused(FakeGh(), "reviewed_at")

    def test_class_a_still_requires_evidence(self):
        gh = FakeGh()
        code, rec = self.go(gh, evidence=self.tmp_real / "absent.json")
        self.assertEqual((rec["class"], code, gh.merges()), (None, omr.EXIT_REFUSED, []))

    def test_bad_syntax_never_reaches_gh(self):
        cases = [dict(repo="nope"), dict(repo="a/b;rm -rf"), dict(repo="a/b c"), dict(repo="a/../b"),
                 dict(repo="a/b\n"), dict(pr="0"), dict(pr="-1"), dict(pr="7 --admin"), dict(pr="7\n"),
                 dict(pr="$(id)"), dict(head="A" * 40), dict(head="a" * 39), dict(head="a" * 41),
                 dict(head=HEAD + " --admin"), dict(head=HEAD + "\n"), dict(head="`id`".ljust(40, "a"))]
        for kw in cases:
            gh = FakeGh()
            code, rec = self.go(gh, **kw)
            self.assertEqual(code, omr.EXIT_REFUSED, kw)
            self.assertEqual(gh.calls, [], f"gh must not be started for {kw}")

    def test_shell_metacharacters_rejected_in_every_arg(self):
        for meta in (";", "&&", "|", "$(x)", "`x`", ">", "<", "'", '"', "\\", "*", "{a,b}", "\t"):
            for kw in (dict(repo=f"a/b{meta}"), dict(pr=f"7{meta}"), dict(head=HEAD[:-1] + meta)):
                gh = FakeGh()
                code, _ = self.go(gh, **kw)
                self.assertEqual((code, gh.calls), (omr.EXIT_REFUSED, []), (meta, kw))


class AllowlistTrust(Base):
    def test_shipped_example_is_never_trusted_by_default_path(self):
        ex = ROOT / "docs/examples/owner-merge-runner-allowlist.example.json"
        self.assertTrue(ex.exists())
        self.assertNotEqual(os.path.realpath(omr.DEFAULT_ALLOWLIST), os.path.realpath(ex))
        self.assertRefused(FakeGh(), "git worktree", allow=ex)  # the repo copy is refused even if pointed at

    def test_symlink_refused(self):
        link = self.tmp_real / "link.json"
        link.symlink_to(self.allow)
        self.assertRefused(FakeGh(), "non-symlink", allow=link)

    def test_group_or_world_writable_file_or_dir_refused(self):
        for mode in (0o664, 0o666, 0o646):
            os.chmod(self.allow, mode)
            self.assertBlocked(FakeGh(), "writable")
        os.chmod(self.allow, 0o644)
        os.chmod(self.tmp.name, 0o777)
        try:
            self.assertBlocked(FakeGh(), "writable")
        finally:
            os.chmod(self.tmp.name, 0o700)

    def test_inside_git_worktree_refused(self):
        wt = self.tmp_real / "wt"
        wt.mkdir()
        (wt / ".git").write_text("gitdir: /nowhere")
        f = wt / "allow.json"
        f.write_text(json.dumps(allow_doc()))
        self.assertRefused(FakeGh(), "git worktree", allow=f)

    def test_foreign_owner_refused(self):
        real = os.geteuid
        omr.os.geteuid = lambda: real() + 1
        try:
            self.assertBlocked(FakeGh(), "not owned")
        finally:
            omr.os.geteuid = real

    def test_group_writable_ancestor_refused(self):
        sub = self.tmp_real / "a" / "b"
        sub.mkdir(parents=True)
        f = sub / "allow.json"
        f.write_text(json.dumps(allow_doc()))
        os.chmod(sub.parent, 0o775)
        self.assertBlocked(FakeGh(), "writable", allow=f)
        os.chmod(sub.parent, 0o700)
        self.assertEqual(self.go(FakeGh(), dry=True, allow=f)[0], omr.EXIT_OK)

    def test_symlinked_ancestor_refused(self):
        real = self.tmp_real / "real"
        real.mkdir()
        (real / "allow.json").write_text(json.dumps(allow_doc()))
        link = self.tmp_real / "linkdir"
        link.symlink_to(real)
        self.assertRefused(FakeGh(), "symlink", allow=link / "allow.json")

    def test_sticky_root_owned_writable_ancestor_is_the_only_writable_exception(self):
        real_lstat = os.lstat
        target = str(self.tmp_real.parent)

        def fake(path, *a, **k):
            st = real_lstat(path, *a, **k)
            if str(path) == target:
                vals = list(st)
                vals[0] = stat.S_IFDIR | 0o1777
                vals[4] = 0
                return os.stat_result(vals)
            return st
        omr.os.lstat = fake
        try:
            self.assertEqual(omr.dir_chain_problems(str(self.tmp_real)), [])
            def fake2(path, *a, **k):
                st = fake(path, *a, **k)
                if str(path) == target:
                    vals = list(st)
                    vals[0] = stat.S_IFDIR | 0o777  # writable, not sticky
                    return os.stat_result(vals)
                return st
            omr.os.lstat = fake2
            self.assertTrue(any("writable" in p for p in omr.dir_chain_problems(str(self.tmp_real))))
        finally:
            omr.os.lstat = real_lstat

    def test_allowlist_is_read_through_the_checked_descriptor(self):
        opened, real_open = [], os.open

        def spy(path, flags, *a, **k):
            opened.append((str(path), flags))
            return real_open(path, flags, *a, **k)
        omr.os.open = spy
        try:
            self.assertEqual(self.go(FakeGh(), dry=True)[0], omr.EXIT_OK)
        finally:
            omr.os.open = real_open
        flags = [f for p, f in opened if p == str(self.allow)]
        self.assertEqual(len(flags), 1)
        self.assertTrue(flags[0] & os.O_NOFOLLOW)
        src = (ROOT / "scripts/owner-merge-runner.py").read_text()
        body = src[src.index("def read_trusted_file"):src.index("def load_allowlist")]
        self.assertNotIn("open(path", body.replace("os.open(path", ""))  # no second open by pathname

    def test_fifo_or_directory_allowlist_refused(self):
        fifo = self.tmp_real / "fifo.json"
        os.mkfifo(fifo)
        # O_NONBLOCK is not used by the runner, so refuse before reading: opening a FIFO read-only blocks
        # only without a writer; open a writer thread-free by testing the directory case instead.
        d = self.tmp_real / "dir.json"
        d.mkdir()
        self.assertRefused(FakeGh(), "allowlist", allow=d)

    def test_trusted_file_is_accepted(self):
        code, _ = self.go(FakeGh(), dry=True)
        self.assertEqual(code, omr.EXIT_OK)


class ClassCAssociation(Base):
    def pr_with(self, assoc, **over):
        return base_pr(author={"login": "someone"}, reviews=[
            {"author": {"login": "rev"}, "state": "APPROVED", "authorAssociation": assoc, "commit": {"oid": HEAD}}], **over)

    def test_untrusted_associations_refused(self):
        for assoc in ("NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "MANNEQUIN", None):
            self.assertRefused(FakeGh(self.pr_with(assoc)), "OWNER, MEMBER or COLLABORATOR")

    def test_trusted_associations_accepted(self):
        for assoc in ("OWNER", "MEMBER", "COLLABORATOR"):
            code, _ = self.go(FakeGh(self.pr_with(assoc)))
            self.assertEqual(code, omr.EXIT_OK, assoc)

    def test_cross_repository_needs_authenticated_user_approval(self):
        self.assertRefused(FakeGh(self.pr_with("OWNER", isCrossRepository=True)), "cross-repository")
        pr = self.pr_with("OWNER", isCrossRepository=True)
        pr["reviews"].append({"author": {"login": ME}, "state": "APPROVED", "authorAssociation": "OWNER",
                              "commit": {"oid": HEAD}})
        code, _ = self.go(FakeGh(pr))
        self.assertEqual(code, omr.EXIT_OK)


class EvidenceBindingAndAge(Base):
    def test_base_branch_required_and_bound(self):
        self.write_evidence(base=DROP)
        self.assertRefused(FakeGh(), "evidence field base")
        self.write_evidence(base="release")
        self.assertRefused(FakeGh(), "evidence base branch")
        self.write_evidence(base=5)
        self.assertRefused(FakeGh(), "evidence field base")

    def test_base_branch_change_at_the_recheck_refuses(self):
        gh = FakeGh(later=base_pr(baseRefName="release"))
        code, rec = self.go(gh)
        self.assertEqual((code, gh.merges()), (omr.EXIT_REFUSED, []))
        self.assertIn("changed before execution", " ".join(rec["reasons"]))
        self.assertIn("base branch changed since the first read", " ".join(rec["reasons"]))

    def test_final_read_runs_the_full_decision_on_both_passes(self):
        """Read 2 closes the first pass, read 4 is the last read before the merge; each must be fully clean."""
        bad_roll = green() + [{"__typename": "CheckRun", "name": "security", "status": "COMPLETED", "conclusion": "FAILURE"}]
        no_sonar = [green()[0]]
        cases = {
            "changes requested": base_pr(reviews=[{"author": {"login": "rev"}, "state": "CHANGES_REQUESTED",
                                                    "commit": {"oid": HEAD}}]),
            "failed check": base_pr(statusCheckRollup=bad_roll),
            "required check gone": base_pr(statusCheckRollup=no_sonar),
            "draft": base_pr(isDraft=True), "closed": base_pr(state="CLOSED"),
            "not clean": base_pr(mergeStateStatus="BLOCKED"), "conflicting": base_pr(mergeable="CONFLICTING"),
            "malformed check": base_pr(statusCheckRollup=green() + [{"name": "x"}]),
            "class changed": base_pr(author={"login": "stranger"}),
            "review decision": base_pr(reviewDecision="CHANGES_REQUESTED"),
        }
        for read in (2, 4):
            for name, pr in cases.items():
                gh = FakeGh()
                gh.overrides = {read: pr}
                code, rec = self.go(gh)
                self.assertEqual((code, gh.merges()), (omr.EXIT_REFUSED, []), (read, name))
                self.assertEqual(gh.fetches, read, (read, name))

    def test_base_flip_during_ruleset_detail_read_refuses(self):
        gh = FakeGh()
        gh.on_ruleset = lambda: gh.pr.update(baseRefName="release")
        code, rec = self.go(gh)
        self.assertEqual((code, gh.merges()), (omr.EXIT_REFUSED, []))
        self.assertIn("changed while server-side state was being read", " ".join(rec["reasons"]))

    def test_base_change_between_reads_with_new_signed_evidence_for_new_base_refuses(self):
        self.allow.write_text(json.dumps(dict(allow_doc(), evidence_key_file=str(self.tmp_real / "k.key"))))
        key = b"SYNTHETIC-TEST-KEY-0123456789abcdef-NOT-A-SECRET"
        (self.tmp_real / "k.key").write_bytes(key)
        os.chmod(self.tmp_real / "k.key", 0o600)

        def signed(base):
            self.write_evidence(base=base)
            ev = json.loads(self.evidence.read_text())
            ev["hmac"] = omr.evidence_mac(key, ev)
            self.evidence.write_text(json.dumps(ev))
        signed("main")
        gh = FakeGh(later=base_pr(baseRefName="release"))
        gh.on_fetch = lambda n: signed("release") if n == 3 else None  # attacker re-signs for the new base
        code, rec = self.go(gh)
        self.assertEqual((code, gh.merges()), (omr.EXIT_REFUSED, []))
        self.assertIn("base branch changed since the first read", " ".join(rec["reasons"]))

    def test_evidence_changed_between_passes_refuses_even_with_same_base(self):
        gh = FakeGh()
        gh.on_fetch = lambda n: self.write_evidence(reviewed_at="2026-10-20T11:00:00Z") if n == 3 else None
        code, rec = self.go(gh)
        self.assertEqual((code, gh.merges()), (omr.EXIT_REFUSED, []))
        self.assertIn("evidence file changed since the first read", " ".join(rec["reasons"]))

    def test_head_flip_during_protection_reads_refuses(self):
        gh = FakeGh()
        gh.on_ruleset = lambda: gh.pr.update(headRefOid=OTHER)
        self.assertEqual(self.go(gh)[0], omr.EXIT_REFUSED)
        self.assertEqual(gh.merges(), [])

    def test_protection_is_read_for_the_pinned_base(self):
        gh = FakeGh()
        self.assertEqual(self.go(gh)[0], omr.EXIT_OK)
        reads = [c[1] for c in gh.calls if c[0] == "api" and c[1].startswith("repos/")]
        self.assertTrue(reads and all("/main" in r or "/rulesets/" in r for r in reads), reads)

    def test_protection_reads_follow_a_non_main_pinned_base(self):
        self.write_evidence(base="release/1.x")
        gh = FakeGh(base_pr(baseRefName="release/1.x"))
        self.assertEqual(self.go(gh)[0], omr.EXIT_OK)
        reads = [c[1] for c in gh.calls if c[0] == "api" and c[1].startswith("repos/")]
        self.assertIn(f"repos/{REPO}/rules/branches/release/1.x?per_page=100", reads)
        self.assertIn(f"repos/{REPO}/branches/release/1.x/protection", reads)

    def test_readback_with_changed_base_is_an_incident_with_its_own_exit_code(self):
        gh = FakeGh()
        gh.readback_base = "release"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, rec = self.go(gh)
        self.assertEqual((code, rec["outcome"], rec["base"]), (omr.EXIT_BASE_MISMATCH, "UNVERIFIED", "main"))
        self.assertNotIn(code, (omr.EXIT_OK, omr.EXIT_UNVERIFIED))
        self.assertIn("POSSIBLE MERGE TO UNREVIEWED BASE", err.getvalue())
        self.assertEqual(rec["incident"], "POSSIBLE MERGE TO UNREVIEWED BASE")
        final = self.records()[-1]
        self.assertEqual(final["incident"], "POSSIBLE MERGE TO UNREVIEWED BASE")
        self.assertIn("POSSIBLE MERGE TO UNREVIEWED BASE", " ".join(final["reasons"]))
        self.assertEqual(len(gh.merges()), 1)

    def test_not_merged_readback_keeps_the_plain_unverified_code(self):
        code, rec = self.go(FakeGh(merged=False))
        self.assertEqual((code, "incident" in rec), (omr.EXIT_UNVERIFIED, False))

    def test_first_read_with_different_base_refuses(self):
        self.assertRefused(FakeGh(base_pr(baseRefName="release")), "evidence base branch")

    def test_default_max_age_is_24_hours_and_future_refuses(self):
        self.write_evidence(reviewed_at="2026-10-19T12:00:00Z")  # exactly 24h
        self.assertEqual(self.go(FakeGh(), dry=True)[0], omr.EXIT_OK)
        self.write_evidence(reviewed_at="2026-10-19T11:59:59Z")
        self.assertRefused(FakeGh(), "older than max_evidence_age_hours")
        self.write_evidence(reviewed_at="2026-10-20T12:01:01Z")
        self.assertRefused(FakeGh(), "in the future")

    def test_configured_age_is_honoured_and_bounded(self):
        self.allow.write_text(json.dumps(allow_doc(max_evidence_age_hours=1)))
        self.write_evidence(reviewed_at="2026-10-20T10:30:00Z")
        self.assertRefused(FakeGh(), "older than")
        self.allow.write_text(json.dumps(allow_doc(max_evidence_age_hours=168)))
        self.write_evidence(reviewed_at="2026-10-14T12:00:00Z")
        self.assertEqual(self.go(FakeGh(), dry=True)[0], omr.EXIT_OK)
        for bad in (0, -1, 169, 1.5, "24", True):
            self.allow.write_text(json.dumps(allow_doc(max_evidence_age_hours=bad)))
            self.assertRefused(FakeGh(), "invalid")


class SignedEvidence(Base):
    KEY = b"SYNTHETIC-TEST-KEY-0123456789abcdef-NOT-A-SECRET"

    def setUp(self):
        super().setUp()
        self.keyfile = self.tmp_real / "keys" / "evidence.key"
        self.keyfile.parent.mkdir(mode=0o700)
        self.put_key(self.KEY)

    def put_key(self, data, mode=0o600):
        self.keyfile.write_bytes(data)
        os.chmod(self.keyfile, mode)

    def enable(self, **cfg):
        doc = allow_doc(**cfg)
        doc["evidence_key_file"] = str(self.keyfile)
        self.allow.write_text(json.dumps(doc))

    def sign(self, key=None, **over):
        self.write_evidence(**over)
        ev = json.loads(self.evidence.read_text())
        ev["hmac"] = omr.evidence_mac(key or self.KEY, ev)
        self.evidence.write_text(json.dumps(ev))

    def test_valid_signature_accepted_and_recorded(self):
        self.enable()
        self.sign()
        code, rec = self.go(FakeGh())
        self.assertEqual((code, rec["signed_evidence"]), (omr.EXIT_OK, True))

    def test_signature_required_by_default_when_key_configured(self):
        self.enable()
        self.write_evidence()  # no hmac
        self.assertRefused(FakeGh(), "signature missing or invalid")

    def test_tampered_wrong_key_and_malformed_signatures_refuse(self):
        self.enable()
        self.sign()
        ev = json.loads(self.evidence.read_text())
        for mutate in (lambda e: e.update(head=OTHER), lambda e: e.update(reviewer="independent-1 "),
                       lambda e: e.update(verdict="PASS ", reviewed_at="2026-10-20T11:00:00Z"),
                       lambda e: e.update(extra="x"), lambda e: e.update(hmac="0" * 64),
                       lambda e: e.update(hmac=None), lambda e: e.update(hmac=5), lambda e: e.pop("hmac")):
            bad = json.loads(json.dumps(ev))
            mutate(bad)
            self.evidence.write_text(json.dumps(bad))
            code, rec = self.go(FakeGh())
            self.assertEqual(code, omr.EXIT_REFUSED, bad)
        self.sign(key=b"a-different-synthetic-key-of-enough-length!!")
        self.assertRefused(FakeGh(), "signature missing or invalid")

    def test_explicit_waiver_allows_unsigned(self):
        self.enable(require_signed_evidence=False)
        self.write_evidence()
        code, rec = self.go(FakeGh())
        self.assertEqual((code, rec["signed_evidence"]), (omr.EXIT_OK, False))

    def test_unsigned_by_default_without_key_file(self):
        code, rec = self.go(FakeGh())
        self.assertEqual((code, rec["signed_evidence"]), (omr.EXIT_OK, False))

    def test_require_signed_without_key_file_is_invalid_config(self):
        self.allow.write_text(json.dumps(allow_doc(require_signed_evidence=True)))
        self.assertRefused(FakeGh(), "invalid")

    def test_key_file_must_be_trusted(self):
        self.enable()
        self.sign()
        for mode in (0o644, 0o640, 0o604, 0o660):
            os.chmod(self.keyfile, mode)
            self.assertRefused(FakeGh(), "readable or writable by group or others")
        os.chmod(self.keyfile, 0o600)
        self.put_key(b"short")
        self.assertRefused(FakeGh(), "unusable length")
        self.put_key(self.KEY)
        link = self.keyfile.parent / "link.key"
        link.symlink_to(self.keyfile)
        doc = allow_doc()
        doc["evidence_key_file"] = str(link)
        self.allow.write_text(json.dumps(doc))
        self.assertRefused(FakeGh(), "non-symlink")
        doc["evidence_key_file"] = str(self.tmp_real / "absent.key")
        self.allow.write_text(json.dumps(doc))
        self.assertRefused(FakeGh(), "evidence key file")
        doc["evidence_key_file"] = "relative.key"
        self.allow.write_text(json.dumps(doc))
        self.assertRefused(FakeGh(), "absolute path")

    def test_key_file_in_git_worktree_or_loose_ancestor_refused(self):
        self.enable()
        self.sign()
        wt = self.tmp_real / "wt"
        wt.mkdir()
        (wt / ".git").write_text("gitdir: /nowhere")
        k = wt / "k.key"
        k.write_bytes(self.KEY)
        os.chmod(k, 0o600)
        doc = allow_doc()
        doc["evidence_key_file"] = str(k)
        self.allow.write_text(json.dumps(doc))
        self.assertRefused(FakeGh(), "git worktree")
        self.enable()
        os.chmod(self.keyfile.parent, 0o770)
        self.assertBlocked(FakeGh(), "writable")
        os.chmod(self.keyfile.parent, 0o700)

    def test_key_material_never_appears_in_audit_stdout_or_stderr(self):
        self.enable()
        self.sign()
        out, err = io.StringIO(), io.StringIO()
        gh = FakeGh(merge_rc=1, merge_err="permission denied")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            omr.main(["--repo", REPO, "--pr", "7", "--expect-head", HEAD, "--review-evidence", str(self.evidence)],
                     gh=gh, allowlist=str(self.allow), audit=str(self.audit), clock=lambda: NOW)
            self.evidence.write_text("{}")
            omr.main(["--repo", REPO, "--pr", "7", "--expect-head", HEAD, "--review-evidence", str(self.evidence)],
                     gh=FakeGh(), allowlist=str(self.allow), audit=str(self.audit), clock=lambda: NOW)
        blob = out.getvalue() + err.getvalue() + self.audit.read_text()
        self.assertNotIn(self.KEY.decode(), blob)
        self.assertNotIn(omr.evidence_mac(self.KEY, {"a": 1}), blob)
        self.assertNotIn("hmac", self.audit.read_text())

    def test_sign_script_round_trip_and_refusals(self):
        spec = importlib.util.spec_from_file_location("oms", ROOT / "scripts/owner-merge-evidence-sign.py")
        oms = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(oms)
        self.enable()
        self.write_evidence()
        out = self.tmp_real / "signed.json"
        self.assertEqual(oms.main(["--key-file", str(self.keyfile), "--in", str(self.evidence), "--out", str(out)]), 0)
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)
        self.assertEqual(self.go(FakeGh(), evidence=out)[0], omr.EXIT_OK)
        self.assertEqual(oms.main(["--key-file", str(self.keyfile), "--in", str(self.evidence), "--out", str(out)]), 4)  # no overwrite
        os.chmod(self.keyfile, 0o644)
        with contextlib.redirect_stderr(io.StringIO()) as e:
            rc = oms.main(["--key-file", str(self.keyfile), "--in", str(self.evidence), "--out", str(self.tmp_real / "x.json")])
        self.assertEqual(rc, 2)
        self.assertNotIn(self.KEY.decode(), e.getvalue())


class ProtectionErrorClassification(Base):
    def test_only_a_real_http_404_status_means_absent(self):
        for err in ("gh: Not Found (HTTP 404)", "HTTP 404: Not Found (https://api.github.com/repos/x/branches/main/protection)",
                    "gh: Branch not protected (HTTP 404)"):
            code, rec = self.go(FakeGh(protection=(1, err)), dry=True)
            self.assertEqual((code, rec["server_side"]["protection"]), (omr.EXIT_OK, "absent"), err)

    def test_status_token_must_be_complete(self):
        for err in ("HTTP 4040: Not Found", "HTTP 404abc: Not Found", "gh: Not Found (HTTP 4040)", "HTTP 404x",
                    "HTTP 40: x", "HTTP  404", "HTTP 404_", "HTTP 4040: nope (HTTP 404)", "HTTP 404abc (HTTP 404)"):
            self.assertIsNone(omr.http_status(err), err)
            self.assertRefused(FakeGh(protection=(1, err)), "enforce_admins is unverified")
        for err, want in (("gh: Not Found (HTTP 404)", "404"), ("HTTP 404: Not Found", "404"), ("HTTP 404", "404"),
                          ("HTTP 403: x (HTTP 404)", "403")):
            self.assertEqual(omr.http_status(err), want, err)

    def test_other_ambiguous_or_unparseable_errors_are_unreadable_and_refuse(self):
        errs = ("HTTP 403: Resource not accessible by integration (https://api.github.com/repos/x/branches/release-404/protection)",
                "gh: Resource not accessible (HTTP 403) repos/x/branches/release-404/protection",
                "HTTP 403 Not Found? branches/404/protection", "HTTP 500: Internal error 404", "HTTP 401 Bad credentials 404",
                "Not Found", "404", "branch release-404 missing", "HTTP 40", "dial tcp: lookup api.github.com ... 404", "",
                "HTTP 403: forbidden (HTTP 404)")
        for err in errs:
            self.assertRefused(FakeGh(protection=(1, err)), "enforce_admins is unverified")

    def test_branch_names_containing_404_do_not_confuse_the_classifier(self):
        self.write_evidence(base="release-404")
        pr = base_pr(baseRefName="release-404")
        self.assertRefused(FakeGh(pr, protection=(1, "HTTP 403: nope repos/x/branches/release-404/protection")),
                           "enforce_admins is unverified")
        code, rec = self.go(FakeGh(pr, protection=(1, "gh: Not Found (HTTP 404)")), dry=True)
        self.assertEqual((code, rec["server_side"]["protection"]), (omr.EXIT_OK, "absent"))

    def test_unreadable_protection_without_ruleset_checks_stays_an_error(self):
        gh = FakeGh(rules=[], protection=(1, "HTTP 403: nope 404"))
        self.assertEqual((self.go(gh)[0], gh.merges()), (omr.EXIT_ERROR, []))


class MalformedInputFailsClosed(Base):
    def audited_refusal(self, gh, code_expected=None, **kw):
        code, rec = self.go(gh, **kw)
        self.assertEqual(gh.merges(), [])
        self.assertEqual(code, omr.EXIT_REFUSED if code_expected is None else code_expected, rec)
        self.assertTrue(self.audit.exists(), "an audit record must exist")
        return rec

    def test_signature_shape_is_validated_before_compare(self):
        key = SignedEvidence.KEY
        keyfile = self.tmp_real / "k.key"
        keyfile.write_bytes(key)
        os.chmod(keyfile, 0o600)
        self.allow.write_text(json.dumps(dict(allow_doc(), evidence_key_file=str(keyfile))))
        good = omr.evidence_mac(key, json.loads(json.dumps({
            "repo": REPO, "pr": 7, "base": "main", "head": HEAD, "verdict": "PASS", "reviewer": "independent-1",
            "reviewer_kind": "independent-agent", "reviewed_at": "2026-10-20T10:00:00Z"})))
        for bad in ("é" * 64, good.upper(), good[:-1], good + "0", "", " " * 64, "0" * 63 + "g"):
            self.write_evidence(hmac=bad)
            self.audit_refused = self.audited_refusal(FakeGh())

    def test_malformed_review_elements_refuse_with_an_audit_record(self):
        for reviews in (["malformed"], [None], [5], [[]], [{"author": "x", "state": "APPROVED"}],
                        [{"author": None, "state": "APPROVED"}], [{"author": {"login": 5}, "state": "APPROVED"}],
                        [{"author": {"login": "a"}, "state": 5}], [{"author": {"login": "a"}, "state": "APPROVED", "commit": "x"}],
                        [{"state": "APPROVED"}], {"a": 1}, "reviews"):
            rec = self.audited_refusal(FakeGh(base_pr(reviews=reviews)))
            self.assertIn(rec["outcome"], ("REFUSED",), reviews)

    def test_unexpected_exception_at_every_stage_is_audited_and_never_merges(self):
        def boom(*a, **k):
            raise ZeroDivisionError("injected")
        stages = ["load_allowlist", "repo_config", "load_key", "decide", "load_evidence", "check_server_protection",
                  "summarize_checks", "evaluate"]
        keyfile = self.tmp_real / "k2.key"
        keyfile.write_bytes(SignedEvidence.KEY)
        os.chmod(keyfile, 0o600)
        self.allow.write_text(json.dumps(dict(allow_doc(), evidence_key_file=str(keyfile))))
        self.write_evidence()
        ev = json.loads(self.evidence.read_text())
        ev["hmac"] = omr.evidence_mac(SignedEvidence.KEY, ev)
        self.evidence.write_text(json.dumps(ev))
        for name in stages:
            real = getattr(omr, name)
            setattr(omr, name, boom)
            try:
                gh = FakeGh()
                code, rec = self.go(gh)
            finally:
                setattr(omr, name, real)
            self.assertEqual((code, gh.merges(), rec["outcome"]), (omr.EXIT_INTERNAL, [], "ERROR"), (name, rec["reasons"]))
            self.assertEqual(self.records()[-1]["outcome"], "ERROR", name)
            self.assertIn("unexpected ZeroDivisionError", " ".join(rec["reasons"]), name)

    def test_unexpected_exception_from_gh_before_exec_is_audited(self):
        class Boom(FakeGh):
            def __call__(self, argv):
                if argv[:2] == ["pr", "view"] and self.fetches >= 1:
                    raise KeyError("injected")
                return super().__call__(argv)
        gh = Boom()
        code, rec = self.go(gh)
        self.assertEqual((code, gh.merges()), (omr.EXIT_INTERNAL, []))

    def test_second_pass_exception_and_pending_write_exception_do_not_merge(self):
        calls = {"n": 0}
        real = omr.decide

        def second_boom(*a, **k):
            calls["n"] += 1
            if calls["n"] >= 3:  # read 1, then read 2 (first pass end), then the second pass
                raise ZeroDivisionError("injected")
            return real(*a, **k)
        omr.decide = second_boom
        try:
            gh = FakeGh()
            code, _ = self.go(gh)
        finally:
            omr.decide = real
        self.assertEqual((code, gh.merges()), (omr.EXIT_INTERNAL, []))
        real_w, state = omr.write_audit, {"n": 0}

        def pending_boom(path, record):
            state["n"] += 1
            if state["n"] == 1:
                raise ValueError("injected")
            return real_w(path, record)
        omr.write_audit = pending_boom
        try:
            gh = FakeGh()
            code, rec = self.go(gh)
        finally:
            omr.write_audit = real_w
        self.assertEqual((code, gh.merges()), (omr.EXIT_INTERNAL, []))
        self.assertEqual(self.records()[-1]["outcome"], "ERROR")

    def test_pending_record_still_precedes_exec_and_post_merge_exception_is_flagged(self):
        class Boom(FakeGh):
            def __call__(self, argv):
                if argv[:2] == ["pr", "view"] and argv[6] == omr.READBACK_FIELDS:
                    raise KeyError("injected")
                return super().__call__(argv)
        gh = Boom()
        code, rec = self.go(gh)
        self.assertEqual((code, len(gh.merges())), (omr.EXIT_INTERNAL, 1))
        recs = self.records()
        self.assertEqual([r["outcome"] for r in recs], ["PENDING", "ERROR"])
        self.assertIn("may already be merged", " ".join(recs[-1]["reasons"]))
        self.assertTrue(recs[-1]["merge_attempted"])


def inspect_source(name):
    return inspect.getsource(getattr(omr, name))


class Redaction(Base):
    CASES = [  # (text, fragments that must not survive)
        ("HTTP 401: Authorization: Basic c3ludGhldGljOnBhc3N3b3Jk", ["c3ludGhldGljOnBhc3N3b3Jk", "Basic c3"]),
        ("authorization=Token abcdefgh12345 more", ["abcdefgh12345", "more"]),
        ('password="my secret pass phrase" tail', ["my secret", "pass phrase", "phrase"]),
        ("password='a b c d' tail", ["a b c", "c d"]),
        ("secret = 'two words here'", ["two words", "words here"]),
        ("token=abc def ghi", ["abc", "def", "ghi"]),
        ("api_key: sk-synthetic 12 34", ["sk-synthetic", "12 34"]),
        ("X-Api-Key=synthetic-value-1", ["synthetic-value-1"]),
        ("apikey = \"quoted key with spaces\"", ["quoted key", "with spaces"]),
        ("Authorization: Bearer abcdefghijklmnop", ["abcdefghijklmnop"]),
        ("got Basic dXNlcjpwYXNz back", ["dXNlcjpwYXNz"]),
        ("passwd: s3cr3t value", ["s3cr3t", "value"]),
        ("access_token=zzz yyy", ["zzz", "yyy"]),
        ("ghp_" + "A1b2C3d4" * 3, ["A1b2C3d4"]),
        ("github_pat_" + "x1" * 12, ["x1x1x1"]),
    ]

    def test_whole_credential_values_are_redacted(self):
        for text, gone in self.CASES:
            out = omr.scrub(text)
            self.assertIn("[redacted]", out, text)
            for frag in gone:
                self.assertNotIn(frag, out, (text, frag))

    def test_head_shas_and_plain_text_are_not_redacted(self):
        self.assertEqual(omr.scrub(HEAD), HEAD)
        self.assertEqual(omr.scrub("PR is a draft"), "PR is a draft")

    def test_gh_error_is_stage_status_and_category_only(self):
        self.assertEqual(omr.gh_error("HTTP 403: whatever", "merge"), "gh failure stage=merge status=403 category=denied")
        self.assertEqual(omr.gh_error("HTTP 401", "pr-view"), "gh failure stage=pr-view status=401 category=denied")
        self.assertEqual(omr.gh_error("gh: Not Found (HTTP 404)", "protection-read"),
                         "gh failure stage=protection-read status=404 category=not-found")
        self.assertEqual(omr.gh_error("HTTP 502: Bad gateway", "rules-read"),
                         "gh failure stage=rules-read status=502 category=error")
        self.assertEqual(omr.gh_error("HTTP 4040: x", "merge"), "gh failure stage=merge status=unknown category=unreadable")
        self.assertEqual(omr.gh_error("", "merge"), "gh failure stage=merge status=unknown category=unreadable")
        body = inspect_source("gh_error").split('"""')[2]  # code only, not the docstring
        for forbidden in ("sha256", "hashlib", "scrub(", "excerpt", "[:"):
            self.assertNotIn(forbidden, body)

    HOSTILE = [
        'HTTP 403: Bearer "SYNq1 SYNq2" and SYNtail',
        'HTTP 403: password="SYNa\\"SYNb" SYNtail2',
        "HTTP 500: Authorization: Basic SYNdXNlcjpwYXNz\nSYNsecondline token=SYNtok",
        "HTTP 403: ghp_SYN" + "A" * 24 + " github_pat_SYN" + "b" * 24,
        "HTTP 401: api_key='SYN k e y' x-api-key: SYNxk\nline3 SYNline3 secret=\"SYN s s\"",
        "SYNnostatus Bearer SYNb64== password SYNpw",
        "HTTP 404: Not Found SYNpath/repos/SYNowner/SYNrepo\n\n\tSYNtabbed",
    ]
    LEAKS = ["SYN", "Bearer", "Basic", "Authorization", "password", "api_key", "token=", "secret=", "ghp_", "github_pat_"]

    def run_path(self, path, hostile):
        class Gh(FakeGh):
            def __call__(inner, argv):
                if path == "pr-view" and argv[:2] == ["pr", "view"]:
                    return 1, "", hostile
                if path == "rules-read" and argv[0] == "api" and "/rules/branches/" in argv[1]:
                    return 1, "", hostile
                return super().__call__(argv)
        if path == "protection-read":
            gh = Gh(rules=[], protection=(1, hostile))
        elif path == "merge":
            gh = Gh(merge_rc=1, merge_err=hostile)
        else:
            gh = Gh()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            omr.main(["--repo", REPO, "--pr", "7", "--expect-head", HEAD, "--review-evidence", str(self.evidence)],
                     gh=gh, allowlist=str(self.allow), audit=str(self.audit), clock=lambda: NOW)
        return self.audit.read_text() + out.getvalue() + err.getvalue()

    def test_hostile_stderr_appears_nowhere_on_any_gh_failure_path(self):
        for path in ("pr-view", "rules-read", "protection-read", "merge"):
            for hostile in self.HOSTILE:
                if self.audit.exists():
                    self.audit.unlink()
                blob = self.run_path(path, hostile)
                status = re.search(r"HTTP (\d{3})", hostile)
                if not (path == "protection-read" and status and status.group(1) == "404"):  # a real 404 is "absent"
                    self.assertIn(f"stage={path}", blob, (path, hostile))
                    self.assertIn(f"status={status.group(1) if status else 'unknown'}", blob, (path, hostile))
                for leak in self.LEAKS:
                    self.assertNotIn(leak, blob, (path, hostile, leak))
                for word in re.findall(r"[A-Za-z0-9_+/=.-]{3,}", hostile):
                    if word in ("403", "401", "404", "500", "HTTP", "Not", "Found", "line3", "and"):
                        continue
                    self.assertNotIn(word, blob, (path, hostile, word))


class FifoPaths(Base):
    @contextlib.contextmanager
    def guard(self, seconds=10):
        def alarm(*_):
            raise AssertionError("runner hung on a FIFO")
        old = signal.signal(signal.SIGALRM, alarm)
        signal.alarm(seconds)
        try:
            yield
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)

    def fifo(self, name):
        path = self.tmp_real / name
        os.mkfifo(path, 0o600)
        return path

    def test_allowlist_fifo_is_refused_promptly(self):
        with self.guard():
            gh = FakeGh()
            code, rec = self.go(gh, allow=self.fifo("allow.fifo"))
        self.assertEqual((code, gh.merges()), (omr.EXIT_REFUSED, []))
        self.assertIn("not a regular", " ".join(rec["reasons"]))
        self.assertTrue(self.audit.exists())

    def test_key_file_fifo_is_refused_promptly(self):
        fifo = self.fifo("key.fifo")
        self.allow.write_text(json.dumps(dict(allow_doc(), evidence_key_file=str(fifo))))
        with self.guard():
            gh = FakeGh()
            code, rec = self.go(gh)
        self.assertEqual((code, gh.merges()), (omr.EXIT_REFUSED, []))
        self.assertIn("not a regular", " ".join(rec["reasons"]))

    def test_evidence_fifo_is_refused_promptly(self):
        with self.guard():
            gh = FakeGh()
            code, rec = self.go(gh, evidence=self.fifo("ev.fifo"))
        self.assertEqual((code, gh.merges()), (omr.EXIT_REFUSED, []))
        self.assertIn("not a regular", " ".join(rec["reasons"]))

    def test_audit_fifo_blocks_the_merge_promptly(self):
        os.makedirs(self.audit.parent)
        os.mkfifo(self.audit, 0o600)
        with self.guard():
            gh = FakeGh()
            code, rec = self.go(gh)
        self.assertEqual(gh.merges(), [])
        self.assertNotEqual(code, omr.EXIT_OK)

    def test_device_files_are_refused_not_read(self):
        with self.guard():
            code, rec = self.go(FakeGh(), evidence=pathlib.Path("/dev/zero"))
        self.assertEqual(code, omr.EXIT_REFUSED)


class Outcomes(Base):
    def test_denial_recorded_not_retried(self):
        gh = FakeGh(merge_rc=1, merge_err="GraphQL: Merge Without Review denied: permission denied")
        code, rec = self.go(gh)
        self.assertEqual((code, rec["outcome"]), (omr.EXIT_DENIED, "DENIED"))
        self.assertEqual(len(gh.merges()), 1)
        self.assertEqual(self.records()[-1]["outcome"], "DENIED")

    def test_other_gh_failure_is_error_not_retried(self):
        gh = FakeGh(merge_rc=1, merge_err="network unreachable")
        code, rec = self.go(gh)
        self.assertEqual((code, rec["outcome"]), (omr.EXIT_ERROR, "ERROR"))
        self.assertEqual(len(gh.merges()), 1)

    def test_not_merged_after_success_is_unverified(self):
        gh = FakeGh(merged=False)
        code, rec = self.go(gh)
        self.assertEqual((code, rec["outcome"]), (omr.EXIT_UNVERIFIED, "UNVERIFIED"))

    def test_exit_codes_are_distinct(self):
        codes = {omr.EXIT_OK, omr.EXIT_REFUSED, omr.EXIT_DENIED, omr.EXIT_ERROR, omr.EXIT_UNVERIFIED, omr.EXIT_AUDIT,
                 omr.EXIT_BASE_MISMATCH, omr.EXIT_INTERNAL, omr.EXIT_USAGE}
        self.assertEqual(len(codes), 9)

    def test_gh_unavailable_is_error(self):
        def broken(argv):
            return 1, "", "boom"
        code, rec = self.go(broken)
        self.assertEqual((code, rec["outcome"]), (omr.EXIT_ERROR, "ERROR"))

    def test_audit_unwritable_blocks_merge(self):
        gh = FakeGh()
        blocker = self.tmp_real / "file"
        blocker.write_text("x")
        code, rec = omr.run(REPO, "7", HEAD, str(self.evidence), str(self.allow), str(blocker / "log"), False, gh,
                               clock=lambda: NOW)
        self.assertNotEqual(code, omr.EXIT_OK)
        self.assertEqual(gh.merges(), [])


class Audit(Base):
    def test_audit_written_0600_append_only_and_clean(self):
        self.go(FakeGh())
        self.go(FakeGh(base_pr(isDraft=True)))
        self.assertEqual(stat.S_IMODE(os.stat(self.audit).st_mode), 0o600)
        recs = self.records()
        self.assertEqual([r["outcome"] for r in recs], ["PENDING", "MERGED", "REFUSED"])
        for k in ("ts", "repo", "pr", "expected_head", "observed_head", "checks", "decision", "reasons", "outcome"):
            self.assertIn(k, recs[0])
        self.assertEqual(recs[1]["checks"]["success"], 2)

    def test_no_secret_shaped_content_in_audit(self):
        secret = "ghp_" + "A1b2C3d4" * 5
        gh = FakeGh(merge_rc=1, merge_err=f"permission denied token={secret} Bearer abcdef123456")
        self.go(gh)
        text = self.audit.read_text()
        self.assertNotIn(secret, text)
        self.assertNotIn("abcdef123456", text)
        self.assertNotRegex(text, omr.SECRET_RE)

    def test_audit_symlink_refused_no_merge(self):
        os.makedirs(self.audit.parent)
        victim = self.tmp_real / "victim.txt"
        victim.write_text("keep")
        self.audit.symlink_to(victim)
        gh = FakeGh()
        code, rec = self.go(gh)
        self.assertEqual(gh.merges(), [])
        self.assertEqual(victim.read_text(), "keep")
        self.assertNotEqual(code, omr.EXIT_OK)

    def test_audit_hardlink_wrong_mode_or_dir_refused(self):
        os.makedirs(self.audit.parent)
        other = self.tmp_real / "other.jsonl"
        other.write_text("")
        os.chmod(other, 0o600)
        os.link(other, self.audit)  # nlink == 2
        gh = FakeGh()
        self.assertNotEqual(self.go(gh)[0], omr.EXIT_OK)
        self.assertEqual(gh.merges(), [])
        os.unlink(self.audit)
        self.audit.write_text("")
        os.chmod(self.audit, 0o644)
        gh = FakeGh()
        self.assertNotEqual(self.go(gh)[0], omr.EXIT_OK)
        self.assertEqual(gh.merges(), [])
        os.chmod(self.audit, 0o600)
        os.chmod(self.audit.parent, 0o777)
        gh = FakeGh()
        try:
            self.assertNotEqual(self.go(gh)[0], omr.EXIT_OK)
        finally:
            os.chmod(self.audit.parent, 0o700)
        self.assertEqual(gh.merges(), [])

    def test_audit_symlinked_directory_refused(self):
        real = self.tmp_real / "realaudit"
        real.mkdir()
        link = self.tmp_real / "linkaudit"
        link.symlink_to(real)
        gh = FakeGh()
        code, _ = omr.run(REPO, "7", HEAD, str(self.evidence), str(self.allow), str(link / "log.jsonl"), False, gh)
        self.assertEqual((gh.merges(), code == omr.EXIT_OK), ([], False))

    def test_pending_record_fsynced_before_exec(self):
        gh, real = FakeGh(), os.fsync

        def spy(fd):
            gh.calls.append(["FSYNC"])
            return real(fd)
        omr.os.fsync = spy
        try:
            self.assertEqual(self.go(gh)[0], omr.EXIT_OK)
        finally:
            omr.os.fsync = real
        names = [c[0] if c[0] == "FSYNC" else " ".join(c[:2]) for c in gh.calls]
        self.assertLess(names.index("FSYNC"), names.index("pr merge"))

    def test_short_writes_are_looped_into_one_complete_line(self):
        real = os.write
        omr.os.write = lambda fd, data: real(fd, bytes(data[:3]))
        try:
            self.assertEqual(self.go(FakeGh())[0], omr.EXIT_OK)
        finally:
            omr.os.write = real
        recs = self.records()  # every line parses as complete JSON
        self.assertEqual([r["outcome"] for r in recs], ["PENDING", "MERGED"])

    def test_zero_progress_write_raises_and_blocks_merge(self):
        real = os.write
        omr.os.write = lambda fd, data: 0
        gh = FakeGh()
        try:
            code, rec = self.go(gh)
        finally:
            omr.os.write = real
        self.assertEqual(gh.merges(), [])
        self.assertNotEqual(code, omr.EXIT_OK)
        with self.assertRaises(omr.AuditError):
            omr.os.write = lambda fd, data: 0
            try:
                omr.write_all(1, b"abc")
            finally:
                omr.os.write = real

    def test_pending_failure_refuses_before_exec(self):
        blocker = self.tmp_real / "file"
        blocker.write_text("x")
        gh = FakeGh()
        with contextlib.redirect_stderr(io.StringIO()):
            code, rec = omr.run(REPO, "7", HEAD, str(self.evidence), str(self.allow), str(blocker / "log"), False, gh,
                               clock=lambda: NOW)
        self.assertEqual(gh.merges(), [])
        self.assertIn("refusing before execution", " ".join(rec["reasons"]))

    def test_final_record_failure_exits_with_distinct_code_and_stderr_line(self):
        gh = FakeGh()
        gh.on_merge = lambda: os.chmod(self.audit, 0o644)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, rec = self.go(gh)
        self.assertEqual(len(gh.merges()), 1)
        self.assertEqual(code, omr.EXIT_AUDIT)
        self.assertNotEqual(code, omr.EXIT_OK)
        self.assertIn("final audit record", err.getvalue())
        self.assertIn("MERGED", err.getvalue())

    def test_scrub_redacts_common_token_shapes(self):
        for s in ("github_pat_" + "x" * 30, "ghs_" + "y" * 30, "password=hunter2", "Authorization: abc"):
            self.assertIn("[redacted]", omr.scrub(s))


class ArgvFixedness(Base):
    def test_check_argv_allows_only_fixed_shapes(self):
        ok = omr.merge_argv(REPO, "7", HEAD)
        self.assertEqual(omr.check_argv(ok), "merge")
        self.assertEqual(omr.check_argv(["api", "user"]), "user")
        self.assertEqual(omr.check_argv(omr.rules_argv(REPO, "main")), "protection")
        self.assertEqual(omr.check_argv(omr.protection_argv(REPO, "release/1.x")), "protection")
        bad = [ok + ["--admin"], ok + ["--squash"], ok[:-2], [x for x in ok if x != "--merge"],
               ["pr", "merge", "7", "--repo", REPO, "--squash", "--match-head-commit", HEAD],
               ["pr", "merge", "7", "--repo", REPO, "--merge", "--match-head-commit", "x" * 40],
               ["api", "repos/a/b/branches/main"], ["api", "repos/a/b/rules/branches/../x"],
               ["api", "repos/a/b/rules/branches/main"], ["api", "repos/a/b/rules/branches/main?per_page=1000"],
               ["api", f"repos/{REPO}/branches/main/protection", "-X", "DELETE"],
               ["pr", "close", "7", "--repo", REPO], ["api", "user", "-X", "POST"],
               ["pr", "view", "7", "--repo", REPO, "--json", "body"], ["api", "repos/a/b/pulls/7/merge"]]
        for argv in bad:
            with self.assertRaises(RuntimeError, msg=argv):
                omr.check_argv(argv)

    def test_runner_wrapper_blocks_off_shape_calls_before_gh(self):
        gh = FakeGh()
        with self.assertRaises(RuntimeError):
            omr.Runner(gh).call(["pr", "merge", "7", "--repo", REPO, "--admin"])
        self.assertEqual(gh.calls, [])

    def test_subprocess_gh_is_shell_free_with_fixed_argv(self):
        src = (ROOT / "scripts/owner-merge-runner.py").read_text()
        self.assertIn("shell=False", src)
        self.assertNotIn("shell=True", src)
        self.assertNotIn("os.system", src)
        for forbidden in ("--admin", "--rebase", "--auto", "--delete-branch"):
            self.assertNotIn(f'"{forbidden}"', src)
        # SPE-213: --squash exists in exactly two places, the method flag table and the squash argv builder that check_argv re-validates.
        places = [ln.strip() for ln in src.splitlines() if '"--squash"' in ln]
        self.assertEqual(len(places), 2, places)
        self.assertTrue(any(ln.startswith("MERGE_METHOD_FLAGS") for ln in places), places)
        self.assertTrue(any('"--squash", "--subject"' in ln for ln in places), places)

    def test_real_subprocess_path_with_fake_executable_in_tmp(self):
        bin_path = self.tmp_real / "fake-gh"
        log = self.tmp_real / "argv.log"
        script = ("#!/bin/sh\nfor a in \"$@\"; do printf '%s\\n' \"$a\"; done >> LOG\nprintf -- '---\\n' >> LOG\n"
                  "case \"$1 $2\" in 'api user') echo '{\"login\":\"chisanan232\"}';; esac\nexit 0\n")
        bin_path.write_text(script.replace("LOG", f"'{log}'"))
        bin_path.chmod(0o755)
        code, rc_out, _ = omr.SubprocessGh(str(bin_path))(["api", "user"])
        self.assertEqual((code, json.loads(rc_out)["login"]), (0, "chisanan232"))
        self.assertEqual(log.read_text().split(), ["api", "user", "---"])

    def test_a_repeated_option_is_a_usage_error_so_a_wildcard_allow_rule_cannot_carry_a_second_repo(self):
        base = ["--repo", REPO, "--pr", "7", "--expect-head", HEAD, "--review-evidence", "x"]
        for dup in (["--repo", "other-owner/other-repo"], ["--repo=other-owner/other-repo"], ["--pr", "8"], ["--expect-head", HEAD],
                    ["--review-evidence", "y"], ["--dry-run", "--dry-run"]):
            r = subprocess.run([sys.executable, str(ROOT / "scripts/owner-merge-runner.py")] + base + dup, capture_output=True, text=True)
            self.assertEqual(r.returncode, omr.EXIT_USAGE, dup)
        # abbreviations are not accepted (allow_abbrev=False), so `--rep` cannot smuggle a second repo
        for ab in (["--rep", "other-owner/other-repo"], ["--rep=other-owner/other-repo"], ["--re", "x"], ["--repo-x", "y"]):
            r = subprocess.run([sys.executable, str(ROOT / "scripts/owner-merge-runner.py")] + base + ab, capture_output=True, text=True)
            self.assertEqual(r.returncode, omr.EXIT_USAGE, ab)
        # the same shape inside the position a `--pr *` wildcard would span
        r = subprocess.run([sys.executable, str(ROOT / "scripts/owner-merge-runner.py"), "--repo", REPO, "--pr", "7", "--repo", "other-owner/other-repo",
                            "--expect-head", HEAD, "--review-evidence", "x"], capture_output=True, text=True)
        self.assertEqual(r.returncode, omr.EXIT_USAGE)

    def test_cli_has_no_gh_path_allowlist_or_audit_override(self):
        for flag in ("--gh-path", "--allowlist", "--audit-log"):
            r = subprocess.run([sys.executable, str(ROOT / "scripts/owner-merge-runner.py"), flag, "/tmp/x",
                                "--repo", REPO, "--pr", "7", "--expect-head", HEAD, "--review-evidence", "x"],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, omr.EXIT_USAGE, flag)

    def test_default_paths_are_fixed_under_home_dot_claude_not_the_repo(self):
        home = os.path.expanduser("~")
        self.assertEqual(omr.DEFAULT_ALLOWLIST, os.path.join(home, ".claude", "owner-merge-runner-allowlist.json"))
        self.assertEqual(omr.DEFAULT_AUDIT, os.path.join(home, ".claude", "audit", "owner-merge-runner.jsonl"))
        self.assertFalse(str(ROOT) in omr.DEFAULT_ALLOWLIST)
        self.assertFalse((ROOT / "docs/owner-merge-runner-allowlist.json").exists())

    def test_main_uses_injected_gh_and_returns_code(self):
        gh = FakeGh()
        with contextlib.redirect_stdout(io.StringIO()):
            rc = omr.main(["--repo", REPO, "--pr", "7", "--expect-head", HEAD, "--review-evidence", str(self.evidence),
                       "--dry-run"], gh=gh, allowlist=str(self.allow), audit=str(self.audit), clock=lambda: NOW)
        self.assertEqual(rc, omr.EXIT_OK)


JOB_ID = "99"


def never_ran(**over):
    job = {"name": "ci", "head_sha": HEAD, "status": "completed", "conclusion": "failure", "steps": [],
           "runner_id": 0, "runner_name": "", "run_id": 5}
    job.update(over)
    return (0, job)


def unavailable(verdict="FAILURE", url=None, name="ci"):
    return [{"__typename": "CheckRun", "name": name, "status": "COMPLETED", "conclusion": verdict,
             "detailsUrl": f"https://github.com/{REPO}/actions/runs/5/job/{JOB_ID}" if url is None else url},
            {"__typename": "StatusContext", "context": "SonarCloud Code Analysis", "state": "SUCCESS"}]


SKIP_JOB, PASS_JOB, SKIP_RUN, PASS_RUN, WF = "50", "60", "5", "6", 77


def _run(run_id, event, **over):
    r = {"id": int(run_id), "head_sha": HEAD, "status": "completed", "conclusion": "success", "event": event,
         "workflow_id": WF, "path": ".github/workflows/ci.yml", "repository": {"full_name": REPO},
         "head_repository": {"full_name": REPO}}
    r.update(over)
    return r


def _job(job_id, run_id, name="ci", conclusion="success", steps=True, **over):
    j = {"id": int(job_id), "run_id": int(run_id), "name": name, "head_sha": HEAD, "status": "completed",
         "conclusion": conclusion, "runner_id": 3 if steps else 0, "runner_name": "GitHub Actions 3" if steps else "",
         "steps": [{"name": "run", "conclusion": "success"}] if steps else []}
    j.update(over)
    return j


class PathFilteredSkip(Base):
    """SPE-159: a SKIPPED required check is ignored only with proof of a path-filtered skip AND a trusted passing run
    of the same job at the exact head. Everything else (and every API problem) keeps refusing."""

    def build(self, rollup=True, skipped_run=None, pass_check=True, mutate=None, **kw):
        url = lambda run, job: f"https://github.com/{REPO}/actions/runs/{run}/job/{job}"
        skip_entry = {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SKIPPED",
                      "detailsUrl": url(SKIP_RUN, SKIP_JOB)}
        pass_entry = {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS",
                      "detailsUrl": url(PASS_RUN, PASS_JOB)}
        sonar = green()[1]
        entries = [skip_entry] + ([pass_entry] if pass_check else []) + [sonar]
        gh = FakeGh(base_pr(statusCheckRollup=entries if rollup is True else rollup), **kw)
        app = {"slug": "github-actions"}
        cr = [{"id": int(SKIP_JOB), "name": "ci", "head_sha": HEAD, "app": app, "status": "completed", "conclusion": "skipped"}]
        if pass_check:
            cr.append({"id": int(PASS_JOB), "name": "ci", "head_sha": HEAD, "app": app, "status": "completed",
                       "conclusion": "success"})
        gh.runs = lambda name: {"total_count": len(cr), "check_runs": cr if name == "ci" else []}
        gh.jobs = {SKIP_JOB: (0, _job(SKIP_JOB, SKIP_RUN, conclusion="skipped", steps=False)),
                   PASS_JOB: (0, _job(PASS_JOB, PASS_RUN))}
        gate = _job("40", SKIP_RUN, name="changes")
        gh.actions = {SKIP_RUN: (0, _run(SKIP_RUN, "pull_request")),
                      PASS_RUN: (0, _run(PASS_RUN, "workflow_dispatch")),
                      f"{SKIP_RUN}/jobs?per_page=100": (0, {"total_count": 2, "jobs": [
                          gate, _job(SKIP_JOB, SKIP_RUN, conclusion="skipped", steps=False)]})}
        if mutate:
            mutate(gh, cr)
        return gh

    def refused(self, gh):
        self.assertRefused(gh, "check ci is SKIPPED")

    def test_accepted_with_skip_plus_trusted_pass_on_exact_head(self):
        gh = self.build()
        code, rec = self.go(gh, dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertEqual(rec["checks"]["path_filtered_skips"], ["ci"])
        self.assertEqual(rec["checks"]["path_filtered_skips_ignored"], 1)

    def test_real_merge_still_runs_once_and_other_gates_still_checked(self):
        gh = self.build()
        code, rec = self.go(gh)
        self.assertEqual((code, rec["outcome"], len(gh.merges())), (omr.EXIT_OK, "MERGED", 1), rec)
        self.assertRefused(self.build(rollup=True, rules=server_rules(["SonarCloud Code Analysis"])), "not required server-side")
        pr = base_pr(statusCheckRollup=self.build().pr["statusCheckRollup"], mergeable="CONFLICTING")
        gh2 = self.build()
        gh2.pr = pr
        self.assertRefused(gh2, "mergeable is CONFLICTING")

    def test_skip_only_without_any_passing_run_is_refused(self):
        self.refused(self.build(pass_check=False))

    def test_pass_on_a_different_head_only_is_refused(self):
        def m(gh, cr):
            cr[1]["head_sha"] = OTHER
        self.refused(self.build(mutate=m))
        self.refused(self.build(mutate=lambda gh, cr: gh.jobs.__setitem__(PASS_JOB, (0, _job(PASS_JOB, PASS_RUN, head_sha=OTHER)))))
        self.refused(self.build(mutate=lambda gh, cr: gh.actions.__setitem__(PASS_RUN, (0, _run(PASS_RUN, "workflow_dispatch", head_sha=OTHER)))))

    def test_a_failure_is_never_ignored(self):
        fail = {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}
        base = self.build().pr["statusCheckRollup"]
        self.assertRefused(self.build(rollup=base + [fail]), "check ci is FAILURE")
        self.assertRefused(self.build(rollup=[base[0], fail, base[2]]), "check ci is FAILURE")
        # a failing check run listed next to the passing one (rollup shows only the pass and the skip)
        def m(gh, cr):
            cr.append({"id": 61, "name": "ci", "head_sha": HEAD, "app": {"slug": "github-actions"},
                       "status": "completed", "conclusion": "failure"})
        self.refused(self.build(mutate=m))
        for verdict in ("CANCELLED", "TIMED_OUT", "NEUTRAL", "ACTION_REQUIRED", "IN_PROGRESS"):
            with self.subTest(verdict=verdict):
                bad = dict(fail, conclusion=verdict) if verdict != "IN_PROGRESS" else {"__typename": "CheckRun", "name": "ci", "status": "IN_PROGRESS"}
                gh = self.build(rollup=base + [bad])
                code, rec = self.go(gh, dry=True)
                self.assertEqual(code, omr.EXIT_REFUSED, rec)

    def test_untrusted_passes_are_refused(self):
        def app(gh, cr):
            cr[1]["app"] = {"slug": "evil-checks"}
        self.refused(self.build(mutate=app))
        def noapp(gh, cr):
            del cr[1]["app"]
        self.refused(self.build(mutate=noapp))
        cases = {"fork repository": _run(PASS_RUN, "workflow_dispatch", repository={"full_name": "evil/demo-repo"}),
                 "fork head repository": _run(PASS_RUN, "workflow_dispatch", head_repository={"full_name": "evil/demo-repo"}),
                 "null head repository": _run(PASS_RUN, "workflow_dispatch", head_repository=None),
                 "bad event": _run(PASS_RUN, "pull_request_target"),
                 "dynamic workflow": _run(PASS_RUN, "workflow_dispatch", path="dynamic/copilot"),
                 "other path dir": _run(PASS_RUN, "workflow_dispatch", path="scripts/ci.yml"),
                 "different workflow": _run(PASS_RUN, "workflow_dispatch", workflow_id=78),
                 "different workflow file": _run(PASS_RUN, "workflow_dispatch", path=".github/workflows/other.yml"),
                 "not completed": _run(PASS_RUN, "workflow_dispatch", status="in_progress"),
                 "wrong id": _run(PASS_RUN, "workflow_dispatch", id=999)}
        for label, run in cases.items():
            with self.subTest(label):
                self.refused(self.build(mutate=lambda gh, cr, run=run: gh.actions.__setitem__(PASS_RUN, (0, run))))

    def test_pass_with_zero_or_failed_steps_or_wrong_job_is_refused(self):
        bad = {"zero steps": _job(PASS_JOB, PASS_RUN, steps=False),
               "failed step": _job(PASS_JOB, PASS_RUN, steps=[{"conclusion": "failure"}]),
               "only skipped steps": _job(PASS_JOB, PASS_RUN, steps=[{"conclusion": "skipped"}]),
               "wrong name": _job(PASS_JOB, PASS_RUN, name="other"),
               "not success": _job(PASS_JOB, PASS_RUN, conclusion="failure"),
               "wrong id": _job(PASS_JOB, PASS_RUN, id=61)}
        bad["failed step"]["steps"] = [{"conclusion": "failure"}]
        bad["only skipped steps"]["steps"] = [{"conclusion": "skipped"}]
        for label, job in bad.items():
            with self.subTest(label):
                self.refused(self.build(mutate=lambda gh, cr, job=job: gh.jobs.__setitem__(PASS_JOB, (0, job))))

    def test_api_errors_and_malformed_data_are_refused(self):
        for key in (SKIP_RUN, PASS_RUN, f"{SKIP_RUN}/jobs?per_page=100"):
            with self.subTest(key=key):
                self.refused(self.build(mutate=lambda gh, cr, key=key: gh.actions.__setitem__(key, (1, None))))
                self.refused(self.build(mutate=lambda gh, cr, key=key: gh.actions.__setitem__(key, (0, ["x"]))))
        for job in (SKIP_JOB, PASS_JOB):
            with self.subTest(job=job):
                self.refused(self.build(mutate=lambda gh, cr, job=job: gh.jobs.__setitem__(job, (1, None))))
                self.refused(self.build(mutate=lambda gh, cr, job=job: gh.jobs.__setitem__(job, (0, ["x"]))))
        self.refused(self.build(mutate=lambda gh, cr: setattr(gh, "runs", lambda n: {"total_count": 5, "check_runs": cr})))

    def test_skip_must_be_a_gated_pull_request_job(self):
        gate = _job("40", SKIP_RUN, name="changes")
        skipped = _job(SKIP_JOB, SKIP_RUN, conclusion="skipped", steps=False)
        listing = lambda *jobs: (0, {"total_count": len(jobs), "jobs": list(jobs)})
        key = f"{SKIP_RUN}/jobs?per_page=100"
        cases = [("skip job executed steps", "jobs", SKIP_JOB, (0, _job(SKIP_JOB, SKIP_RUN, conclusion="skipped"))),
                 ("skip job ran on a runner", "jobs", SKIP_JOB, (0, _job(SKIP_JOB, SKIP_RUN, conclusion="skipped", steps=False, runner_id=9))),
                 ("skip job is not skipped", "jobs", SKIP_JOB, (0, _job(SKIP_JOB, SKIP_RUN, conclusion="cancelled", steps=False))),
                 ("skip job of another head", "jobs", SKIP_JOB, (0, _job(SKIP_JOB, SKIP_RUN, conclusion="skipped", steps=False, head_sha=OTHER))),
                 ("skip run is push", "actions", SKIP_RUN, (0, _run(SKIP_RUN, "push"))),
                 ("skip run failed", "actions", SKIP_RUN, (0, _run(SKIP_RUN, "pull_request", conclusion="failure"))),
                 ("skip run from a fork", "actions", SKIP_RUN, (0, _run(SKIP_RUN, "pull_request", head_repository={"full_name": "evil/demo-repo"}))),
                 ("no gating sibling", "actions", key, listing(skipped)),
                 ("sibling failed", "actions", key, listing(_job("40", SKIP_RUN, name="changes", conclusion="failure"), skipped)),
                 ("sibling has zero steps", "actions", key, listing(_job("40", SKIP_RUN, name="changes", steps=False), skipped)),
                 ("sibling listing incomplete", "actions", key, (0, {"total_count": 3, "jobs": [gate, skipped]})),
                 ("skipped job absent from run", "actions", key, listing(gate, _job("41", SKIP_RUN, name="lint", conclusion="skipped", steps=False)))]
        for label, kind, k, val in cases:
            with self.subTest(label):
                def m(gh, cr, kind=kind, k=k, val=val):
                    (gh.jobs if kind == "jobs" else gh.actions)[k] = val
                self.refused(self.build(mutate=m))

    def test_detail_url_must_point_at_this_repository(self):
        for url in (f"https://github.com/evil/demo-repo/actions/runs/{SKIP_RUN}/job/{SKIP_JOB}", None, "https://example.com/x"):
            with self.subTest(url=url):
                gh = self.build()
                gh.pr["statusCheckRollup"][0]["detailsUrl"] = url
                self.refused(gh)
        gh = self.build()
        gh.pr["statusCheckRollup"][0] = {"__typename": "StatusContext", "context": "ci", "state": "SKIPPED"}
        code, rec = self.go(gh, dry=True)
        self.assertEqual(code, omr.EXIT_REFUSED, rec)

    def test_a_non_required_skip_is_unchanged_and_makes_no_proof_calls(self):
        gh = FakeGh(base_pr(statusCheckRollup=green() + [{"__typename": "CheckRun", "name": "publish", "status": "COMPLETED",
                                                           "conclusion": "SKIPPED"}]))
        code, rec = self.go(gh, dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertEqual(rec["checks"]["path_filtered_skips"], [])
        self.assertFalse([c for c in gh.calls if "/actions/" in c[-1]])

    def test_proof_reads_only_fixed_run_shapes(self):
        gh = self.build()
        self.go(gh, dry=True)
        paths = [c[1] for c in gh.calls if c[0] == "api" and "/actions/" in c[1]]
        self.assertTrue(paths)
        for path in ("repos/a/b/actions/runs/1/jobs?per_page=99", "repos/a/b/actions/runs/1/../x", "repos/a/b/actions/runs/x",
                     "repos/a/b/actions/runs/1/artifacts"):
            with self.assertRaises(RuntimeError):
                omr.check_argv(["api", path])
        self.assertEqual(omr.check_argv(["api", "repos/a/b/actions/runs/1"]), "run")
        self.assertEqual(omr.check_argv(["api", "repos/a/b/actions/runs/1/jobs?per_page=100"]), "run-jobs")


class SkippedEquivalent(Base):
    """FOUNDER-1227-FORNX516-B and -VARIANT: a required check whose only non-success entries are SKIPPED and proven path-filtered
    (never-started job of a green pull_request run at this head, gated by a sibling that really ran) may be covered by a fresh
    same-named local pass. A never-started, billing-annotated entry of the same workflow may sit beside it. Anything unproven refuses."""
    BILL_RUN, BILL_JOB = "7", "99"
    LOCAL = {"classification": "LOCAL_EQUIVALENT_PASS", "head": HEAD, "run_at": "2026-10-20T11:00:00Z",
             "checks": [{"name": "ci", "exit_code": 0, "tests": 12}]}

    def setUp(self):
        super().setUp()
        self.enable()

    def enable(self, **local_over):
        self.allow.write_text(json.dumps(allow_doc(local_equivalent_ci=True)))
        local = dict(self.LOCAL, **local_over)
        self.write_evidence(local_ci=local)

    def build(self, billing=False, verdict="FAILURE", mutate=None, **kw):
        url = lambda run, job: f"https://github.com/{REPO}/actions/runs/{run}/job/{job}"
        app = {"slug": "github-actions"}
        entries = [green()[1], {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SKIPPED",
                                "detailsUrl": url(SKIP_RUN, SKIP_JOB)}]
        cr = [{"id": int(SKIP_JOB), "name": "ci", "head_sha": HEAD, "app": app, "status": "completed", "conclusion": "skipped"}]
        if billing:
            entries.append({"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": verdict,
                            "detailsUrl": url(self.BILL_RUN, self.BILL_JOB)})
            cr.append({"id": int(self.BILL_JOB), "name": "ci", "head_sha": HEAD, "app": app, "status": "completed", "conclusion": "failure"})
        gh = FakeGh(base_pr(statusCheckRollup=entries, files=[{"path": "a.txt", "changeType": "MODIFIED"}]), **kw)
        gh.runs = lambda name: {"total_count": len(cr), "check_runs": cr if name == "ci" else []}
        gh.jobs = {SKIP_JOB: (0, _job(SKIP_JOB, SKIP_RUN, conclusion="skipped", steps=False)),
                   self.BILL_JOB: never_ran(run_id=int(self.BILL_RUN))}
        gate = _job("40", SKIP_RUN, name="changes")
        gh.actions = {SKIP_RUN: (0, _run(SKIP_RUN, "pull_request")),
                      self.BILL_RUN: (0, _run(self.BILL_RUN, "push", conclusion="failure")),
                      f"{SKIP_RUN}/jobs?per_page=100": (0, {"total_count": 2, "jobs": [
                          gate, _job(SKIP_JOB, SKIP_RUN, conclusion="skipped", steps=False)]})}
        if mutate:
            mutate(gh, cr)
        return gh

    def refused(self, gh):
        code, rec = self.go(gh, dry=True)
        self.assertEqual(code, omr.EXIT_REFUSED, rec)
        self.assertEqual(gh.merges(), [])
        self.assertTrue(any(r.startswith("check ci is") for r in rec["reasons"]), rec["reasons"])

    def jobs_of_run(self, gh, jobs):
        gh.actions[f"{SKIP_RUN}/jobs?per_page=100"] = (0, {"total_count": len(jobs), "jobs": jobs})

    def test_a_path_proven_skip_plus_a_same_named_local_pass_is_accepted_without_billing_and_never_ci_pass(self):
        code, rec = self.go(self.build(), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertEqual((rec["checks"]["skipped_path_equivalents"], rec["checks"]["skipped_billing_equivalents"]), (["ci"], []))
        self.assertEqual(rec["checks"]["ci_class"], "CI_UNAVAILABLE_EXTERNAL")

    def test_a_billing_blocked_entry_beside_the_proven_skip_is_accepted_and_reported_as_billing(self):
        code, rec = self.go(self.build(billing=True), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertEqual((rec["checks"]["skipped_path_equivalents"], rec["checks"]["skipped_billing_equivalents"]), ([], ["ci"]))

    def test_a_real_merge_runs_once_and_the_pending_audit_record_names_the_equivalent(self):
        gh = self.build()
        code, rec = self.go(gh)
        self.assertEqual((code, rec["outcome"], len(gh.merges())), (omr.EXIT_OK, "MERGED", 1), rec)
        self.assertEqual(self.records()[0]["checks"]["skipped_path_equivalents"], ["ci"])

    def test_a_beside_entry_that_is_not_a_proven_billing_block_refuses(self):
        self.refused(self.build(billing=True, mutate=lambda gh, cr: gh.annotations.__setitem__(self.BILL_JOB, ["The job was not started for another reason"])))
        self.refused(self.build(billing=True, mutate=lambda gh, cr: gh.annotations.__setitem__(self.BILL_JOB, [])))
        def sibling(gh, cr):
            gh.annotations[self.BILL_JOB] = ['The strategy configuration was canceled because "other" failed']
        self.refused(self.build(billing=True, verdict="CANCELLED", mutate=sibling))                  # a cancelled sibling, not billing
        self.refused(self.build(billing=True, mutate=lambda gh, cr: gh.jobs.__setitem__(self.BILL_JOB, never_ran(run_id=7, steps=[{"name": "run"}]))))
        self.refused(self.build(billing=True, mutate=lambda gh, cr: gh.jobs.__setitem__(self.BILL_JOB, never_ran(run_id=7, runner_id=17))))
        self.refused(self.build(billing=True, verdict="TIMED_OUT"))
        self.refused(self.build(billing=True, verdict="ACTION_REQUIRED"))
        self.refused(self.build(billing=True, mutate=lambda gh, cr: gh.actions.__setitem__(self.BILL_RUN, (0, _run(self.BILL_RUN, "push", conclusion="failure", workflow_id=78)))))
        self.refused(self.build(billing=True, mutate=lambda gh, cr: gh.actions.__setitem__(self.BILL_RUN, (0, _run(self.BILL_RUN, "push", conclusion="failure", path=".github/workflows/other.yml")))))
        self.refused(self.build(billing=True, mutate=lambda gh, cr: gh.jobs.__setitem__(self.BILL_JOB, never_ran(run_id=7, head_sha=OTHER))))

    def test_a_skip_that_is_not_proven_path_filtered_refuses(self):
        run = _run(SKIP_RUN, "pull_request")
        gate = _job("40", SKIP_RUN, name="changes")
        skipped = lambda **o: _job(SKIP_JOB, SKIP_RUN, conclusion="skipped", steps=False, **o)
        cases = {
            "another reason: the job has steps": lambda gh, cr: gh.jobs.__setitem__(SKIP_JOB, (0, _job(SKIP_JOB, SKIP_RUN, conclusion="skipped", steps=True))),
            "another reason: a runner ran it": lambda gh, cr: gh.jobs.__setitem__(SKIP_JOB, (0, skipped(runner_id=9, runner_name="GitHub Actions 9"))),
            "the job concluded success": lambda gh, cr: gh.jobs.__setitem__(SKIP_JOB, (0, _job(SKIP_JOB, SKIP_RUN, conclusion="success", steps=False))),
            "cancelled sibling": lambda gh, cr: self.jobs_of_run(gh, [_job("40", SKIP_RUN, name="changes", conclusion="cancelled"), skipped()]),
            "failed sibling": lambda gh, cr: self.jobs_of_run(gh, [_job("40", SKIP_RUN, name="changes", conclusion="failure"), skipped()]),
            "sibling that did not execute": lambda gh, cr: self.jobs_of_run(gh, [_job("40", SKIP_RUN, name="changes", conclusion="success", steps=False), skipped()]),
            "no sibling at all": lambda gh, cr: self.jobs_of_run(gh, [skipped()]),
            "the run is not green": lambda gh, cr: gh.actions.__setitem__(SKIP_RUN, (0, _run(SKIP_RUN, "pull_request", conclusion="failure"))),
            "the run is not a pull_request run": lambda gh, cr: gh.actions.__setitem__(SKIP_RUN, (0, _run(SKIP_RUN, "push"))),
            "a fork run": lambda gh, cr: gh.actions.__setitem__(SKIP_RUN, (0, _run(SKIP_RUN, "pull_request", head_repository={"full_name": "evil/fork"}))),
            "a different job name": lambda gh, cr: gh.jobs.__setitem__(SKIP_JOB, (0, skipped(name="other"))),
            "SHA drift on the skipped job": lambda gh, cr: gh.jobs.__setitem__(SKIP_JOB, (0, skipped(head_sha=OTHER))),
            "SHA drift on the run": lambda gh, cr: gh.actions.__setitem__(SKIP_RUN, (0, _run(SKIP_RUN, "pull_request", head_sha=OTHER))),
            "an unknown source: not the Actions app": lambda gh, cr: cr[0].__setitem__("app", {"slug": "some-integration"}),
        }
        for label, mutate in cases.items():
            with self.subTest(label):
                self.refused(self.build(mutate=mutate))

    def test_skips_of_two_different_workflows_refuse(self):
        def second(gh, cr):
            extra = dict(gh.pr["statusCheckRollup"][1], detailsUrl=f"https://github.com/{REPO}/actions/runs/8/job/51")
            gh.pr = dict(gh.pr, statusCheckRollup=gh.pr["statusCheckRollup"] + [extra])
            cr.append({"id": 51, "name": "ci", "head_sha": HEAD, "app": {"slug": "github-actions"}, "status": "completed", "conclusion": "skipped"})
            gh.jobs["51"] = (0, _job("51", "8", conclusion="skipped", steps=False))
            gh.actions["8"] = (0, _run("8", "pull_request", workflow_id=78))
            gh.actions["8/jobs?per_page=100"] = (0, {"total_count": 2, "jobs": [_job("41", "8", name="changes"), _job("51", "8", conclusion="skipped", steps=False)]})
        self.refused(self.build(mutate=second))

    def test_missing_other_named_failing_or_stale_local_evidence_refuses(self):
        self.write_evidence()                                                    # no local_ci block at all
        self.refused(self.build())
        self.enable(checks=[{"name": "other", "exit_code": 0, "tests": 1}])      # not the same job name
        self.refused(self.build())
        for over in (dict(checks=[{"name": "ci", "exit_code": 1, "tests": 1}]), dict(classification="LOCAL_EQUIVALENT_FAIL"),
                     dict(head=OTHER), dict(run_at="2026-10-01T00:00:00Z")):   # failing, not a pass, another head, stale
            with self.subTest(over=over):
                self.enable(**over)
                code, rec = self.go(self.build(), dry=True)
                self.assertEqual(code, omr.EXIT_REFUSED, rec)

    def test_the_route_is_off_unless_the_repository_enrolled_local_equivalent_ci(self):
        self.allow.write_text(json.dumps(allow_doc()))
        self.refused(self.build())

    def test_required_local_checks_never_cover_a_skip_for_another_name(self):
        self.allow.write_text(json.dumps(allow_doc(local_equivalent_ci=True, required_local_checks=["other"])))
        self.write_evidence(local_ci=dict(self.LOCAL, checks=[{"name": "other", "exit_code": 0, "tests": 1}]))
        self.refused(self.build())

    def test_holds_and_other_blockers_still_refuse(self):
        for over, needle in ((dict(isDraft=True), "PR is a draft"), (dict(mergeable="CONFLICTING"), "mergeable is CONFLICTING"),
                             (dict(mergeStateStatus="BLOCKED"), "mergeStateStatus is BLOCKED")):
            with self.subTest(needle):
                gh = self.build()
                gh.pr = dict(gh.pr, **over)
                code, rec = self.go(gh, dry=True)
                self.assertEqual(code, omr.EXIT_REFUSED, rec)
                self.assertIn(needle, " | ".join(rec["reasons"]))
        for verdict in ("FAILURE", "CANCELLED", "TIMED_OUT", "NEUTRAL"):
            with self.subTest(verdict):
                other = {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": verdict}
                gh = self.build()
                gh.pr = dict(gh.pr, statusCheckRollup=gh.pr["statusCheckRollup"] + [other])
                code, rec = self.go(gh, dry=True)
                self.assertEqual(code, omr.EXIT_REFUSED, rec)                    # any other non-passing check

    def test_a_failing_check_run_of_the_name_that_the_rollup_does_not_list_refuses(self):
        def hidden(gh, cr):
            cr.append({"id": 70, "name": "ci", "head_sha": HEAD, "app": {"slug": "github-actions"}, "status": "completed", "conclusion": "failure"})
        self.refused(self.build(mutate=hidden))
        def running(gh, cr):
            cr.append({"id": 71, "name": "ci", "head_sha": HEAD, "app": {"slug": "github-actions"}, "status": "in_progress", "conclusion": None})
        self.refused(self.build(mutate=running))

    def test_a_pr_that_changes_a_workflow_or_has_an_unknown_file_list_is_never_covered(self):
        mod = lambda path: {"path": path, "changeType": "MODIFIED"}
        cases = (("workflow", [mod(".github/workflows/ci.yml")]), ("composite action", [mod(".github/actions/x/action.yml")]),
                 ("other .github file", [mod(".github/changes-filter.yml")]), ("action outside .github", [mod("tools/setup/action.yaml")]),
                 ("action file at the root", [mod("action.yml")]), ("truncated", [mod(f"f{i}.txt") for i in range(100)]),
                 ("renamed out of .github", [{"path": "docs/ci.yml", "changeType": "RENAMED"}]),
                 ("copied", [{"path": "docs/ci.yml", "changeType": "COPIED"}]),
                 ("no change type", [{"path": "docs/readme.md"}]), ("unknown change type", [{"path": "docs/readme.md", "changeType": "MOVED"}]),
                 ("malformed", [{"nope": 1}]), ("missing", None))
        for label, files in cases:
            with self.subTest(label):
                gh = self.build()
                gh.pr = dict(gh.pr, files=files)
                if files is None:
                    gh.pr.pop("files")
                code, rec = self.go(gh, dry=True)
                self.assertEqual(code, omr.EXIT_REFUSED, rec)
        for change in ("ADDED", "MODIFIED", "DELETED", "CHANGED"):
            with self.subTest(change):
                gh = self.build()
                gh.pr = dict(gh.pr, files=[{"path": "docs/readme.md", "changeType": change}, mod("src/lib.rs")])
                code, rec = self.go(gh, dry=True)
                self.assertEqual(code, omr.EXIT_OK, rec)

    def test_an_owner_mapped_hosted_job_is_never_covered_by_a_same_name_pass(self):
        class NoCalls:
            def call(self, argv):
                raise AssertionError(f"a mapped hosted job must stop before any API call: {argv}")
        cfg = {"required_checks": ["ci"], "local_equivalent_ci": True, "hosted_equivalents": {"ci": {"checks": ["x"], "platform": "linux"}}}
        facts = {"files": [], "statusCheckRollup": [{"__typename": "CheckRun", "name": "ci", "conclusion": "SKIPPED", "status": "COMPLETED",
                                                     "detailsUrl": f"https://github.com/{REPO}/actions/runs/5/job/50"}]}
        self.assertEqual(omr.skipped_equivalents(NoCalls(), REPO, facts, HEAD, cfg, {"ci": 1}), (frozenset(), frozenset()))

    def test_a_hosted_job_for_another_platform_is_not_covered_before_any_api_call(self):
        class NoCalls:
            def call(self, argv):
                raise AssertionError(f"an OS-label mismatch must stop before any API call: {argv}")
        cfg = {"required_checks": ["ci-windows"], "local_equivalent_ci": True}
        facts = {"files": [{"path": "a.txt", "changeType": "MODIFIED"}],
                 "statusCheckRollup": [{"__typename": "CheckRun", "name": "ci-windows", "conclusion": "SKIPPED", "status": "COMPLETED",
                                        "detailsUrl": f"https://github.com/{REPO}/actions/runs/5/job/50"}]}
        self.assertEqual(omr.skipped_equivalents(NoCalls(), REPO, facts, HEAD, cfg, {"ci-windows": 1}), (frozenset(), frozenset()))

    def test_a_name_without_a_skipped_entry_is_never_covered_and_makes_no_api_call(self):
        class NoCalls:
            def call(self, argv):
                raise AssertionError(f"no skipped entry, no proof call: {argv}")
        cfg = {"required_checks": ["ci"], "local_equivalent_ci": True}
        for verdict in ("SUCCESS", "FAILURE"):
            facts = {"files": [{"path": "a.txt", "changeType": "MODIFIED"}],
                     "statusCheckRollup": [{"__typename": "CheckRun", "name": "ci", "conclusion": verdict, "status": "COMPLETED",
                                            "detailsUrl": f"https://github.com/{REPO}/actions/runs/5/job/50"}]}
            with self.subTest(verdict):
                self.assertEqual(omr.skipped_equivalents(NoCalls(), REPO, facts, HEAD, cfg, {"ci": 1}), (frozenset(), frozenset()))

    def test_a_proof_that_breaks_between_the_two_reads_refuses(self):
        gh = self.build()

        def break_proof(n):
            if n >= 2:   # the first read passed; the second finds the skipped job executed after all
                gh.jobs[SKIP_JOB] = (0, _job(SKIP_JOB, SKIP_RUN, conclusion="skipped", steps=True))
        gh.on_fetch = break_proof
        code, rec = self.go(gh, dry=True)
        self.assertEqual(code, omr.EXIT_REFUSED, rec)
        self.assertEqual(gh.merges(), [])


class RequiredLocalChecks(Base):
    """Per-repo required_local_checks: the runner refuses unless evidence local_ci passed every named check at this head."""

    NAMES = ["ruff-security", "pip-audit-runtime"]

    def local(self, **over):
        lc = {"classification": "LOCAL_EQUIVALENT_PASS", "head": HEAD, "run_at": "2026-10-20T11:00:00Z",
              "checks": [{"name": n, "exit_code": 0, "tests": 0} for n in self.NAMES]}
        lc.update(over)
        return lc

    def setUp(self):
        super().setUp()
        self.allow.write_text(json.dumps(allow_doc(required_local_checks=self.NAMES)))

    def test_passes_when_every_required_check_passed_at_this_head(self):
        self.write_evidence(local_ci=self.local())
        code, rec = self.go(FakeGh(), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)

    def test_absent_local_ci_refuses(self):
        self.write_evidence()
        self.assertRefused(FakeGh(), "no local_ci block")

    def test_missing_required_name_refuses(self):
        self.write_evidence(local_ci=self.local(checks=[{"name": "ruff-security", "exit_code": 0, "tests": 0}]))
        self.assertRefused(FakeGh(), "pip-audit-runtime")

    def test_nonzero_exit_refuses(self):
        checks = [{"name": "ruff-security", "exit_code": 0, "tests": 0}, {"name": "pip-audit-runtime", "exit_code": 1, "tests": 0}]
        self.write_evidence(local_ci=self.local(checks=checks))
        self.assertRefused(FakeGh(), "did not pass")

    def test_local_ci_head_mismatch_refuses(self):
        self.write_evidence(local_ci=self.local(head=OTHER))
        self.assertRefused(FakeGh(), "local_ci head")

    def test_evidence_for_another_pr_or_head_refuses(self):
        self.write_evidence(local_ci=self.local(), pr=8)
        self.assertRefused(FakeGh(), "evidence pr")
        self.write_evidence(local_ci=self.local(), head=OTHER)
        self.assertRefused(FakeGh(), "evidence head")
        self.write_evidence(local_ci=self.local(), repo="x/y")
        self.assertRefused(FakeGh(), "evidence repo")

    def test_empty_list_means_no_requirement(self):
        self.allow.write_text(json.dumps(allow_doc(required_local_checks=[])))
        self.write_evidence()
        code, rec = self.go(FakeGh(), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)

    def test_non_integer_exit_codes_refuse(self):
        for bad in ("0", True, None):
            with self.subTest(exit_code=bad):
                checks = [{"name": n, "exit_code": bad, "tests": 0} for n in self.NAMES]
                self.write_evidence(local_ci=self.local(checks=checks))
                self.assertRefused(FakeGh(), "local_ci check entry is malformed")

    def test_near_miss_names_refuse(self):
        for alt in ("Ruff-Security", "ruff-security ", " ruff-security"):
            with self.subTest(name=alt):
                checks = [{"name": alt, "exit_code": 0, "tests": 0}, {"name": "pip-audit-runtime", "exit_code": 0, "tests": 0}]
                self.write_evidence(local_ci=self.local(checks=checks))
                self.assertRefused(FakeGh(), "ruff-security")

    def test_invalid_config_values_refuse(self):
        for bad in ("ruff", [""], [" a"], [1], ["a", "a"]):
            with self.subTest(bad=bad):
                self.allow.write_text(json.dumps(allow_doc(required_local_checks=bad)))
                self.write_evidence(local_ci=self.local())
                self.assertRefused(FakeGh(), "allowlist config")


class EmptyRequiredChecks(Base):
    """required_checks may be [] only when required_local_checks is non-empty (the local gate replaces the hosted one).
    Everything else the hosted gate still does must keep working for the checks that are present."""

    NAMES = ["ruff", "pytest"]

    def local(self, **over):
        lc = {"classification": "LOCAL_EQUIVALENT_PASS", "head": HEAD, "run_at": "2026-10-20T11:00:00Z",
              "checks": [{"name": n, "exit_code": 0, "tests": 0} for n in self.NAMES]}
        lc.update(over)
        return lc

    def setUp(self):
        super().setUp()
        self.allow.write_text(json.dumps(allow_doc(required_checks=[], required_local_checks=self.NAMES)))
        self.write_evidence(local_ci=self.local())

    def cfg(self, **kw):
        self.allow.write_text(json.dumps(allow_doc(**kw)))

    def test_accepted_and_merges_once_with_passing_local_ci(self):
        gh = FakeGh(base_pr(statusCheckRollup=[]))
        code, rec = self.go(gh)
        self.assertEqual((code, rec["outcome"]), (omr.EXIT_OK, "MERGED"), rec)
        self.assertEqual(len(gh.merges()), 1)

    def test_empty_required_checks_needs_a_non_empty_local_list(self):
        for kw in (dict(required_checks=[]), dict(required_checks=[], required_local_checks=[]),
                   dict(required_checks=[], required_local_checks="ruff"), dict(required_local_checks=self.NAMES, required_checks="x"),
                   dict(required_checks=[], required_local_checks=[""])):
            with self.subTest(kw=kw):
                self.cfg(**kw)
                self.assertRefused(FakeGh(base_pr(statusCheckRollup=[])), "allowlist config")

    def test_required_checks_key_missing_is_refused(self):
        doc = allow_doc(required_local_checks=self.NAMES)
        del doc["repos"][REPO]["required_checks"]
        self.allow.write_text(json.dumps(doc))
        self.assertRefused(FakeGh(base_pr(statusCheckRollup=[])), "allowlist config")

    def test_empty_required_checks_needs_server_side_protection(self):
        self.cfg(required_checks=[], required_local_checks=self.NAMES, require_server_side_protection=False)
        self.assertRefused(FakeGh(base_pr(statusCheckRollup=[])), "allowlist config")
        self.cfg(required_checks=[], required_local_checks=self.NAMES, require_server_side_protection=True)
        code, rec = self.go(FakeGh(base_pr(statusCheckRollup=[])), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)

    def test_reviewers_stay_required(self):
        doc = allow_doc(required_checks=[], required_local_checks=self.NAMES, reviewers=[])
        self.allow.write_text(json.dumps(doc))
        self.assertRefused(FakeGh(base_pr(statusCheckRollup=[])), "allowlist config")

    def test_local_gate_is_enforced_instead_of_the_hosted_one(self):
        gh = lambda: FakeGh(base_pr(statusCheckRollup=[]))
        self.write_evidence()
        self.assertRefused(gh(), "no local_ci block")
        self.write_evidence(local_ci=self.local(checks=[{"name": "ruff", "exit_code": 0, "tests": 0}]))
        self.assertRefused(gh(), "pytest")
        self.write_evidence(local_ci=self.local(checks=[{"name": "ruff", "exit_code": 0, "tests": 0},
                                                        {"name": "pytest", "exit_code": 2, "tests": 0}]))
        self.assertRefused(gh(), "did not pass")
        self.write_evidence(local_ci=self.local(head=OTHER))
        self.assertRefused(gh(), "local_ci head")

    def test_non_required_hosted_checks_still_block_when_not_green(self):
        for verdict in ("FAILURE", "PENDING", "IN_PROGRESS", "CANCELLED"):
            with self.subTest(verdict=verdict):
                roll = [{"__typename": "CheckRun", "name": "extra", "status": "COMPLETED", "conclusion": verdict}]
                self.assertRefused(FakeGh(base_pr(statusCheckRollup=roll)), "check extra is")

    def test_non_required_skipped_hosted_check_is_tolerated_as_before(self):
        roll = [{"__typename": "CheckRun", "name": "release", "status": "COMPLETED", "conclusion": "SKIPPED"}]
        code, rec = self.go(FakeGh(base_pr(statusCheckRollup=roll)), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)

    def test_merge_state_status_is_unchanged(self):
        for mss in ("BLOCKED", "BEHIND", "UNSTABLE", "DIRTY"):
            with self.subTest(mss=mss):
                self.assertRefused(FakeGh(base_pr(statusCheckRollup=[], mergeStateStatus=mss)), "mergeStateStatus")

    def test_server_side_protection_is_still_required(self):
        self.assertRefused(FakeGh(base_pr(statusCheckRollup=[]), rules=[]), "server-side")

    def test_name_collision_does_not_let_local_evidence_override_an_executed_hosted_failure(self):
        self.cfg(required_checks=[], required_local_checks=["ci"])
        self.write_evidence(local_ci=self.local(checks=[{"name": "ci", "exit_code": 0, "tests": 1}]))
        roll = [{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "FAILURE",
                 "detailsUrl": f"https://github.com/{REPO}/actions/runs/5/job/{JOB_ID}"}]
        self.assertRefused(FakeGh(base_pr(statusCheckRollup=roll), jobs={JOB_ID: never_ran(steps=[{"name": "t"}])}), "check ci is FAILURE")


class LocalEquivalentCi(Base):
    """Founder LOCAL_EQUIVALENT_CI exception: only for required checks GitHub reports as never started, covered
    by pinned local evidence. An executed failure (CI_FAILED) is never bypassed."""

    LOCAL = {"classification": "LOCAL_EQUIVALENT_PASS", "head": HEAD, "run_at": "2026-10-20T11:00:00Z",
             "checks": [{"name": "ci", "exit_code": 0, "tests": 12}]}

    def setUp(self):
        super().setUp()
        self.enable()

    def enable(self, on=True, **local_over):
        self.allow.write_text(json.dumps(allow_doc(local_equivalent_ci=on)))
        local = dict(self.LOCAL, **local_over)
        for k in [k for k, v in local.items() if v is DROP]:
            del local[k]
        self.write_evidence(local_ci=local)

    def gh(self, rollup=None, job=None, **kw):
        return FakeGh(base_pr(statusCheckRollup=rollup if rollup is not None else unavailable()),
                      jobs={JOB_ID: job or never_ran()}, **kw)

    def test_never_started_job_with_local_evidence_is_approved_and_not_labelled_ci_pass(self):
        gh = self.gh()
        code, rec = self.go(gh, dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertEqual(rec["checks"]["ci_class"], "CI_UNAVAILABLE_EXTERNAL")
        self.assertEqual(rec["checks"]["local_equivalent"], ["ci"])

    def test_green_ci_stays_ci_pass(self):
        code, rec = self.go(FakeGh(), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertEqual((rec["checks"]["ci_class"], rec["checks"]["local_equivalent"]), ("CI_PASS", []))

    def test_real_merge_runs_once_and_audit_records_the_exception(self):
        gh = self.gh()
        code, rec = self.go(gh)
        self.assertEqual((code, rec["outcome"]), (omr.EXIT_OK, "MERGED"), rec)
        self.assertEqual(len(gh.merges()), 1)
        self.assertEqual(self.records()[0]["checks"]["ci_class"], "CI_UNAVAILABLE_EXTERNAL")  # the PENDING record

    def test_disabled_in_allowlist_refuses(self):
        self.enable(on=False)
        self.assertRefused(self.gh(), "check ci is FAILURE")

    def test_no_local_ci_block_refuses(self):
        self.write_evidence()
        self.assertRefused(self.gh(), "check ci is FAILURE")

    def test_executed_failure_is_never_exempted(self):
        for job in (never_ran(steps=[{"name": "run tests"}]), never_ran(runner_id=17), never_ran(runner_name="GitHub Actions 3"),
                    never_ran(head_sha=OTHER), never_ran(name="other"), never_ran(status="in_progress"),
                    (0, {"name": "ci"})):
            with self.subTest(job=job):
                self.assertRefused(self.gh(job=job), "check ci is FAILURE")

    def test_a_skipped_non_required_check_does_not_block_but_nothing_else_is_relaxed(self):
        def entry(name, conclusion):
            return {"__typename": "CheckRun", "name": name, "status": "COMPLETED", "conclusion": conclusion}
        ok = [entry("ci", "SUCCESS")]
        counts, bad = omr.summarize_checks(ok + [entry("publish GitHub Release", "SKIPPED"), entry("attest provenance (x)", "SKIPPED")], ["ci"])
        self.assertEqual(bad, [])
        self.assertEqual((counts["skipped_ignored"], counts["success"], counts["total"]), (2, 1, 3))   # the omission is visible
        for verdict in ("FAILURE", "CANCELLED", "TIMED_OUT", "NEUTRAL", "ACTION_REQUIRED", "STARTUP_FAILURE"):
            with self.subTest(verdict=verdict):
                self.assertTrue(omr.summarize_checks(ok + [entry("other", verdict)], ["ci"])[1])
        pending = {"__typename": "CheckRun", "name": "other", "status": "IN_PROGRESS"}
        self.assertTrue(omr.summarize_checks(ok + [pending], ["ci"])[1])
        # a required check that skipped, or is missing, still blocks
        self.assertTrue(omr.summarize_checks([entry("ci", "SKIPPED")], ["ci"])[1])
        self.assertTrue(omr.summarize_checks([entry("lint", "SKIPPED")], ["ci"])[1])
        # one skipped entry and one failed entry of the same non-required name: the failure blocks
        self.assertTrue(omr.summarize_checks(ok + [entry("x", "SKIPPED"), entry("x", "FAILURE")], ["ci"])[1])

    def test_only_not_started_verdicts_qualify(self):
        for verdict in ("TIMED_OUT", "SKIPPED", "NEUTRAL", "ACTION_REQUIRED", "IN_PROGRESS", "QUEUED"):
            with self.subTest(verdict=verdict):
                self.assertRefused(self.gh(rollup=unavailable(verdict)), f"check ci is {verdict}")
        for verdict in ("FAILURE", "STARTUP_FAILURE", "CANCELLED"):
            with self.subTest(verdict=verdict):
                code, rec = self.go(self.gh(rollup=unavailable(verdict)), dry=True)
                self.assertEqual(code, omr.EXIT_OK, rec)

    def test_details_url_must_be_a_job_of_this_repo(self):
        for url in (None, "", "https://github.com/other/repo/actions/runs/5/job/99",
                    f"https://github.com/{REPO}/actions/runs/5", f"https://evil.example/{REPO}/actions/runs/5/job/99",
                    f"https://github.com/{REPO}/actions/runs/5/job/99/../1", f"https://github.com/{REPO}/actions/runs/5/job/99?x=1"):
            with self.subTest(url=url):
                roll = unavailable(url="" if url is None else url)
                if url is None:
                    del roll[0]["detailsUrl"]
                self.assertRefused(self.gh(rollup=roll, job=never_ran()), "check ci is FAILURE")

    def test_a_non_actions_check_run_of_the_same_name_blocks_the_exemption(self):
        def run(slug, **over):
            r = {"name": "ci", "head_sha": HEAD, "app": {"slug": slug}}
            r.update(over)
            return r
        cases = {"integration": [run("github-actions"), run("evil-checks-app")], "only integration": [run("evil-checks-app")],
                 "other head": [run("github-actions", head_sha=OTHER)], "other name": [run("github-actions", name="x")],
                 "no app": [run("github-actions", app=None)], "empty": []}
        for label, runs in cases.items():
            with self.subTest(label):
                gh = self.gh()
                gh.runs = lambda name, runs=runs: {"total_count": len(runs), "check_runs": runs}
                self.assertRefused(gh, "check ci is FAILURE")
        gh = self.gh()
        gh.runs = lambda name: {"total_count": 150, "check_runs": [run("github-actions")]}  # truncated listing
        self.assertRefused(gh, "check ci is FAILURE")

    def test_second_evaluation_cannot_change_the_ci_class_unnoticed(self):
        gh = FakeGh(base_pr(), jobs={JOB_ID: never_ran()})
        gh.later = base_pr(statusCheckRollup=unavailable())  # green on the first pass, unavailable from the third read on
        code, rec = self.go(gh)
        self.assertEqual(code, omr.EXIT_REFUSED, rec)
        self.assertIn("changed before execution", " | ".join(rec["reasons"]))
        self.assertEqual(gh.merges(), [])

    def test_status_context_is_never_exempted(self):
        roll = [{"__typename": "StatusContext", "context": "ci", "state": "FAILURE"}, unavailable()[1]]
        self.assertRefused(self.gh(rollup=roll), "check ci is FAILURE")

    def test_local_evidence_must_pass_at_this_head_and_be_fresh(self):
        cases = {"exit": dict(checks=[{"name": "ci", "exit_code": 1, "tests": 12}]),
                 "bool exit": dict(checks=[{"name": "ci", "exit_code": False, "tests": 1}]),
                 "head": dict(head=OTHER), "class": dict(classification="CI_PASS"),
                 "stale": dict(run_at="2026-10-01T00:00:00Z"), "future": dict(run_at="2026-10-21T00:00:00Z"),
                 "bad time": dict(run_at="yesterday"), "other check": dict(checks=[{"name": "lint", "exit_code": 0, "tests": 1}]),
                 "dup": dict(checks=[{"name": "ci", "exit_code": 0, "tests": 1}] * 2),
                 "empty": dict(checks=[]), "extra key": dict(note="x"), "missing key": dict(run_at=DROP),
                 "entry extra": dict(checks=[{"name": "ci", "exit_code": 0, "tests": 1, "x": 1}]),
                 "neg tests": dict(checks=[{"name": "ci", "exit_code": 0, "tests": -1}])}
        for label, over in cases.items():
            with self.subTest(label):
                self.enable(**over)
                code, rec = self.go(self.gh())
                self.assertNotEqual(code, omr.EXIT_OK, rec)
                self.assertTrue(code == omr.EXIT_REFUSED, rec)

    def test_missing_required_check_is_never_exempted(self):
        self.assertRefused(self.gh(rollup=[unavailable()[1]]), "required check ci is missing")

    def test_unrelated_or_unlisted_failures_still_block(self):
        roll = unavailable() + [{"__typename": "CheckRun", "name": "gitleaks", "status": "COMPLETED", "conclusion": "FAILURE",
                                 "detailsUrl": f"https://github.com/{REPO}/actions/runs/5/job/98"}]
        self.assertRefused(self.gh(rollup=roll, job=never_ran()), "check gitleaks is FAILURE")

    def test_one_executed_duplicate_of_the_check_blocks_the_whole_check(self):
        roll = unavailable() + [{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "FAILURE",
                                 "detailsUrl": f"https://github.com/{REPO}/actions/runs/6/job/98"}]
        gh = FakeGh(base_pr(statusCheckRollup=roll), jobs={JOB_ID: never_ran(), "98": never_ran(steps=[{"name": "t"}])})
        self.assertRefused(gh, "check ci is FAILURE")

    def test_job_read_failure_or_odd_shape_is_an_error_and_never_merges(self):
        for job in ((1, None), (0, ["x"])):
            with self.subTest(job=job):
                gh = self.gh(job=job)
                code, rec = self.go(gh)
                self.assertEqual(code, omr.EXIT_ERROR, rec)
                self.assertEqual(gh.merges(), [])

    def test_job_state_change_between_passes_refuses(self):
        state = {"n": 0}

        def flip():
            state["n"] += 1
            return never_ran() if state["n"] <= 1 else never_ran(steps=[{"name": "run tests"}])

        gh = self.gh(job=flip)
        code, rec = self.go(gh)
        self.assertEqual(code, omr.EXIT_REFUSED, rec)
        self.assertEqual(gh.merges(), [])

    def test_exception_does_not_relax_review_or_other_guards(self):
        self.write_evidence(local_ci=dict(self.LOCAL), verdict="FAIL")
        self.assertRefused(self.gh(), "verdict is not PASS")
        self.enable()
        self.assertRefused(FakeGh(base_pr(statusCheckRollup=unavailable(), isDraft=True), jobs={JOB_ID: never_ran()}), "draft")
        self.assertRefused(FakeGh(base_pr(statusCheckRollup=unavailable(), mergeStateStatus="BLOCKED"),
                                  jobs={JOB_ID: never_ran()}), "mergeStateStatus")

    def test_signed_evidence_covers_the_local_block(self):
        key = self.tmp_real / "k"
        key.write_bytes(b"k" * 40)
        key.chmod(0o600)
        doc = allow_doc(local_equivalent_ci=True, require_signed_evidence=True)
        doc["evidence_key_file"] = str(key)
        self.allow.write_text(json.dumps(doc))
        ev = json.loads(self.evidence.read_text())
        ev["hmac"] = omr.evidence_mac(b"k" * 40, ev)
        self.evidence.write_text(json.dumps(ev))
        code, rec = self.go(self.gh(), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)
        ev["local_ci"]["checks"][0]["tests"] = 13  # tampering after signing
        self.evidence.write_text(json.dumps(ev))
        self.assertRefused(self.gh(), "signature")

    def test_invalid_config_value_is_refused(self):
        self.allow.write_text(json.dumps(allow_doc(local_equivalent_ci="yes")))
        self.assertRefused(self.gh(), "allowlist config")

    def test_check_argv_job_shape(self):
        self.assertEqual(omr.check_argv(["api", f"repos/{REPO}/actions/jobs/99"]), "job")
        sha = "a" * 40
        self.assertEqual(omr.check_argv(["api", f"repos/{REPO}/commits/{sha}/check-runs?check_name=ci&per_page=100"]), "check-runs")
        for bad in (["api", f"repos/{REPO}/commits/{sha}/check-runs?check_name=ci&per_page=100&x=1"],
                    ["api", f"repos/{REPO}/commits/{sha}/check-runs?check_name=a b&per_page=100"],
                    ["api", f"repos/{REPO}/commits/main/check-runs?check_name=ci&per_page=100"]):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                omr.check_argv(bad)
        for bad in (["api", f"repos/{REPO}/actions/jobs/9x"], ["api", f"repos/{REPO}/actions/jobs/99/logs"],
                    ["api", "repos/../x/actions/jobs/99"], ["api", f"repos/{REPO}/actions/jobs/99", "-X", "POST"],
                    ["api", "-X", "POST", f"repos/{REPO}/actions/jobs/99"]):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                omr.check_argv(bad)


CIRC_UBU, CIRC_MAC, CIRC_SONAR = "test (ubuntu-latest)", "test (macos-latest)", "SonarCloud Code Analysis"


def circinus_rollup(ubuntu="FAILURE", macos="CANCELLED"):
    def run(name, verdict, job):
        return {"__typename": "CheckRun", "name": name, "status": "COMPLETED", "conclusion": verdict,
                "detailsUrl": f"https://github.com/{REPO}/actions/runs/5/job/{job}"}
    return [run(CIRC_UBU, ubuntu, "91"), run(CIRC_MAC, macos, "92"),
            {"__typename": "StatusContext", "context": CIRC_SONAR, "state": "SUCCESS"}]


class NonRequiredNeverStarted(Base):
    """Circinus shape: path-filtered matrix jobs cannot be allowlisted as required, never started (billing block),
    mergeStateStatus is UNSTABLE. Exempt them only on the same proof as a required check, nothing else."""

    LOCAL = {"classification": "LOCAL_EQUIVALENT_PASS", "head": HEAD, "run_at": "2026-10-20T11:00:00Z",
             "checks": [{"name": CIRC_UBU, "exit_code": 0, "tests": 5, "platform": "linux"},
                        {"name": CIRC_MAC, "exit_code": 0, "tests": 5, "platform": "darwin"}]}

    def setUp(self):
        super().setUp()
        self.allow.write_text(json.dumps(allow_doc(local_equivalent_ci=True, required_checks=[CIRC_SONAR])))
        self.write_evidence(local_ci=dict(self.LOCAL))

    def jobs(self):
        return {"91": never_ran(name=CIRC_UBU), "92": never_ran(name=CIRC_MAC, conclusion="cancelled")}

    def gh(self, rollup=None, mss="UNSTABLE", jobs=None, **kw):
        return FakeGh(base_pr(statusCheckRollup=rollup or circinus_rollup(), mergeStateStatus=mss),
                      jobs=jobs or self.jobs(), **kw)

    def test_circinus_shape_is_approved_and_recorded_as_unavailable(self):
        gh = self.gh()
        code, rec = self.go(gh)
        self.assertEqual((code, rec["outcome"]), (omr.EXIT_OK, "MERGED"), rec)
        self.assertEqual(rec["checks"]["ci_class"], "CI_UNAVAILABLE_EXTERNAL")
        self.assertEqual(rec["checks"]["local_equivalent"], [CIRC_MAC, CIRC_UBU])
        self.assertEqual(rec["checks"]["merge_state"], "UNSTABLE")

    def test_unstable_without_any_exemption_refuses(self):
        self.allow.write_text(json.dumps(allow_doc(local_equivalent_ci=False, required_checks=[CIRC_SONAR])))
        self.assertRefused(self.gh(), "mergeStateStatus is UNSTABLE")
        self.allow.write_text(json.dumps(allow_doc(local_equivalent_ci=True, required_checks=[CIRC_SONAR])))
        self.write_evidence()  # no local_ci block
        self.assertRefused(self.gh(), "mergeStateStatus is UNSTABLE")

    def test_unstable_with_all_green_rollup_is_not_accepted(self):
        roll = [dict(c, conclusion="SUCCESS") if c["__typename"] == "CheckRun" else c for c in circinus_rollup()]
        self.assertRefused(self.gh(rollup=roll), "mergeStateStatus is UNSTABLE")

    def test_other_merge_states_keep_their_refusal(self):
        for mss in ("BLOCKED", "DIRTY", "BEHIND", "UNKNOWN", "HAS_HOOKS", "DRAFT"):
            with self.subTest(mss=mss):
                self.assertRefused(self.gh(mss=mss), f"mergeStateStatus is {mss}")

    def test_job_not_listed_in_local_evidence_blocks(self):
        self.write_evidence(local_ci=dict(self.LOCAL, checks=[{"name": CIRC_UBU, "exit_code": 0, "tests": 5}]))
        self.assertRefused(self.gh(), f"check {CIRC_MAC} is CANCELLED")

    def test_executed_or_forged_job_blocks(self):
        for label, job in {"steps": never_ran(name=CIRC_UBU, steps=[{"name": "pytest"}]),
                           "runner": never_ran(name=CIRC_UBU, runner_id=4),
                           "other head": never_ran(name=CIRC_UBU, head_sha=OTHER),
                           "name swap": never_ran(name=CIRC_MAC)}.items():
            with self.subTest(label):
                jobs = self.jobs()
                jobs["91"] = job
                self.assertRefused(self.gh(jobs=jobs), f"check {CIRC_UBU} is FAILURE")

    def test_forged_billing_annotation_alone_is_not_enough(self):
        # The proof never reads annotations: a step-less failure for another reason is still judged by job facts
        # only, and a failing job that did run (steps present) is never exempted whatever its annotations say.
        jobs = self.jobs()
        jobs["91"] = (0, dict(never_ran(name=CIRC_UBU)[1], steps=[{"name": "x"}], annotations=["billing"]))
        self.assertRefused(self.gh(jobs=jobs), f"check {CIRC_UBU} is FAILURE")

    def test_non_actions_app_publishing_same_name_blocks(self):
        gh = self.gh()
        gh.runs = lambda name: {"total_count": 2, "check_runs": [
            {"name": name, "head_sha": HEAD, "app": {"slug": "github-actions"}},
            {"name": name, "head_sha": HEAD, "app": {"slug": "evil-checks-app"}}]}
        self.assertRefused(gh, "is FAILURE")

    def test_status_context_with_a_listed_name_is_never_exempted(self):
        roll = circinus_rollup()
        roll[0] = {"__typename": "StatusContext", "context": CIRC_UBU, "state": "FAILURE"}
        self.assertRefused(self.gh(rollup=roll), f"check {CIRC_UBU} is FAILURE")

    def test_pending_or_timed_out_or_executed_failure_blocks_even_when_others_exempt(self):
        for verdict in ("IN_PROGRESS", "QUEUED", "TIMED_OUT"):
            with self.subTest(verdict=verdict):
                self.assertRefused(self.gh(rollup=circinus_rollup(macos=verdict)), f"check {CIRC_MAC} is {verdict}")
        extra = circinus_rollup() + [{"__typename": "CheckRun", "name": "lint", "status": "COMPLETED",
                                      "conclusion": "FAILURE", "detailsUrl": f"https://github.com/{REPO}/actions/runs/5/job/93"}]
        self.assertRefused(self.gh(rollup=extra), "check lint is FAILURE")

    def test_required_check_must_still_be_present_and_green(self):
        roll = circinus_rollup()[:2]
        self.assertRefused(self.gh(rollup=roll), f"required check {CIRC_SONAR} is missing")
        roll = circinus_rollup()
        roll[2] = {"__typename": "StatusContext", "context": CIRC_SONAR, "state": "FAILURE"}
        self.assertRefused(self.gh(rollup=roll), f"check {CIRC_SONAR} is FAILURE")

    def test_required_name_reused_by_a_failing_check_gets_no_free_pass(self):
        # A same-named executed entry next to a never-started one blocks the whole name.
        roll = circinus_rollup() + [dict(circinus_rollup()[0], detailsUrl=f"https://github.com/{REPO}/actions/runs/6/job/94")]
        jobs = self.jobs()
        jobs["94"] = never_ran(name=CIRC_UBU, steps=[{"name": "t"}])
        self.assertRefused(self.gh(rollup=roll, jobs=jobs), f"check {CIRC_UBU} is FAILURE")

    def test_skipped_non_required_beside_billing_blocked_is_accepted_but_skipped_required_refuses(self):
        skipped = {"__typename": "CheckRun", "name": "release", "status": "COMPLETED", "conclusion": "SKIPPED"}
        code, rec = self.go(self.gh(rollup=circinus_rollup() + [skipped]), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertEqual(rec["checks"]["skipped_ignored"], 1)
        self.assertEqual(rec["checks"]["exempted_entries"], 2)
        self.assertEqual((rec["checks"]["local_equivalent_required"], rec["checks"]["local_equivalent_optional"]),
                         ([], [CIRC_MAC, CIRC_UBU]))
        roll = circinus_rollup()
        roll[2] = {"__typename": "CheckRun", "name": CIRC_SONAR, "status": "COMPLETED", "conclusion": "SKIPPED"}
        self.assertRefused(self.gh(rollup=roll), f"check {CIRC_SONAR} is SKIPPED")

    def test_exemption_changing_between_passes_refuses(self):
        state = {"n": 0}

        def flip():
            state["n"] += 1
            return never_ran(name=CIRC_UBU) if state["n"] <= 1 else never_ran(name=CIRC_UBU, steps=[{"name": "x"}])

        jobs = self.jobs()
        jobs["91"] = flip
        gh = self.gh(jobs=jobs)
        code, rec = self.go(gh)
        self.assertEqual(code, omr.EXIT_REFUSED, rec)
        self.assertEqual(gh.merges(), [])


class HostedEquivalents(Base):
    """SPE-259 option A: an owner-approved hosted_equivalents entry maps the exact hosted name `test (ubuntu-latest)` to local
    checks that really ran on Linux. It decides alone: macOS-only, unproven, stale, failed or incomplete evidence refuses."""

    LINUX = "linux-test"

    def lc(self, **over):
        checks = [{"name": "ruff", "exit_code": 0, "tests": 1, "platform": "darwin"},
                  {"name": self.LINUX, "exit_code": 0, "tests": 9, "platform": "linux"}]
        return dict({"classification": "LOCAL_EQUIVALENT_PASS", "head": HEAD, "run_at": "2026-10-20T11:00:00Z", "checks": checks}, **over)

    def policy(self, **over):
        cfg = dict(local_equivalent_ci=True, required_checks=[], required_local_checks=["ruff", self.LINUX],
                   hosted_equivalents={CIRC_UBU: {"checks": [self.LINUX], "platform": "linux"}})
        cfg.update(over)
        doc = allow_doc(**cfg)
        doc["evidence_key_file"] = self.key_file
        self.allow.write_text(json.dumps(doc))

    KEY = b"SYNTHETIC-TEST-KEY-0123456789abcdef-NOT-A-SECRET"

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(omr, "HOST_PLATFORM", "darwin")
        patch.start()
        self.addCleanup(patch.stop)
        keys = self.tmp_real / "keys"
        keys.mkdir(mode=0o700)
        self.key_file = str(keys / "evidence.key")
        pathlib.Path(self.key_file).write_bytes(self.KEY)
        os.chmod(self.key_file, 0o600)
        self.policy()
        self.write_evidence(local_ci=self.lc())

    def write_evidence(self, **over):
        super().write_evidence(**over)
        ev = json.loads(self.evidence.read_text())
        ev["hmac"] = omr.evidence_mac(self.KEY, ev)
        self.evidence.write_text(json.dumps(ev))

    def gh(self, verdict="FAILURE", jobs=None, **kw):
        row = {"__typename": "CheckRun", "name": CIRC_UBU, "status": "COMPLETED", "conclusion": verdict,
               "detailsUrl": f"https://github.com/{REPO}/actions/runs/5/job/91"}
        return FakeGh(base_pr(statusCheckRollup=[row], mergeStateStatus="UNSTABLE"),
                      jobs=jobs or {"91": never_ran(name=CIRC_UBU)}, **kw)

    def refused(self, needle="is FAILURE"):
        return self.assertRefused(self.gh(), f"check {CIRC_UBU} {needle}")

    def test_linux_evidence_covers_a_billing_blocked_ubuntu_job_without_reporting_hosted_pass(self):
        code, rec = self.go(self.gh())
        self.assertEqual((code, rec["outcome"]), (omr.EXIT_OK, "MERGED"), rec)
        self.assertEqual(rec["checks"]["ci_class"], "CI_UNAVAILABLE_EXTERNAL")
        self.assertEqual(rec["checks"]["local_equivalent"], [CIRC_UBU])
        self.assertEqual(rec["checks"]["success"], 0)

    def test_macos_only_evidence_never_covers_the_ubuntu_job(self):
        for label, platform in {"darwin": "darwin", "win32": "win32"}.items():
            with self.subTest(label):
                lc = self.lc()
                lc["checks"][1]["platform"] = platform
                self.write_evidence(local_ci=lc)
                self.refused()

    def test_evidence_without_a_recorded_platform_counts_as_the_host_platform(self):
        lc = self.lc()
        del lc["checks"][1]["platform"]
        self.write_evidence(local_ci=lc)
        self.refused()

    def test_the_mapped_check_must_be_present_passing_fresh_and_on_this_head(self):
        cases = {"missing": dict(self.lc(), checks=self.lc()["checks"][:1]),
                 "failed": dict(self.lc(), checks=[self.lc()["checks"][0], dict(self.lc()["checks"][1], exit_code=1)]),
                 "stale": self.lc(run_at="2026-10-18T11:00:00Z"), "wrong head": self.lc(head=OTHER),
                 "not equivalent": self.lc(classification="CI_PASS")}
        for label, lc in cases.items():
            with self.subTest(label):
                self.write_evidence(local_ci=lc)
                code, rec = self.go(self.gh())
                self.assertEqual(code, omr.EXIT_REFUSED, rec)

    def test_a_mapping_has_no_fallthrough_to_the_unmapped_routes(self):
        lc = self.lc()
        lc["checks"].append({"name": CIRC_UBU, "exit_code": 0, "tests": 1, "platform": "darwin"})
        self.policy(required_local_checks=["ruff", self.LINUX, CIRC_UBU])
        self.write_evidence(local_ci=dict(lc, checks=[c for c in lc["checks"] if c["name"] != self.LINUX]))
        code, rec = self.go(self.gh())
        self.assertEqual(code, omr.EXIT_REFUSED, rec)

    def test_hosted_evidence_must_still_prove_the_job_never_ran(self):
        self.assertRefused(self.gh(jobs={"91": never_ran(name=CIRC_UBU, steps=[{"name": "x"}])}), f"check {CIRC_UBU} is FAILURE")
        gh = self.gh()
        gh.annotations["91"] = ["The job was not started for some other reason"]
        self.assertRefused(gh, f"check {CIRC_UBU} is FAILURE")

    def test_an_executed_failure_is_never_exempted(self):
        row = {"__typename": "CheckRun", "name": CIRC_UBU, "status": "COMPLETED", "conclusion": "FAILURE",
               "detailsUrl": f"https://github.com/{REPO}/actions/runs/5/job/91"}
        gh = FakeGh(base_pr(statusCheckRollup=[row], mergeStateStatus="UNSTABLE"),
                    jobs={"91": never_ran(name=CIRC_UBU, steps=[{"name": "pytest", "conclusion": "failure"}])})
        self.assertRefused(gh, f"check {CIRC_UBU} is FAILURE")

    def test_an_unmapped_hosted_name_is_not_covered(self):
        self.policy(hosted_equivalents={})
        self.refused()
        self.policy(hosted_equivalents={"test (ubuntu-22.04)": {"checks": [self.LINUX], "platform": "linux"}})
        self.refused()

    def test_invalid_mappings_refuse_the_whole_allowlist_entry(self):
        bad = {"not a dict": [], "unknown key": {CIRC_UBU: {"checks": [self.LINUX], "platform": "linux", "x": 1}},
               "no checks": {CIRC_UBU: {"checks": [], "platform": "linux"}},
               "check not required locally": {CIRC_UBU: {"checks": ["other"], "platform": "linux"}},
               "duplicate check": {CIRC_UBU: {"checks": [self.LINUX, self.LINUX], "platform": "linux"}},
               "bad platform": {CIRC_UBU: {"checks": [self.LINUX], "platform": "ubuntu"}},
               "label contradicts platform": {CIRC_UBU: {"checks": [self.LINUX], "platform": "darwin"}},
               "padded name": {" " + CIRC_UBU: {"checks": [self.LINUX], "platform": "linux"}}}
        for label, eq in bad.items():
            with self.subTest(label):
                self.policy(hosted_equivalents=eq)
                code, rec = self.go(self.gh())
                self.assertEqual(code, omr.EXIT_REFUSED, rec)
                self.assertIn("allowlist config for repo is invalid", " | ".join(rec["reasons"]))

    def test_a_mapping_needs_signed_evidence_and_unsigned_evidence_is_refused(self):
        self.policy(require_signed_evidence=False)
        code, rec = self.go(self.gh())
        self.assertEqual(code, omr.EXIT_REFUSED, rec)
        self.assertIn("allowlist config for repo is invalid", " | ".join(rec["reasons"]))
        self.policy()
        ev = json.loads(self.evidence.read_text())
        ev["local_ci"]["checks"][1]["platform"] = "linux"
        ev["local_ci"]["checks"][0]["platform"] = "linux"   # tampering after signing
        self.evidence.write_text(json.dumps(ev))
        code, rec = self.go(self.gh())
        self.assertEqual(code, omr.EXIT_REFUSED, rec)
        self.assertIn("signature", " | ".join(rec["reasons"]))

    # SPE-259: CPU architecture. GitHub's ubuntu-latest is x86_64, so an aarch64 container must never stand in for it.
    def arch_policy(self, arch="x86_64", name=CIRC_UBU):
        self.policy(hosted_equivalents={name: {"checks": [self.LINUX], "platform": "linux", **({"arch": arch} if arch else {})}})

    def arch_lc(self, arch="x86_64", platform="linux"):
        lc = self.lc()
        for k, v in (("arch", arch), ("platform", platform)):
            if v is None:
                lc["checks"][1].pop(k, None)
            else:
                lc["checks"][1][k] = v
        return lc

    def test_matching_arch_evidence_covers_the_job_and_aarch64_mappings_work_too(self):
        self.arch_policy()
        self.write_evidence(local_ci=self.arch_lc("x86_64"))
        code, rec = self.go(self.gh())
        self.assertEqual((code, rec["outcome"], rec["checks"]["local_equivalent"]), (omr.EXIT_OK, "MERGED", [CIRC_UBU]), rec)
        self.arch_policy("aarch64")
        self.write_evidence(local_ci=self.arch_lc("aarch64"))
        code, rec = self.go(self.gh())
        self.assertEqual((code, rec["outcome"]), (omr.EXIT_OK, "MERGED"), rec)

    def test_aarch64_or_unlabelled_evidence_never_covers_an_x86_64_mapping(self):
        self.arch_policy()
        for label, lc in {"aarch64 evidence": self.arch_lc("aarch64"), "no arch recorded": self.arch_lc(None)}.items():
            with self.subTest(label):
                self.write_evidence(local_ci=lc)
                gh = self.gh()
                code, rec = self.go(gh)
                self.assertEqual(code, omr.EXIT_REFUSED, rec)
                self.assertEqual(gh.merges(), [])
                self.assertIn("architecture mismatch", " | ".join(rec["reasons"]))
        self.arch_policy("aarch64")
        self.write_evidence(local_ci=self.arch_lc("x86_64"))
        code, rec = self.go(self.gh())
        self.assertEqual(code, omr.EXIT_REFUSED, rec)

    def test_a_mapping_without_arch_behaves_as_before_whatever_arch_the_evidence_records(self):
        for label, lc in {"none": self.arch_lc(None), "x86_64": self.arch_lc("x86_64"), "aarch64": self.arch_lc("aarch64")}.items():
            with self.subTest(label):
                self.policy()
                self.write_evidence(local_ci=lc)
                code, rec = self.go(self.gh())
                self.assertEqual((code, rec["outcome"]), (omr.EXIT_OK, "MERGED"), rec)

    def test_arch_in_a_mapping_or_in_evidence_must_be_well_formed(self):
        for arch in ("arm64", "amd64", "", None, 7, ["x86_64"]):
            with self.subTest(mapping=arch):
                self.policy(hosted_equivalents={CIRC_UBU: {"checks": [self.LINUX], "platform": "linux", "arch": arch}})
                code, rec = self.go(self.gh())
                self.assertEqual(code, omr.EXIT_REFUSED, rec)
                self.assertIn("allowlist config for repo is invalid", " | ".join(rec["reasons"]))
        self.arch_policy()
        for label, lc in {"unknown arch": self.arch_lc("arm64"), "arch without platform": self.arch_lc("x86_64", None)}.items():
            with self.subTest(evidence=label):
                self.write_evidence(local_ci=lc)
                code, rec = self.go(self.gh())
                self.assertEqual(code, omr.EXIT_REFUSED, rec)
                self.assertIn("local_ci check entry is malformed", " | ".join(rec["reasons"]))

    def test_an_arch_hint_in_the_hosted_name_cannot_contradict_the_mapped_arch(self):
        ok = lambda name, arch: omr.valid_hosted_equivalents({name: {"checks": ["l"], "platform": "linux", "arch": arch}}, True, ["l"])
        self.assertTrue(ok("test (ubuntu-latest)", "x86_64"))
        self.assertTrue(ok("test (ubuntu-latest)", "aarch64"))
        self.assertTrue(ok("test (ubuntu-22.04-arm)", "aarch64"))
        self.assertTrue(ok("test (ubuntu-latest, x64)", "x86_64"))
        self.assertFalse(ok("test (ubuntu-22.04-arm)", "x86_64"))
        self.assertFalse(ok("test (ubuntu-24.04-arm64)", "x86_64"))
        self.assertFalse(ok("test (ubuntu-latest, x64)", "aarch64"))
        self.assertFalse(ok("test (linux-amd64)", "aarch64"))
        self.assertFalse(ok("test (linux x64 arm)", "x86_64"))   # a name hinting both CPUs fits neither
        self.assertTrue(ok("alarm (ubuntu-latest)", "x86_64"))   # whole tokens only
        self.assertEqual(omr.hosted_label_archs("test (ubuntu-latest)"), set())

    def test_the_arch_mapping_is_compared_per_mapped_check_and_never_falls_back_to_the_host(self):
        spec = {"checks": ["a", "b"], "platform": "linux", "arch": "x86_64"}
        local = omr.LocalChecks()
        local.archs = {"a": "x86_64", "b": "aarch64"}
        self.assertIn("architecture mismatch", omr.mapped_arch_problem(spec, local))
        local.archs["b"] = "x86_64"
        self.assertIsNone(omr.mapped_arch_problem(spec, local))
        self.assertIsNone(omr.mapped_arch_problem({"checks": ["a"], "platform": "linux"}, omr.LocalChecks()))
        self.assertIn("no architecture", omr.mapped_arch_problem(spec, omr.LocalChecks()))

    def test_a_matrix_name_naming_several_platforms_needs_all_of_them_covered(self):
        self.assertIsNotNone(omr.hosted_platform_problem("test (ubuntu-latest, macos-latest)", "darwin"))
        self.assertIsNotNone(omr.hosted_platform_problem("test (ubuntu-latest, macos-latest)", "linux"))
        self.assertIsNone(omr.hosted_platform_problem("test (macos-latest)", "darwin"))

    def test_malformed_check_names_in_a_mapping_refuse_without_a_crash(self):
        for checks in ([["x"]], [{}], [1], [None]):
            with self.subTest(checks=checks):
                self.policy(hosted_equivalents={CIRC_UBU: {"checks": checks, "platform": "linux"}})
                code, rec = self.go(self.gh())
                self.assertEqual(code, omr.EXIT_REFUSED, rec)
                self.assertIn("allowlist config for repo is invalid", " | ".join(rec["reasons"]))

    def test_a_mapping_needs_local_equivalent_ci_and_required_local_checks(self):
        for over in ({"local_equivalent_ci": False}, {"required_local_checks": [], "required_checks": ["x"]}):
            with self.subTest(over):
                self.policy(**over)
                code, rec = self.go(self.gh())
                self.assertEqual(code, omr.EXIT_REFUSED, rec)

    def test_malformed_platform_evidence_is_refused(self):
        for value in ("ubuntu", "", None, 3):
            with self.subTest(value):
                lc = self.lc()
                lc["checks"][1]["platform"] = value
                self.write_evidence(local_ci=lc)
                code, rec = self.go(self.gh())
                self.assertEqual(code, omr.EXIT_REFUSED, rec)
                self.assertIn("local_ci check entry is malformed", " | ".join(rec["reasons"]))


ENROLL_SPEC = importlib.util.spec_from_file_location(
    "enroll", pathlib.Path(__file__).resolve().parents[1] / "scripts/owner-merge-enroll-hosted-equivalents.py")
enroll = importlib.util.module_from_spec(ENROLL_SPEC)
ENROLL_SPEC.loader.exec_module(enroll)


class EnrollHostedEquivalents(Base):
    """SPE-259: the owner-run enrolment is idempotent, changes one repository's behaviour only and validates what it writes."""

    OTHER = "Chisanan232/other-repo"

    def setUp(self):
        super().setUp()
        keys = self.tmp_real / "keys"
        keys.mkdir(mode=0o700)
        self.key = keys / "evidence.key"
        self.key.write_bytes(b"SYNTHETIC-TEST-KEY-0123456789abcdef-NOT-A-SECRET")
        os.chmod(self.key, 0o600)
        self.backups = self.tmp_real / "backups"
        circ = {"required_checks": [], "reviewers": ["independent-1"], "local_equivalent_ci": True,
                "required_local_checks": ["ruff"]}
        other = {"required_checks": REQUIRED, "reviewers": ["independent-1"]}
        self.allow.write_text(json.dumps({"repos": {REPO: circ, self.OTHER: other}}))
        os.chmod(self.allow, 0o600)

    def run_enroll(self, *extra, **over):
        args = dict(repo=REPO, name=CIRC_UBU, platform="linux", key=str(self.key))
        args.update(over)
        argv = ["--repo", args["repo"], "--hosted-name", args["name"], "--check", "linux-test", "--platform", args["platform"],
                "--key-file", args["key"], "--allowlist", str(self.allow), "--backup-dir", str(self.backups), *extra]
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = enroll.main(argv, out=out)
        return code, out.getvalue(), err.getvalue()

    def doc(self):
        return json.loads(self.allow.read_text())

    def test_enrol_refuses_to_drop_or_change_a_declared_arch(self):
        code, _, err = self.run_enroll("--apply", "--arch", "x86_64")
        self.assertEqual(code, 0, err)
        before = self.allow.read_bytes()
        for extra in ((), ("--arch", "aarch64")):
            code, _, err = self.run_enroll("--apply", *extra)
            self.assertEqual(code, 1)
            self.assertIn("declares arch", err)
            self.assertEqual(self.allow.read_bytes(), before)
        code, out, _ = self.run_enroll("--apply", "--arch", "x86_64")   # the same value stays idempotent
        self.assertEqual(code, 0)
        self.assertIn("no change", out)
        self.assertEqual(self.doc()["repos"][REPO]["hosted_equivalents"][CIRC_UBU]["arch"], "x86_64")

    def test_enrol_can_add_arch_to_an_existing_arch_less_mapping(self):
        self.run_enroll("--apply")
        code, _, err = self.run_enroll("--apply", "--arch", "x86_64")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.doc()["repos"][REPO]["hosted_equivalents"][CIRC_UBU]["arch"], "x86_64")

    def test_gate_and_runner_pin_the_same_architectures(self):
        spec = importlib.util.spec_from_file_location("omg_pin", ROOT / "scripts/owner-merge-gate.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        self.assertEqual(gate.EXEC_ARCHS, omr.EXEC_ARCHS)

    def test_enrol_records_each_supported_arch_exactly_and_nothing_else(self):
        for arch in omr.EXEC_ARCHS:
            with self.subTest(arch=arch):
                self.allow.write_text(json.dumps({"repos": {REPO: {
                    "required_checks": [], "reviewers": ["independent-1"], "local_equivalent_ci": True,
                    "required_local_checks": ["ruff"]}}}))
                os.chmod(self.allow, 0o600)
                code, _, err = self.run_enroll("--apply", "--arch", arch)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.doc()["repos"][REPO]["hosted_equivalents"],
                                 {CIRC_UBU: {"checks": ["linux-test"], "platform": "linux", "arch": arch}})
                self.assertTrue(omr.load_allowlist(str(self.allow)))   # the runner accepts what was written

    def test_enrol_without_arch_writes_no_arch_key(self):
        code, _, err = self.run_enroll("--apply")
        self.assertEqual(code, 0, err)
        self.assertNotIn("arch", self.doc()["repos"][REPO]["hosted_equivalents"][CIRC_UBU])

    def test_enrol_plan_with_arch_writes_nothing(self):
        before = self.allow.read_bytes()
        code, out, err = self.run_enroll("--arch", "aarch64")
        self.assertEqual(code, 0, err)
        self.assertIn("plan only", out)
        self.assertEqual(self.allow.read_bytes(), before)
        self.assertFalse(self.backups.exists())

    def test_enrol_refuses_an_unsupported_arch_before_touching_anything(self):
        before = self.allow.read_bytes()
        for bad in ("amd64", "arm64", "x86", "X86_64", ""):
            with self.subTest(arch=bad), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    self.run_enroll("--apply", "--arch", bad)
                self.assertEqual(raised.exception.code, 2)
        self.assertEqual(self.allow.read_bytes(), before)
        self.assertFalse(self.backups.exists())

    def test_enrol_refuses_an_arch_that_contradicts_the_hosted_name_hint(self):
        before = self.allow.read_bytes()
        code, _, err = self.run_enroll("--apply", "--arch", "x86_64", name="test (ubuntu-24.04-arm)")
        self.assertEqual(code, 1)
        self.assertIn("REFUSED", err)
        self.assertEqual(self.allow.read_bytes(), before)
        code, _, err = self.run_enroll("--apply", "--arch", "aarch64", name="test (ubuntu-24.04-arm)")
        self.assertEqual(code, 0, err)   # the matching arch for the same name is accepted

    def test_plan_changes_nothing(self):
        before = self.allow.read_bytes()
        code, out, _ = self.run_enroll()
        self.assertEqual(code, 0)
        self.assertIn("plan only", out)
        self.assertEqual(self.allow.read_bytes(), before)
        self.assertFalse(self.backups.exists())

    def test_apply_enrols_one_repository_and_pins_every_other_one_unchanged(self):
        code, out, err = self.run_enroll("--apply")
        self.assertEqual(code, 0, err)
        doc = self.doc()
        self.assertEqual(doc["evidence_key_file"], str(self.key))
        circ, other = doc["repos"][REPO], doc["repos"][self.OTHER]
        self.assertTrue(circ["require_signed_evidence"])
        self.assertEqual(circ["required_local_checks"], ["ruff", "linux-test"])
        self.assertEqual(circ["hosted_equivalents"], {CIRC_UBU: {"checks": ["linux-test"], "platform": "linux"}})
        self.assertIs(other["require_signed_evidence"], False)
        self.assertNotIn("hosted_equivalents", other)
        allow = omr.load_allowlist(str(self.allow))
        self.assertFalse(omr.repo_config(allow, self.OTHER)["require_signed_evidence"])
        self.assertTrue(omr.repo_config(allow, REPO)["require_signed_evidence"])
        self.assertEqual(len(list(self.backups.iterdir())), 1)

    def test_apply_is_idempotent(self):
        self.run_enroll("--apply")
        first = self.allow.read_bytes()
        code, out, _ = self.run_enroll("--apply")
        self.assertEqual((code, self.allow.read_bytes()), (0, first))
        self.assertIn("already enrolled", out)
        self.assertEqual(len(list(self.backups.iterdir())), 1)

    def test_refusals_leave_the_allowlist_untouched(self):
        before = self.allow.read_bytes()
        cases = {"unknown repo": dict(repo="Chisanan232/nope"), "label contradicts platform": dict(platform="darwin"),
                 "relative key": dict(key="evidence.key"), "missing key": dict(key=str(self.tmp_real / "keys" / "absent.key"))}
        for label, over in cases.items():
            with self.subTest(label):
                code, _, err = self.run_enroll("--apply", **over)
                self.assertEqual(code, 1, err)
                self.assertEqual(self.allow.read_bytes(), before)
        doc = self.doc()
        doc["repos"][REPO]["local_equivalent_ci"] = False
        self.allow.write_text(json.dumps(doc))
        before = self.allow.read_bytes()
        self.assertEqual(self.run_enroll("--apply")[0], 1)
        self.assertEqual(self.allow.read_bytes(), before)

    def test_a_different_existing_key_file_is_never_replaced(self):
        doc = self.doc()
        doc["evidence_key_file"] = str(self.tmp_real / "keys" / "other.key")
        self.allow.write_text(json.dumps(doc))
        before = self.allow.read_bytes()
        code, _, err = self.run_enroll("--apply")
        self.assertEqual(code, 1)
        self.assertIn("different evidence_key_file", err)
        self.assertEqual(self.allow.read_bytes(), before)

    def test_malformed_documents_refuse_without_a_traceback_and_write_nothing(self):
        for label, mutate in {"null checks": lambda d: d["repos"][REPO].update(required_local_checks=None),
                              "bad mapping": lambda d: d["repos"][REPO].update(hosted_equivalents=[]),
                              "unknown top-level key": lambda d: d.update(extra=1),
                              "case duplicate": lambda d: d["repos"].update({REPO.upper(): dict(d["repos"][REPO])})}.items():
            with self.subTest(label):
                doc = self.doc()
                mutate(doc)
                self.allow.write_text(json.dumps(doc))
                before = self.allow.read_bytes()
                code, _, err = self.run_enroll("--apply")
                self.assertEqual(code, 1, err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(self.allow.read_bytes(), before)
        self.allow.write_text("[]")
        self.assertEqual(self.run_enroll("--apply")[0], 1)

    def test_a_failing_revalidation_restores_the_exact_previous_bytes(self):
        before = self.allow.read_bytes()
        with mock.patch.object(enroll, "validate", side_effect=[None, OSError("boom")]):
            code, _, err = self.run_enroll("--apply")
        self.assertEqual(code, 1)
        self.assertIn("rolled back", err)
        self.assertEqual(self.allow.read_bytes(), before)

    def test_a_concurrent_edit_between_plan_and_write_is_not_overwritten(self):
        real = enroll.validate_document

        def edit_then_validate(directory, new):
            real(directory, new)
            doc = self.doc()
            doc["repos"][self.OTHER]["max_evidence_age_hours"] = 5
            self.allow.write_text(json.dumps(doc))
        with mock.patch.object(enroll, "validate_document", edit_then_validate):
            code, _, err = self.run_enroll("--apply")
        self.assertEqual(code, 1)
        self.assertIn("changed while planning", err)
        self.assertEqual(self.doc()["repos"][self.OTHER]["max_evidence_age_hours"], 5)

    def test_a_loose_key_file_is_refused(self):
        os.chmod(self.key, 0o644)
        self.assertEqual(self.run_enroll("--apply")[0], 1)


class SameNameRouteChecksPlatform(Base):
    """SPE-259: a local check named exactly like the hosted job covers it only on the platform its OS label names."""

    def test_same_name_macos_evidence_does_not_cover_an_ubuntu_job(self):
        with mock.patch.object(omr, "HOST_PLATFORM", "darwin"):
            lc = {"classification": "LOCAL_EQUIVALENT_PASS", "head": HEAD, "run_at": "2026-10-20T11:00:00Z",
                  "checks": [{"name": CIRC_UBU, "exit_code": 0, "tests": 5}]}
            self.allow.write_text(json.dumps(allow_doc(local_equivalent_ci=True, required_checks=[CIRC_SONAR])))
            self.write_evidence(local_ci=lc)
            row = {"__typename": "CheckRun", "name": CIRC_UBU, "status": "COMPLETED", "conclusion": "FAILURE",
                   "detailsUrl": f"https://github.com/{REPO}/actions/runs/5/job/91"}
            sonar = {"__typename": "StatusContext", "context": CIRC_SONAR, "state": "SUCCESS"}
            gh = FakeGh(base_pr(statusCheckRollup=[row, sonar], mergeStateStatus="UNSTABLE"), jobs={"91": never_ran(name=CIRC_UBU)})
            self.assertRefused(gh, f"check {CIRC_UBU} is FAILURE")


GATE_NAMES = ["ruff", "mypy", "pytest", "web-build"]


class NeverStartedByRequiredLocalChecks(Base):
    """SPE-259 (Circinus PR #608 shape): the repository enrolled required_local_checks named by its own gates, so the
    hosted job names (`test (macos-latest)`) never appear in the local evidence. The never-started billing-blocked
    hosted job is covered by the complete local record, with the same hosted-side proof as the exact-name route."""

    LOCAL = {"classification": "LOCAL_EQUIVALENT_PASS", "head": HEAD, "run_at": "2026-10-20T11:00:00Z",
             "checks": [{"name": n, "exit_code": 0, "tests": 3} for n in GATE_NAMES]}

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(omr, "HOST_PLATFORM", "darwin")  # the local evidence is recorded on a macOS host
        patch.start()
        self.addCleanup(patch.stop)
        self.set_policy()
        self.write_evidence(local_ci=dict(self.LOCAL))

    def set_policy(self, **over):
        cfg = dict(local_equivalent_ci=True, required_checks=[], required_local_checks=list(GATE_NAMES))
        cfg.update(over)
        self.allow.write_text(json.dumps(allow_doc(**cfg)))

    def rollup(self, macos="FAILURE", name=CIRC_MAC):
        def run(n, verdict, job):
            return {"__typename": "CheckRun", "name": n, "status": "COMPLETED", "conclusion": verdict,
                    "detailsUrl": f"https://github.com/{REPO}/actions/runs/5/job/{job}"}
        return [run(CIRC_UBU, "SUCCESS", "91"), run(name, macos, "92")]

    def gh(self, rollup=None, jobs=None, mss="UNSTABLE", **kw):
        return FakeGh(base_pr(statusCheckRollup=rollup or self.rollup(), mergeStateStatus=mss),
                      jobs=jobs or {"91": never_ran(name=CIRC_UBU, conclusion="success"), "92": never_ran(name=CIRC_MAC)}, **kw)

    def test_hosted_names_absent_from_local_evidence_are_covered_by_the_complete_local_record(self):
        code, rec = self.go(self.gh())
        self.assertEqual((code, rec["outcome"]), (omr.EXIT_OK, "MERGED"), rec)
        self.assertEqual(rec["checks"]["ci_class"], "CI_UNAVAILABLE_EXTERNAL")
        self.assertEqual(rec["checks"]["local_equivalent"], [CIRC_MAC])
        self.assertEqual(rec["checks"]["exempted_entries"], 1)

    def test_the_unexecuted_job_is_never_reported_as_passed(self):
        code, rec = self.go(self.gh(), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertEqual(rec["checks"]["ci_class"], "CI_UNAVAILABLE_EXTERNAL")
        self.assertEqual(rec["checks"]["success"], 1)

    def test_without_required_local_checks_the_old_exact_name_rule_still_applies(self):
        self.set_policy(required_local_checks=[], required_checks=[CIRC_SONAR])
        sonar = [{"__typename": "StatusContext", "context": CIRC_SONAR, "state": "SUCCESS"}]
        self.write_evidence(local_ci=dict(self.LOCAL))
        self.assertRefused(self.gh(rollup=self.rollup() + sonar), f"check {CIRC_MAC} is FAILURE")
        self.write_evidence(local_ci=dict(self.LOCAL, checks=self.LOCAL["checks"] + [{"name": CIRC_MAC, "exit_code": 0, "tests": 1}]))
        code, rec = self.go(self.gh(rollup=self.rollup() + sonar))
        self.assertEqual(code, omr.EXIT_OK, rec)

    def test_a_missing_failed_stale_or_wrong_head_local_record_refuses(self):
        cases = {"missing required": dict(self.LOCAL, checks=self.LOCAL["checks"][:-1]),
                 "failed check": dict(self.LOCAL, checks=[dict(c, exit_code=1) if c["name"] == "pytest" else c for c in self.LOCAL["checks"]]),
                 "stale": dict(self.LOCAL, run_at="2026-10-18T11:00:00Z"),
                 "wrong head": dict(self.LOCAL, head=OTHER),
                 "not equivalent pass": dict(self.LOCAL, classification="CI_PASS")}
        for label, lc in cases.items():
            with self.subTest(label):
                self.write_evidence(local_ci=lc)
                code, rec = self.go(self.gh())
                self.assertEqual(code, omr.EXIT_REFUSED, rec)
                self.assertEqual(rec["checks"], None)

    def test_no_local_record_at_all_refuses(self):
        self.write_evidence()
        self.assertRefused(self.gh(), "required_local_checks is set but the evidence has no local_ci block")

    def test_billing_annotation_is_required(self):
        for label, notes in {"other message": ["The job was not started for some other reason"],
                             "empty": [], "truncated": ["x"] * 100}.items():
            with self.subTest(label):
                gh = self.gh()
                gh.annotations["92"] = notes
                self.assertRefused(gh, f"check {CIRC_MAC} is FAILURE")

    def test_annotation_read_failure_and_job_of_another_run_refuse(self):
        gh = self.gh()
        real = gh.__class__.__call__
        gh.__class__.__call__ = lambda self, argv: (1, "", "HTTP 500") if "/annotations?" in argv[1] else real(self, argv)
        try:
            code, rec = self.go(gh)
        finally:
            gh.__class__.__call__ = real
        self.assertNotEqual(code, omr.EXIT_OK, rec)
        self.assertEqual(gh.merges(), [])
        self.assertRefused(self.gh(jobs={"91": never_ran(name=CIRC_UBU, conclusion="success"), "92": never_ran(name=CIRC_MAC, run_id=6)}),
                           f"check {CIRC_MAC} is FAILURE")

    def test_executed_runner_assigned_or_forged_job_still_refuses(self):
        for label, job in {"steps": never_ran(name=CIRC_MAC, steps=[{"name": "pytest"}]),
                           "runner": never_ran(name=CIRC_MAC, runner_id=4),
                           "other head": never_ran(name=CIRC_MAC, head_sha=OTHER),
                           "in progress": never_ran(name=CIRC_MAC, status="in_progress"),
                           "name swap": never_ran(name=CIRC_UBU)}.items():
            with self.subTest(label):
                self.assertRefused(self.gh(jobs={"91": never_ran(name=CIRC_UBU, conclusion="success"), "92": job}),
                                   f"check {CIRC_MAC} is FAILURE")

    def test_a_genuinely_executed_failure_is_never_waived(self):
        for verdict in ("TIMED_OUT", "NEUTRAL", "ACTION_REQUIRED", "IN_PROGRESS"):
            with self.subTest(verdict):
                self.assertRefused(self.gh(rollup=self.rollup(macos=verdict)), f"check {CIRC_MAC} is {verdict}")

    def test_non_actions_checks_app_cannot_borrow_the_waiver(self):
        gh = self.gh()
        gh.runs = lambda name: {"total_count": 2, "check_runs": [
            {"name": name, "head_sha": HEAD, "app": {"slug": "github-actions"}},
            {"name": name, "head_sha": HEAD, "app": {"slug": "evil-checks-app"}}]}
        self.assertRefused(gh, "is FAILURE")

    def test_platform_the_local_host_cannot_cover_is_not_exempted(self):
        other = "test (windows-latest)"
        gh = FakeGh(base_pr(statusCheckRollup=self.rollup(name=other), mergeStateStatus="UNSTABLE"),
                    jobs={"91": never_ran(name=CIRC_UBU, conclusion="success"), "92": never_ran(name=other)})
        self.assertRefused(gh, f"check {other} is FAILURE")

    def test_cancelled_matrix_sibling_needs_exactly_one_billing_blocked_job_of_the_same_run(self):
        roll = [{"__typename": "CheckRun", "name": n, "status": "COMPLETED", "conclusion": v,
                 "detailsUrl": f"https://github.com/{REPO}/actions/runs/5/job/{j}"}
                for n, v, j in ((CIRC_UBU, "SUCCESS", "91"), (CIRC_MAC, "FAILURE", "92"), ("test (macos-14)", "CANCELLED", "93"))]
        jobs = {"91": never_ran(name=CIRC_UBU, conclusion="success"), "92": never_ran(name=CIRC_MAC),
                "93": never_ran(name="test (macos-14)", conclusion="cancelled")}
        gh = FakeGh(base_pr(statusCheckRollup=roll, mergeStateStatus="UNSTABLE"), jobs=jobs)
        gh.annotations["93"] = ['The strategy configuration was canceled because "test (macos-latest)" failed']
        code, rec = self.go(gh)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertEqual(rec["checks"]["local_equivalent"], ["test (macos-14)", CIRC_MAC])
        gh = FakeGh(base_pr(statusCheckRollup=roll, mergeStateStatus="UNSTABLE"), jobs=jobs)
        gh.annotations["93"] = ['The strategy configuration was canceled because "some other job" failed']
        self.assertRefused(gh, "check test (macos-14) is CANCELLED")

    def test_pending_or_failing_sibling_checks_still_block(self):
        extra = {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "FAILURE",
                 "detailsUrl": f"https://github.com/{REPO}/actions/runs/5/job/93"}
        jobs = {"91": never_ran(name=CIRC_UBU, conclusion="success"), "92": never_ran(name=CIRC_MAC),
                "93": never_ran(name="lint", steps=[{"name": "ruff"}])}
        self.assertRefused(self.gh(rollup=self.rollup() + [extra], jobs=jobs), "check lint is FAILURE")

    def test_unstable_is_not_accepted_without_the_exemption(self):
        self.set_policy(local_equivalent_ci=False)
        self.assertRefused(self.gh(), "mergeStateStatus is UNSTABLE")


class AnnotationReadShape(unittest.TestCase):
    def test_only_the_fixed_annotation_read_reaches_gh(self):
        self.assertEqual(omr.check_argv(["api", f"repos/{REPO}/check-runs/92/annotations?per_page=100"]), "annotations")
        for bad in (f"repos/{REPO}/check-runs/9x/annotations?per_page=100", f"repos/{REPO}/check-runs/92/annotations",
                    f"repos/{REPO}/check-runs/92/annotations?per_page=100&x=1", "repos/../x/check-runs/92/annotations?per_page=100"):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                omr.check_argv(["api", bad])
        with self.assertRaises(RuntimeError):
            omr.check_argv(["api", f"repos/{REPO}/check-runs/92/annotations?per_page=100", "-X", "POST"])


def approval(login, oid=HEAD, state="APPROVED", assoc="COLLABORATOR"):
    return {"author": {"login": login}, "state": state, "commit": {"oid": oid}, "authorAssociation": assoc}


class IndependentReviewReadback(Base):
    """Security-sensitive merges: an APPROVED GitHub review at the exact head by a second, allowlisted identity.
    The local evidence file (even signed) is same-user tamper evidence, not this."""

    def setUp(self):
        super().setUp()
        self.allow.write_text(json.dumps(allow_doc(independent_github_reviewers=["Second-Reviewer"])))

    def check(self, reviews, ok):
        gh = FakeGh(base_pr(reviews=reviews))
        if ok:
            code, rec = self.go(gh, dry=True)
            self.assertEqual(code, omr.EXIT_OK, rec)
        else:
            self.assertRefused(gh, "allowlisted independent reviewer")

    def test_second_identity_approval_at_head_passes_case_insensitively(self):
        self.check([approval("second-reviewer")], True)

    def test_missing_wrong_stale_or_unqualified_approvals_refuse(self):
        self.check([], False)
        self.check([approval("someone-else")], False)
        self.check([approval("second-reviewer", oid=OTHER)], False)
        self.check([approval("second-reviewer", state="COMMENTED")], False)
        self.check([approval("second-reviewer", assoc="NONE")], False)
        self.check([approval("second-reviewer"), approval("second-reviewer", state="DISMISSED")], False)

    def test_reviewer_cannot_be_the_author_or_the_authenticated_user(self):
        self.allow.write_text(json.dumps(allow_doc(independent_github_reviewers=[ME])))
        self.check([approval(ME)], False)  # the PR author and the merging user is the same identity
        self.allow.write_text(json.dumps(allow_doc(independent_github_reviewers=["Second-Reviewer"])))
        gh = FakeGh(base_pr(author={"login": "second-reviewer"}, reviews=[approval("second-reviewer", assoc="OWNER")]))
        code, rec = self.go(gh)
        self.assertNotEqual(code, omr.EXIT_OK, rec)

    def test_a_later_changes_requested_from_the_reviewer_refuses(self):
        self.check([approval("second-reviewer"), approval("second-reviewer", state="CHANGES_REQUESTED")], False)

    def test_default_has_no_such_requirement_and_bad_config_refuses(self):
        self.allow.write_text(json.dumps(allow_doc()))
        code, rec = self.go(FakeGh(), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)
        for bad in ("x", ["bad login!"], [1], ["a", None]):
            with self.subTest(bad=bad):
                self.allow.write_text(json.dumps(allow_doc(independent_github_reviewers=bad)))
                self.assertRefused(FakeGh(), "allowlist config")


class PrivateFreeCapability(Base):
    """Honest Private Free contract: no server-side protection exists on the plan, so the runner says so, records
    it, and still requires exact head, observed checks, allowlisted review evidence and an audit trail."""

    def setUp(self):
        super().setUp()
        self.allow.write_text(json.dumps(allow_doc(protection_capability="private-free-app-level")))

    def test_plan_limit_on_both_reads_is_accepted_and_labelled(self):
        code, rec = self.go(FakeGh(plan_limited=True), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertEqual(rec["server_side"], {"capability": "private-free-app-level", "server_side": "unavailable-plan-limit"})

    def test_real_merge_records_what_is_and_is_not_guaranteed(self):
        gh = FakeGh(plan_limited=True)
        code, rec = self.go(gh)
        self.assertEqual((code, rec["outcome"]), (omr.EXIT_OK, "MERGED"), rec)
        g = self.records()[0]["guarantees"]  # already in the durable PENDING record
        self.assertEqual(g["server_side"], "private-free-app-level")
        self.assertEqual(g["head_pin"], "github-enforced (gh pr merge --match-head-commit)")
        self.assertIn("not a GitHub approval", g["review"])
        self.assertEqual(g["ci"], "CI_PASS")

    def test_server_side_backing_cannot_change_between_passes(self):
        class Flip(FakeGh):
            n = 0

            def __call__(self, argv, stdin=None):
                if argv[0] == "api" and "/rules/branches/" in argv[1]:
                    self.n += 1
                    self.plan_limited = self.n > 2  # protected through the first pass (two rules reads), plan-limited from the second
                return super().__call__(argv)
        gh = Flip()
        code, rec = self.go(gh)
        self.assertEqual(code, omr.EXIT_REFUSED, rec)
        self.assertIn("kind of server-side backing", " | ".join(rec["reasons"]))
        self.assertEqual(gh.merges(), [])

    def test_independent_github_reviewers_change_the_review_label(self):
        self.allow.write_text(json.dumps(allow_doc(protection_capability="private-free-app-level",
                                                   independent_github_reviewers=["second-reviewer"])))
        gh = FakeGh(base_pr(reviews=[approval("second-reviewer")]), plan_limited=True)
        code, rec = self.go(gh)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertEqual(self.records()[0]["guarantees"]["review"], "github-independent-approval")

    def test_without_the_opt_in_the_plan_limit_is_not_accepted(self):
        self.allow.write_text(json.dumps(allow_doc()))
        gh = FakeGh(plan_limited=True)
        code, rec = self.go(gh)
        self.assertNotEqual(code, omr.EXIT_OK, rec)
        self.assertEqual(gh.merges(), [])

    def test_only_the_exact_plan_limit_is_accepted(self):
        class Other(FakeGh):
            def __call__(self, argv, stdin=None):
                if argv[0] == "api" and ("/rules/branches/" in argv[1] or argv[1].endswith("/protection")):
                    return 1, "", self.err
                return super().__call__(argv)
        for err in ("gh: Resource not accessible (HTTP 403)", "gh: Upgrade to GitHub Pro or make this repository public (HTTP 500)",
                    "gh: server error (HTTP 502)", "Upgrade to GitHub Pro or make this repository public"):
            with self.subTest(err=err):
                gh = Other()
                gh.err = err
                code, rec = self.go(gh)
                self.assertNotEqual(code, omr.EXIT_OK, rec)
                self.assertEqual(gh.merges(), [])

    def test_one_limited_read_is_not_enough(self):
        class Half(FakeGh):
            def __call__(self, argv, stdin=None):
                if argv[0] == "api" and argv[1].endswith("/protection"):
                    return 1, "", "gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)"
                return super().__call__(argv)
        gh = Half()
        code, rec = self.go(gh)
        self.assertEqual(code, omr.EXIT_REFUSED, rec)  # rules readable, protection limited: strict path, cannot be verified
        self.assertEqual(gh.merges(), [])

    def test_a_feature_that_is_available_but_unconfigured_still_refuses(self):
        gh = FakeGh(rules=[], protection=(1, "HTTP 404: Not Found"))  # e.g. a public repo with no protection yet
        self.assertRefused(gh, "no server-side required status checks")

    def test_a_configured_server_side_set_is_used_and_not_relabelled(self):
        code, rec = self.go(FakeGh(), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertNotIn("capability", rec["server_side"])

    def test_every_other_guard_still_applies(self):
        bad = base_pr(statusCheckRollup=[{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}] + green()[1:])
        self.assertRefused(FakeGh(bad, plan_limited=True), "check ci is FAILURE")
        self.assertRefused(FakeGh(base_pr(isDraft=True), plan_limited=True), "draft")
        self.write_evidence(verdict="FAIL")
        self.assertRefused(FakeGh(plan_limited=True), "verdict is not PASS")
        self.write_evidence()
        self.assertRefused(FakeGh(base_pr(headRefOid=OTHER), plan_limited=True), "observed head differs")

    def test_config_must_name_a_known_capability_and_keep_protection_required(self):
        for cfg in ({"protection_capability": "none"}, {"protection_capability": True},
                    {"protection_capability": "private-free-app-level", "require_server_side_protection": False}):
            with self.subTest(cfg=cfg):
                self.allow.write_text(json.dumps(allow_doc(**cfg)))
                self.assertRefused(FakeGh(plan_limited=True), "allowlist config")


class LocalGateOnly(Base):
    """local_gate_only: no hosted required check exists on the base, so the base branch must be protected on its own and the
    local evidence is the mandatory gate."""

    NAMES = ["ruff", "pytest"]

    def local(self, **over):
        lc = {"classification": "LOCAL_EQUIVALENT_PASS", "head": HEAD, "run_at": "2026-10-20T11:00:00Z",
              "checks": [{"name": n, "exit_code": 0, "tests": 0} for n in self.NAMES]}
        lc.update(over)
        return lc

    def cfg(self, **kw):
        base = dict(required_checks=[], required_local_checks=self.NAMES, local_equivalent_ci=True, local_gate_only=True)
        base.update(kw)
        self.allow.write_text(json.dumps(allow_doc(**base)))

    def setUp(self):
        super().setUp()
        self.cfg()
        self.write_evidence(local_ci=self.local())

    @staticmethod
    def prot(**over):
        body = {"enforce_admins": {"enabled": True}, "allow_force_pushes": {"enabled": False},
                "allow_deletions": {"enabled": False}, "required_pull_request_reviews": {"required_approving_review_count": 0}}
        body.update(over)
        return (0, json.dumps(body))

    def gh(self, protection=None, rules=None, **kw):
        pr = kw.pop("pr", None) or base_pr(statusCheckRollup=[])
        return FakeGh(pr, rules=[] if rules is None else rules, protection=protection or self.prot(), **kw)

    def test_protected_base_without_required_contexts_is_accepted_and_audited(self):
        gh = self.gh()
        code, rec = self.go(gh)
        self.assertEqual((code, rec["outcome"]), (omr.EXIT_OK, "MERGED"), rec)
        self.assertEqual(rec["guarantees"]["server_side"], "local-gate-protected-base")
        self.assertEqual(rec["server_side"]["server_side"], "local-gate-protected-base")
        self.assertEqual(len(gh.merges()), 1)

    def test_a_ruleset_without_bypass_actors_is_accepted(self):
        code, rec = self.go(self.gh(rules=[{"type": "deletion", "ruleset_id": 11}]), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)

    def test_config_validation_matrix(self):
        for kw in (dict(local_gate_only="yes"), dict(local_gate_only=1), dict(required_checks=["ci"]),
                   dict(required_local_checks=[]), dict(require_server_side_protection=False),
                   dict(protection_capability="private-free-app-level"), dict(local_equivalent_ci=False)):
            with self.subTest(kw=kw):
                self.cfg(**kw)
                self.assertRefused(self.gh(), "allowlist config")
        doc = allow_doc(required_checks=[], required_local_checks=self.NAMES, local_gate_only=True)
        doc["repos"][REPO].pop("local_equivalent_ci", None)
        self.allow.write_text(json.dumps(doc))
        self.assertRefused(self.gh(), "allowlist config")

    def test_default_is_off_and_empty_contexts_still_refuse_without_it(self):
        self.cfg(local_gate_only=False)
        self.assertRefused(self.gh(), "no server-side required status checks")

    def test_unprotected_or_weak_protection_refuses_even_with_accept_bypass_actors(self):
        cases = {"absent": (1, "HTTP 404: Not Found"), "unreadable": (1, "HTTP 500"), "garbage": (0, "[]"),
                 "admins_off": self.prot(enforce_admins={"enabled": False}),
                 "admins_missing": self.prot(enforce_admins=None),
                 "admins_string": self.prot(enforce_admins={"enabled": "true"}),
                 "force_push": self.prot(allow_force_pushes={"enabled": True}),
                 "force_push_missing": self.prot(allow_force_pushes={}),
                 "deletions": self.prot(allow_deletions={"enabled": True}),
                 "deletions_malformed": self.prot(allow_deletions=False),
                 "no_pr_requirement": self.prot(required_pull_request_reviews=None),
                 "pr_requirement_malformed": self.prot(required_pull_request_reviews=True),
                 "pr_requirement_list": self.prot(required_pull_request_reviews=[])}
        for accept in (False, True):
            self.cfg(accept_bypass_actors=accept)
            for name, protection in cases.items():
                with self.subTest(case=name, accept=accept):
                    self.assertRefused(self.gh(protection=protection), "local_gate_only")

    def test_ruleset_bypass_actor_or_unreadable_ruleset_refuses_and_is_never_waived(self):
        rules = [{"type": "deletion", "ruleset_id": 11}]
        bad = {"actor": (0, json.dumps({"bypass_actors": [{"actor_type": "RepositoryRole"}]})),
               "unreadable": (1, "HTTP 403"), "malformed": (0, json.dumps({"id": 1}))}
        for accept in (False, True):
            self.cfg(accept_bypass_actors=accept)
            for name, ruleset in bad.items():
                with self.subTest(case=name, accept=accept):
                    self.assertRefused(self.gh(rules=rules, ruleset=ruleset), "local_gate_only")

    def test_a_rule_without_a_readable_ruleset_id_refuses(self):
        for bad in ({"type": "deletion"}, {"type": "deletion", "ruleset_id": "11"}, {"type": "deletion", "ruleset_id": True},
                    {"type": "deletion", "ruleset_id": None}, {"type": "deletion", "ruleset_id": 0}):
            for accept in (False, True):
                self.cfg(accept_bypass_actors=accept)
                with self.subTest(rule=bad, accept=accept):
                    self.assertRefused(self.gh(rules=[{"type": "deletion", "ruleset_id": 11}, bad]), "ruleset_id")
        self.assertRefused(self.gh(rules={"type": "deletion"}), "malformed")
        self.assertRefused(self.gh(rules=["x"]), "malformed")

    def test_bypass_pull_request_allowances_refuse_unless_empty_or_absent(self):
        def prr(allow):
            return self.prot(required_pull_request_reviews={"required_approving_review_count": 0,
                                                            "bypass_pull_request_allowances": allow})
        for who in ("users", "teams", "apps"):
            for accept in (False, True):
                self.cfg(accept_bypass_actors=accept)
                with self.subTest(who=who, accept=accept):
                    self.assertRefused(self.gh(protection=prr({"users": [], "teams": [], "apps": [], who: [{"login": "x"}]})),
                                       "bypass_pull_request_allowances")
        self.cfg()
        for bad in (None, [], "x", {"users": "x"}, {"teams": None}, {"apps": {"a": 1}}):
            with self.subTest(bad=bad):
                self.assertRefused(self.gh(protection=prr(bad)), "bypass_pull_request_allowances")
        for ok in ({}, {"users": [], "teams": [], "apps": []}):
            code, rec = self.go(self.gh(protection=prr(ok)), dry=True)
            self.assertEqual(code, omr.EXIT_OK, rec)
        code, rec = self.go(self.gh(), dry=True)  # key absent altogether
        self.assertEqual(code, omr.EXIT_OK, rec)

    def test_rules_are_read_with_per_page_100_and_a_full_page_refuses(self):
        gh = self.gh()
        self.assertEqual(self.go(gh, dry=True)[0], omr.EXIT_OK)
        self.assertIn(["api", f"repos/{REPO}/rules/branches/main?per_page=100"], gh.calls)
        full = [{"type": "deletion", "ruleset_id": 11}] * 100
        self.assertRefused(self.gh(rules=full), "100 or more")
        code, rec = self.go(self.gh(rules=full[:99]), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)

    def test_audit_facts_record_the_pull_request_requirement(self):
        code, rec = self.go(self.gh(), dry=True)
        self.assertEqual(code, omr.EXIT_OK, rec)
        self.assertIs(rec["server_side"]["facts"]["pull_request_required"], True)

    def test_local_evidence_is_mandatory_and_bound_to_the_head(self):
        self.write_evidence()
        self.assertRefused(self.gh(), "no local_ci block")
        self.write_evidence(local_ci=self.local(head=OTHER))
        self.assertRefused(self.gh(), "local_ci head")
        self.write_evidence(local_ci=self.local(checks=[{"name": "ruff", "exit_code": 0, "tests": 0}]))
        self.assertRefused(self.gh(), "pytest")
        self.write_evidence(local_ci=self.local(run_at="2026-10-18T11:00:00Z"))
        self.assertRefused(self.gh(), "local_ci")

    def test_review_evidence_and_pins_still_apply(self):
        self.write_evidence(local_ci=self.local(), head=OTHER)
        self.assertRefused(self.gh(), "head")
        self.write_evidence(local_ci=self.local(), verdict="FAIL")
        self.assertRefused(self.gh(), "verdict")
        self.write_evidence(local_ci=self.local(), reviewer="someone-else")
        self.assertRefused(self.gh(), "reviewer")
        self.write_evidence(local_ci=self.local(), reviewed_at="2026-10-18T10:00:00Z")
        self.assertRefused(self.gh(), "reviewed_at")
        self.write_evidence(local_ci=self.local(), base="release/x")
        self.assertRefused(self.gh(), "base")
        self.write_evidence(local_ci=self.local())
        self.assertRefused(self.gh(), "head", head=OTHER)
        self.assertRefused(self.gh(pr=base_pr(statusCheckRollup=[], headRefOid=OTHER)), "head")

    def test_dry_run_for_matching_review_and_local_evidence_approves(self):
        gh = self.gh()
        code, rec = self.go(gh, dry=True)
        self.assertEqual((code, rec["decision"]), (omr.EXIT_OK, "APPROVE"), rec)
        self.assertEqual(gh.merges(), [])


class SonarUnavailable(Base):
    """SPE-592: a private repository's cancelled SonarCloud analysis is NOT_VERIFIED and does not block, end to end."""

    SONAR = "SonarCloud Code Analysis"

    def entry(self, conclusion, typename="CheckRun"):
        if typename == "StatusContext":
            return {"__typename": "StatusContext", "context": self.SONAR, "state": conclusion}
        return {"__typename": typename, "name": self.SONAR, "status": "COMPLETED", "conclusion": conclusion}

    def gh(self, rollup, private=True, mss="UNSTABLE"):
        class Gh(FakeGh):
            def __call__(self_inner, argv):
                if argv[0] == "api" and len(argv) > 3 and argv[2] == "--jq" and argv[3] == ".private":
                    return 0, ("true" if private else "false"), ""
                return super().__call__(argv)

        return Gh(pr=base_pr(statusCheckRollup=rollup, mergeStateStatus=mss))

    def ci(self):
        return {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}

    def test_cancelled_sonar_in_a_private_repo_merges_and_is_reported_not_verified(self):
        self.allow.write_text(json.dumps(allow_doc(required_checks=["ci"])))
        gh = self.gh([self.ci(), self.entry("CANCELLED")])
        code, rec = self.go(gh)
        self.assertEqual(code, 0, rec)
        self.assertEqual(len(gh.merges()), 1)
        self.assertEqual(rec["checks"]["not_verified"], [self.SONAR])
        self.assertEqual(rec["checks"]["ci_class"], "CI_PASS")           # an unavailable analysis never makes the class an exception
        self.assertEqual(rec["checks"]["local_equivalent"], [])

    def test_everything_else_keeps_blocking(self):
        self.allow.write_text(json.dumps(allow_doc(required_checks=["ci"])))
        self.assertRefused(self.gh([self.ci(), self.entry("FAILURE")]), "SonarCloud Code Analysis is FAILURE")
        self.assertRefused(self.gh([self.ci(), self.entry("CANCELLED")], private=False), "SonarCloud Code Analysis is CANCELLED")
        self.assertRefused(self.gh([self.ci(), self.entry("CANCELLED"), self.entry("SUCCESS", "StatusContext")]), "is CANCELLED")
        other = {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "CANCELLED"}
        self.assertRefused(self.gh([self.ci(), self.entry("CANCELLED"), other]), "lint is CANCELLED")
        self.allow.write_text(json.dumps(allow_doc(required_checks=["ci", self.SONAR])))
        self.assertRefused(self.gh([self.ci(), self.entry("CANCELLED")]), "SonarCloud Code Analysis")

    def test_the_privacy_read_is_one_fixed_gh_shape(self):
        self.assertEqual(omr.check_argv(omr.repo_private_argv(REPO)), "repo-private")
        for bad in (["api", "repos/%s" % REPO, "--jq", ".owner"], ["api", "repos/%s" % REPO, "--jq", ".private", "--method", "DELETE"],
                    ["api", "repos/../x", "--jq", ".private"], ["api", "repos/%s" % REPO, "-q", ".private"]):
            with self.assertRaises(RuntimeError):
                omr.check_argv(bad)

    def test_exemption_that_changes_between_reads_refuses(self):
        self.allow.write_text(json.dumps(allow_doc(required_checks=["ci"])))
        gh = self.gh([self.ci(), self.entry("CANCELLED")])
        gh.later = base_pr(statusCheckRollup=[self.ci(), self.entry("FAILURE")], mergeStateStatus="UNSTABLE")
        code, rec = self.go(gh)
        self.assertEqual(code, omr.EXIT_REFUSED, rec)
        self.assertEqual(gh.merges(), [])


if __name__ == "__main__":
    unittest.main()
