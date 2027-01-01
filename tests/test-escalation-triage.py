"""SPE-608: the escalation-triage section of decision-delegation names the proceed and stay-held cases."""
import pathlib
import re
import unittest

SKILL = pathlib.Path(__file__).resolve().parents[1] / ".claude/skills/decision-delegation/SKILL.md"

PROCEED = ["pinned Playwright and Chromium into a scratch venv", "enrol an approved repository", "which security fix enters an RC",
           "loopback default with compatibility tests", "in-scope reversible option"]
HELD = ["Release GO, tag or publish", "emptying Trash or deleting backups", "live infrastructure apply or a production change",
        "a paid runner or service, or credentials", "approving a host permission prompt", "`--admin`, squash, rebase or force push",
        "editing trust config outside the owner-config PR path", "public Cloud Run invoker", "waking a paused project"]


def section():
    text = SKILL.read_text()
    match = re.search(r"## Escalation triage.*?(?=\n## )", text, re.S)
    assert match, "section missing"
    return re.sub(r"\s+", " ", match.group(0))


class EscalationTriage(unittest.TestCase):
    def sentence(self, label):
        body = section()
        start = body.index(label)
        end = body.index("Stay-held examples:") if label == "Proceed examples:" else len(body)
        return body[start:end]

    def test_each_proceed_example_is_listed_as_proceed_and_not_as_held(self):
        proceed, held = self.sentence("Proceed examples:"), self.sentence("Stay-held examples:")
        for item in PROCEED:
            self.assertIn(item, proceed, item)
            self.assertNotIn(item, held, item)

    def test_each_stay_held_example_is_listed_as_held_and_not_as_proceed(self):
        proceed, held = self.sentence("Proceed examples:"), self.sentence("Stay-held examples:")
        for item in HELD:
            self.assertIn(item, held, item)
            self.assertNotIn(item, proceed, item)

    def test_downloads_proceed_only_inside_the_isolation_and_money_limits(self):
        body = section()
        for limit in ("pinned", "isolated environment", "no global overwrite", "no personal browser profile", "paid services, credentials, production"):
            self.assertIn(limit, body)

    def test_the_section_grants_no_permission_and_leaves_gates_alone(self):
        body = section()
        self.assertIn("add no permission and narrow none", body)
        self.assertIn("operator step, not a founder decision", body)
        self.assertIn("Release GO, tag, publish and deploy stay founder-only", body)
        self.assertNotRegex(body, r"(?i)disable (the )?hook|skip (the )?gate")

    def test_absence_of_a_host_rule_never_makes_a_level_two_item_or_a_hold_discretionary(self):
        body = section()
        self.assertIn("Absence of a host rule never makes a Level 2+ item or a recorded hold discretionary", body)
        self.assertIn("no located hold record exists", body)
        self.assertIn("otherwise it stays held with its named basis", body)
        self.assertIn("`curl | bash`", body)
        self.assertIn("while product guarantees and public compatibility are unchanged", body)


if __name__ == "__main__":
    unittest.main()
