#!/usr/bin/env python3
"""SPE-119 smallest slice: the asks-only proxy candidate closes the trusted-allow planner's blockers without any allow."""
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
HOME = "/Users/bryant"
CLOUD = "Lightning-Dust-Mite/codebax-in-browser-cloud"


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wsp = load("wsp_pao", "scripts/workstation-policy.py")
cr = load("cr_pao", "scripts/candidate-rollout.py")
pr = cr.pr


def live_with_ask_first_only():
    """A live file like the Intel one: the merge-scope asks, no proxy asks, no deny."""
    return {"env": {}, "model": "m", "autoMode": {"environment": ["$defaults", "fact"]},
            "permissions": {"allow": ["Bash(gh pr merge:*)", "Bash(rtk gh pr merge:*)", "Bash(ls:*)"], "deny": [],
                            "ask": list(wsp.merge_scope_candidate()["permissions"]["ask"])}}


class Candidate(unittest.TestCase):
    def test_only_the_scoped_asks_and_nothing_else(self):
        c = wsp.proxy_asks_only_candidate()
        full = wsp.proxy_scoped_candidate()["permissions"]
        self.assertEqual(c["permissions"]["ask"], full["ask"])
        self.assertEqual((c["permissions"]["allow"], c["permissions"]["deny"]), ([], []))
        self.assertNotIn("retire_ask", c["permissions"])
        self.assertNotIn("autoMode", c)
        self.assertEqual(wsp.lint_settings(c), [])

    def test_committed_example_equals_the_generator(self):
        ex = json.loads((ROOT / "docs/examples/candidate-settings-proxy-asks-only.example.json").read_text())
        self.assertEqual(ex, wsp.proxy_asks_only_candidate())

    def test_render_flag_is_exclusive(self):
        for other in ("--merge-scope", "--trusted-allow", "--proxy-scoped", "--asks-only"):
            self.assertEqual(wsp.main(["render-settings", "--kind", "personal", "--proxy-asks-only", other]), 3, other)


class Effect(unittest.TestCase):
    def setUp(self):
        saved = os.environ.get("HOME")
        os.environ["HOME"] = HOME
        self.addCleanup(lambda: os.environ.__setitem__("HOME", saved) if saved is not None else os.environ.pop("HOME", None))
        self.d = pathlib.Path(tempfile.mkdtemp(prefix="pao-"))
        self.addCleanup(__import__("shutil").rmtree, self.d, True)

    def plan(self, live, cand):
        (self.d / "l.json").write_text(json.dumps(live))
        (self.d / "c.json").write_text(json.dumps(cand))
        buf = io.StringIO()
        with redirect_stdout(buf):
            cr.main(["plan", "--live", str(self.d / "l.json"), "--candidate", str(self.d / "c.json")])
        return json.loads(buf.getvalue())

    def test_without_it_the_scoped_runner_rule_is_blocked_and_with_it_it_is_not(self):
        live = live_with_ask_first_only()
        narrow = wsp.trusted_allow_candidate(HOME, CLOUD)
        before = self.plan(live, narrow)
        self.assertTrue(before["blocking"])
        self.assertTrue(any("protected wrapped command would not ask" in f for f in before["compat"]))
        asks = wsp.proxy_asks_only_candidate()
        p = self.plan(live, asks)
        self.assertFalse(p["blocking"], p["compat"])
        self.assertEqual((len(p["report"]["asks_added"]) > 0, p["report"]["allow_added"]), (True, []))
        merged = cr.merge(live, asks)[0]
        after = self.plan(merged, narrow)
        self.assertFalse(after["blocking"], after["compat"])
        self.assertEqual(after["report"]["allow_added"], [wsp.trusted_runner_rule(HOME, CLOUD)])

    def test_protected_wrapped_commands_ask_and_nothing_gains_an_allow(self):
        live = live_with_ask_first_only()
        merged = cr.merge(live, wsp.proxy_asks_only_candidate())[0]["permissions"]
        for cmd in pr.PROXY_PROTECTED_COMMANDS:
            self.assertEqual(pr.static_decision(cmd, merged), "ask", cmd)
        self.assertEqual(merged["allow"], live["permissions"]["allow"])
        self.assertEqual(merged["deny"], live["permissions"]["deny"])
        for ask in live["permissions"]["ask"]:
            self.assertIn(ask, merged["ask"])


if __name__ == "__main__":
    unittest.main()
