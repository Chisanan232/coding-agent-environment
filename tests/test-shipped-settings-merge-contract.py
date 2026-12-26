#!/usr/bin/env python3
"""The shipped .claude/settings.json must not directly allow a risky merge (SPE-548 CE02-T03; known defect SPE-582).

The gate's own permission evaluator (owner-merge-gate.py host_permission) judges each risky merge shape against the shipped file only; it already judges the plain
and the rtk-rewritten spelling of a plain command together (a decision of `allow` needs both), and judges the rtk twin of a plain command inside the call, so only plain commands are passed (`allow` here means "allowed by this file", not "allowed by the host": a user-level ask rule still wins when the files are pooled).
Known gaps are listed with their ticket and must match EXACTLY: a new allow fails the test, and so does a gap that was fixed without removing its entry,
so the list can only shrink.
"""
import json
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location('omg', ROOT / 'scripts/owner-merge-gate.py')
omg = module_from_spec(spec)
spec.loader.exec_module(omg)
SETTINGS = ROOT / '.claude/settings.json'

SHAPES = {
    'admin': 'pr merge 7 --admin',
    'squash': 'pr merge 7 --squash',
    'rebase': 'pr merge 7 --rebase',
    'auto': 'pr merge 7 --auto',
    'merge-unpinned': 'pr merge 7 --merge',
    'rest-merge': 'api repos/o/r/pulls/7/merge -X PUT',      # not allowed today: the shape that proves a NEW allow is caught
}

# shape -> the ticket that owns the fix. The shipped allow rules Bash(gh pr merge:*) and Bash(gh pr *) allow these.
KNOWN_ALLOWED = {shape: 'SPE-582' for shape in ('admin', 'squash', 'rebase', 'auto', 'merge-unpinned')}
# Tool-name allow rules that merge without a shell command (no evaluator for them: the rule text is checked).
KNOWN_ALLOWED_TOOLS = {'mcp__github__merge_pull_request': 'SPE-582'}


class ShippedSettingsMergeContract(unittest.TestCase):
    def test_the_set_of_allowed_risky_merges_is_exactly_the_known_gap_list(self):
        allowed = {shape for shape, tail in SHAPES.items() if omg.host_permission([str(SETTINGS)], 'gh ' + tail) == 'allow'}
        self.assertEqual(allowed - set(KNOWN_ALLOWED), set(), 'a risky merge shape is now allowed by the shipped settings: fix the rule, do not extend the gap list')
        self.assertEqual(set(KNOWN_ALLOWED) - allowed, set(), 'a known gap is fixed: remove it from KNOWN_ALLOWED (the list may only shrink)')

    def test_merge_tools_allowed_by_name_are_exactly_the_known_gap_list(self):
        allow = (json.loads(SETTINGS.read_text()).get('permissions') or {}).get('allow') or []
        found = {rule for rule in allow if isinstance(rule, str) and rule.startswith('mcp__github__') and ('merge' in rule or '*' in rule)}
        self.assertEqual(found - set(KNOWN_ALLOWED_TOOLS), set(), 'a merge tool is now allowed by name')
        self.assertEqual(set(KNOWN_ALLOWED_TOOLS) - found, set(), 'a known tool gap is fixed: remove it from KNOWN_ALLOWED_TOOLS')

    def test_every_known_gap_names_its_ticket(self):
        for owner in list(KNOWN_ALLOWED.values()) + list(KNOWN_ALLOWED_TOOLS.values()):
            self.assertRegex(owner, r'^SPE-[0-9]+$')

    def test_the_evaluator_does_judge_a_shape_the_shipped_file_asks_about(self):
        # Negative control: the same evaluator returns a non-allow answer for the rtk proxy spelling of --admin (the shipped ask rules cover it).
        self.assertEqual(omg.host_permission([str(SETTINGS)], 'rtk proxy gh pr merge 7 --admin'), 'ask')


if __name__ == '__main__':
    unittest.main()
