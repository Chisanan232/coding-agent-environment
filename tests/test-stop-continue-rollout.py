#!/usr/bin/env python3
"""Tests for scripts/stop-continue-rollout.py (SPE-217) against disposable settings files only; the live settings path is never read or written."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("stop_rollout_t", ROOT / "scripts/stop-continue-rollout.py")
ro = importlib.util.module_from_spec(spec)
sys.modules["stop_rollout_t"] = ro
spec.loader.exec_module(ro)

SETTINGS = {
    "permissions": {"allow": ["Bash(ls *)"], "deny": ["Bash(rm -rf /)"]},
    "autoMode": {"environment": ["x"]},
    "hooks": {
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "rtk hook"}]}],
        "Stop": [{"hooks": [{"type": "command", "command": "fornax-hook-claude stop"}]}, {"hooks": [{"type": "command", "command": "libra-governor stop"}]}],
    },
    "statusLine": {"type": "command", "command": "python3 statusline.py"},
}


def sha(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


class Rollout(unittest.TestCase):
    def setUp(self):
        base = tempfile.mkdtemp(prefix="stop-rollout-", dir=os.environ.get("TMPDIR"))
        self.base = pathlib.Path(base)
        self.settings = self.base / "settings.json"
        self.settings.write_text(json.dumps(SETTINGS, indent=2) + "\n")
        os.chmod(self.settings, 0o600)
        self.hooks, self.backups = self.base / "hooks", self.base / "backups"
        self.hook_sha = hashlib.sha256(ro.HOOK_SRC.read_bytes()).hexdigest()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ro.main([*args])
        return code, out.getvalue(), err.getvalue()

    def common(self):
        return ["--settings", str(self.settings), "--hooks-dir", str(self.hooks)]

    def apply(self, settings_sha=None, hook_sha=None):
        return self.run_cli("apply", *self.common(), "--backups", str(self.backups), "--expect-settings-sha", settings_sha or sha(self.settings),
                            "--expect-hook-sha", hook_sha or self.hook_sha)

    def receipt(self):
        return sorted(self.backups.glob("stop-continue-receipt-*.json"))[-1]

    def test_plan_writes_nothing_and_reports_the_hashes(self):
        before = self.settings.read_bytes()
        code, out, _ = self.run_cli("plan", *self.common())
        self.assertEqual(code, 0)
        self.assertIn(sha(self.settings), out)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertFalse(self.hooks.exists())

    def test_apply_appends_one_stop_group_and_changes_nothing_else(self):
        before = json.loads(self.settings.read_text())
        code, out, err = self.apply()
        self.assertEqual(code, 0, err)
        after = json.loads(self.settings.read_text())
        self.assertEqual(after["permissions"], before["permissions"])
        self.assertEqual(after["autoMode"], before["autoMode"])
        self.assertEqual(after["statusLine"], before["statusLine"])
        self.assertEqual(after["hooks"]["PreToolUse"], before["hooks"]["PreToolUse"])
        self.assertEqual(after["hooks"]["Stop"][:2], before["hooks"]["Stop"])                    # existing Stop groups kept, in order
        self.assertEqual(len(after["hooks"]["Stop"]), 3)
        self.assertIn("stop-continue.py", after["hooks"]["Stop"][2]["hooks"][0]["command"])
        self.assertEqual(stat.S_IMODE(os.stat(self.settings).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.hooks / "stop-continue.py").st_mode), 0o755)
        self.assertIn("NOT_VERIFIED: activation", out)

    def test_apply_refuses_a_stale_hash_and_an_existing_install(self):
        self.assertEqual(self.apply(settings_sha="0" * 64)[0], 2)
        self.assertEqual(self.apply(hook_sha="1" * 64)[0], 2)
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(self.apply()[0], 2)                                                      # already installed
        self.assertEqual(len([g for g in json.loads(self.settings.read_text())["hooks"]["Stop"] if ro.ours(g)]), 1)

    def test_apply_never_overwrites_a_different_file_at_the_hook_destination(self):
        self.hooks.mkdir()
        (self.hooks / "stop-continue.py").write_text("# someone else's file\n")
        before = self.settings.read_bytes()
        self.assertEqual(self.apply()[0], 2)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual((self.hooks / "stop-continue.py").read_text(), "# someone else's file\n")

    def test_the_backup_is_exact_and_verify_reports_install_state_only(self):
        original = self.settings.read_bytes()
        self.apply()
        receipt = json.loads(self.receipt().read_text())
        self.assertEqual(pathlib.Path(receipt["settings_backup"]).read_bytes(), original)
        self.assertEqual(stat.S_IMODE(os.stat(receipt["settings_backup"]).st_mode), 0o600)
        code, out, _ = self.run_cli("verify", *self.common())
        self.assertEqual(code, 0)
        self.assertIn("Activation NOT_VERIFIED", out)

    def test_verify_fails_when_the_hook_is_missing_changed_or_duplicated(self):
        self.apply()
        (self.hooks / "stop-continue.py").write_text("# tampered\n")
        self.assertEqual(self.run_cli("verify", *self.common())[0], 1)

    def test_rollback_restores_the_settings_and_moves_the_installed_hook_aside(self):
        original = self.settings.read_bytes()
        self.apply()
        code, out, err = self.run_cli("rollback", "--receipt", str(self.receipt()))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.settings.read_bytes(), original)
        self.assertFalse((self.hooks / "stop-continue.py").exists())
        self.assertTrue([n for n in os.listdir(self.hooks) if ".removed-" in n])                 # moved aside, never deleted

    def test_rollback_refuses_to_overwrite_later_edits(self):
        self.apply()
        doc = json.loads(self.settings.read_text())
        doc["env"] = {"LATER": "edit"}
        self.settings.write_text(json.dumps(doc, indent=2) + "\n")
        edited = self.settings.read_bytes()
        self.assertEqual(self.run_cli("rollback", "--receipt", str(self.receipt()))[0], 2)
        self.assertEqual(self.settings.read_bytes(), edited)

    def test_a_settings_file_changed_between_plan_and_apply_is_refused(self):
        planned = sha(self.settings)
        doc = json.loads(self.settings.read_text())
        doc["env"] = {"A": "b"}
        self.settings.write_text(json.dumps(doc, indent=2) + "\n")
        self.assertEqual(self.apply(settings_sha=planned)[0], 2)

    def test_a_settings_file_with_no_stop_event_gets_one_and_the_defaults_never_point_at_a_test_path(self):
        doc = {"permissions": {"allow": []}}
        self.settings.write_text(json.dumps(doc, indent=4))
        self.assertEqual(self.apply()[0], 0)
        after = json.loads(self.settings.read_text())
        self.assertEqual(list(after["hooks"]), ["Stop"])
        self.assertNotIn(str(self.base), json.dumps(ro.group_for("/Users/x/.claude/hooks")))
        self.assertEqual(str(ro.LIVE), os.path.expanduser("~/.claude/settings.json"))           # the default is the live path; tests always pass --settings


    def test_a_symlinked_settings_file_is_refused_not_replaced(self):
        real = self.base / "real.json"
        real.write_text(self.settings.read_text())
        self.settings.unlink()
        self.settings.symlink_to(real)
        code, _, err = self.apply(settings_sha=sha(real))
        self.assertEqual(code, 2)
        self.assertIn("symlink", err)
        self.assertTrue(self.settings.is_symlink())

    def test_malformed_or_wrongly_typed_settings_are_refused_not_a_traceback(self):
        for text in ("{not json", "[]", json.dumps({"hooks": None}), json.dumps({"hooks": {"Stop": "x"}})):
            self.settings.write_text(text)
            code, _, err = self.apply()
            self.assertEqual(code, 2, text)
            self.assertIn("refused", err)
            self.assertEqual(self.settings.read_text(), text)

    def test_a_file_that_would_be_reformatted_needs_an_explicit_accept(self):
        self.settings.write_text('{"permissions": {"allow": ["a", "b"]}, "hooks": {}}\n')
        code, out, _ = self.run_cli("plan", *self.common())
        self.assertIn("REFORMATS", out)
        code, _, err = self.apply()
        self.assertEqual(code, 2)
        self.assertIn("--accept-reformat", err)
        code, _, _ = self.run_cli("apply", *self.common(), "--backups", str(self.backups), "--expect-settings-sha", sha(self.settings),
                                  "--expect-hook-sha", self.hook_sha, "--accept-reformat")
        self.assertEqual(code, 0)

    def test_the_command_is_absolute_and_quoted_and_a_failed_settings_write_still_leaves_a_receipt(self):
        spaced = self.base / "my hooks"
        self.assertIn("'", ro.group_for(str(spaced))["hooks"][0]["command"])
        before = self.settings.read_bytes()
        real = ro.replace_atomic
        ro.replace_atomic = lambda *a, **k: (_ for _ in ()).throw(OSError("disk full"))
        try:
            code, _, err = self.apply()
        finally:
            ro.replace_atomic = real
        self.assertEqual(code, 2)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertTrue(list(self.backups.glob("stop-continue-receipt-*.json")))


if __name__ == "__main__":
    unittest.main()
