#!/usr/bin/env python3
"""Differential test: the gate verdict for every input that does NOT carry a maintenance-exception record is frozen (ADR-0024, PR 3).

tests/fixtures/owner-merge-gate-existing-verdicts.json was generated from the gate BEFORE the maintenance exception existed
(PR 1 head 0617ebb) over the corpus below. Regenerating it is a deliberate act that changes approved gate behaviour:
  python3 tests/test-owner-merge-gate-maintenance-diff.py --regen
The only fact the corpus ignores is the advisory `non_exempt_paths_touched`, which PR 3 adds and which never changes a verdict.
"""
import importlib.util
import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
GOLDEN = ROOT / "tests/fixtures/owner-merge-gate-existing-verdicts.json"
ADVISORY = {"non_exempt_paths_touched"}


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pm = _load("pm_for_diff", "tests/test-pr-merge-policy.py")
omg, base = pm.omg, pm.base
CANON = "OWNER-MERGE-REVIEW head=%s verdict=PASS blocking=0 reviewer=claude-independent-agent" % pm.HEAD
PROV = "OWNER-MERGE-PROVENANCE head=%s reviewer=claude-independent-agent harness=claude session=run-1234" % pm.HEAD
MINE = {"login": pm.ME}
RED = [{"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}]
THREAD = [{"isResolved": False, "isOutdated": False}]


def corpus():
    """name -> zero-argument factory of a fresh fake (the fakes are stateful)."""
    def a(**o):
        return lambda: pm.Fake(**o)

    def b(**o):
        return lambda: pm.bot(**o)

    def b_files(files, **o):
        def make():
            f = pm.bot(**o)
            f.pr["files"] = files
            return f
        return make

    def c(**o):
        return lambda: pm.third_party(**o)

    wf = [{"path": ".github/workflows/ci.yml"}]
    return {
        "A pass": a(), "A review required": a(reviewDecision="REVIEW_REQUIRED"), "A blocked": a(mergeStateStatus="BLOCKED"),
        "A behind": a(behind=2), "A threads": a(threads=THREAD), "A ci red": a(statusCheckRollup=RED), "A stale review": a(headRefOid="b" * 40),
        "A no review": a(comments=[]), "A self reviewer": a(comments=[{"author": MINE, "body": base.REVIEW.replace("independent-agent-1", "self")}]),
        "A canonical reviewer + provenance": a(comments=[{"author": MINE, "body": CANON + "\n" + PROV}]),
        "A workflow files": lambda: _with_files(pm.Fake(), wf), "A conflicting": a(mergeable="CONFLICTING"),
        "A draft": a(isDraft=True), "A changes requested": a(reviewDecision="CHANGES_REQUESTED"),
        "B waits": b(), "B approved": b(reviews=[pm.approval()]), "B stale approval": b(reviews=[pm.approval(oid="c" * 40)]),
        "B stranger approval": b(reviews=[pm.approval("stranger")]),
        "B review required unapproved": b(reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED"),
        "B review required approved": b(reviews=[pm.approval()], reviewDecision="REVIEW_REQUIRED"),
        "B blocked": b(mergeStateStatus="BLOCKED"), "B behind": b(behind=1), "B threads": b(threads=THREAD),
        "B ci red": b(statusCheckRollup=RED), "B ci pending": b(statusCheckRollup=[{"name": "ci", "status": "IN_PROGRESS"}]),
        "B no ci": b(statusCheckRollup=[]), "B no review": b(comments=[]),
        "B canonical reviewer + provenance": b(comments=[{"author": MINE, "body": CANON + "\n" + PROV}]),
        "B canonical reviewer, no provenance": b(comments=[{"author": MINE, "body": CANON}]),
        "B lockfile only": b_files([{"path": "package-lock.json"}]),
        "B pyproject": b_files([{"path": "pyproject.toml"}, {"path": "uv.lock"}]),
        "B out of scope": b_files([{"path": "package.json"}, {"path": "src/x.py"}]),
        "B non-exempt package.json": b_files([{"path": ".github/actions/x/package.json"}, {"path": "package-lock.json"}]),
        "B workflow": b_files([{"path": "package.json"}] + wf),
        "B human commit": b(commits=[{"authors": [{"login": "dependabot[bot]"}]}, {"authors": [{"login": "mallory"}]}]),
        "B cross repo": b(isCrossRepository=True), "B renovate": lambda: _renovate(),
        "B human lookalike": lambda: _lookalike(),
        "C waits": c(), "C approved": c(reviews=[pm.approval()]), "C stale approval": c(reviews=[pm.approval(oid="c" * 40)]),
        "C ci red": c(reviews=[pm.approval()], statusCheckRollup=RED),
        "unverified author": a(author=None),
    }


def _with_files(fake, files):
    fake.pr["files"] = files
    return fake


def _renovate():
    f = pm.bot("renovate[bot]")
    f.pr.update(headRefName="renovate/lodash-4.x", commits=[{"authors": [{"login": "renovate[bot]"}]}])
    return f


def _lookalike():
    f = pm.bot()
    f.pr["author"] = {"login": "dependabot[bot]", "is_bot": False}
    return f


def snapshot(name, make):
    fake = make()
    try:
        verdict, reasons, facts = omg.evaluate(fake, pm.REPO, 7, pm.OWNERS)
    except Exception as e:  # an exception is part of the frozen behaviour too
        return {"error": type(e).__name__ + ": " + str(e)[:120]}
    facts = {k: v for k, v in facts.items() if k not in ADVISORY}
    return {"verdict": verdict, "reasons": reasons, "facts": json.loads(json.dumps(facts, sort_keys=True, default=str)),
            "decision": omg.decide(verdict, reasons, facts, "allow")}


def snapshots():
    return {name: json.loads(json.dumps(snapshot(name, make), sort_keys=True, default=str)) for name, make in corpus().items()}


class ExistingVerdictsUnchanged(unittest.TestCase):
    def test_corpus_is_large_and_covers_every_class(self):
        names = list(corpus())
        self.assertGreaterEqual(len(names), 40)
        self.assertTrue(all(any(n.startswith(p) for n in names) for p in ("A ", "B ", "C ", "unverified")))

    def test_every_existing_input_keeps_its_verdict_reasons_facts_and_decision(self):
        golden = json.loads(GOLDEN.read_text())
        current = snapshots()
        self.assertEqual(sorted(golden), sorted(current))
        for name in golden:
            with self.subTest(name):
                self.assertEqual(current[name], golden[name])

    def test_the_advisory_fact_is_the_only_new_output_and_only_where_a_non_exempt_path_is_touched(self):
        golden = json.loads(GOLDEN.read_text())
        seen = 0
        for name, make in corpus().items():
            fake = make()
            try:
                _, _, facts = omg.evaluate(fake, pm.REPO, 7, pm.OWNERS)
            except Exception:
                continue
            extra = set(facts) - set(golden[name]["facts"])
            files = fake.pr.get("files") or []
            expected = {"non_exempt_paths_touched"} if omg.non_exempt_paths(files) and facts.get("class") in ("A", "B") else set()
            with self.subTest(name):
                self.assertEqual(extra, expected)
            seen += bool(expected)
        self.assertGreaterEqual(seen, 2)  # the corpus does exercise class A and class B with a workflow file

    def test_golden_is_not_vacuous(self):
        golden = json.loads(GOLDEN.read_text())
        self.assertEqual({v.get("verdict") for v in golden.values()} >= {"PASS", "WAIT", "REFUSE"}, True)
        self.assertIn("AWAITING_BOT_APPROVAL", json.dumps(golden["B waits"]))


if __name__ == "__main__":
    if "--regen" in sys.argv:
        GOLDEN.write_text(json.dumps(snapshots(), indent=1, sort_keys=True) + "\n")
        print("wrote", GOLDEN)
    else:
        unittest.main()
