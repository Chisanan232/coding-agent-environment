#!/usr/bin/env python3
"""Tests for scripts/hold-registry.py (SPE-217): holds with source, scope, owner, expiry and resume condition; nothing deleted; expired holds never block."""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("hold_registry_t", ROOT / "scripts/hold-registry.py")
hr = importlib.util.module_from_spec(spec)
sys.modules["hold_registry_t"] = hr
spec.loader.exec_module(hr)
NOW = 1_800_000_000.0


class Registry(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="holds-", dir=os.environ.get("TMPDIR"))
        patcher = mock.patch.dict(os.environ, {"CAE_HOLDS_DIR": self.dir})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *args, now=NOW):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = hr.main(list(args), now=now)
            except SystemExit as exc:          # argparse refusals (an unknown kind) exit 2
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def add(self, ident="h1", kind="resource", scope="queue/q1", hours="2", **extra):
        args = ["add", "--kind", kind, "--source", "monitor disk-floor 02:54Z", "--scope", scope, "--owner", "NCC", "--resume-condition", "free >= 140 GiB",
                "--id", ident, "--expires-hours", hours]
        return self.run_cli(*args, **extra)

    def test_an_active_hold_blocks_its_scope_and_lists_its_provenance(self):
        self.assertEqual(self.add()[0], 0)
        code, out, _ = self.run_cli("check", "--scope", "queue/q1")
        self.assertEqual(code, 1)
        self.assertIn("free >= 140 GiB", out)
        listed = json.loads(self.run_cli("list")[1].splitlines()[0])
        self.assertEqual((listed["id"], listed["state"], listed["owner"], listed["source"]), ("h1", "active", "NCC", "monitor disk-floor 02:54Z"))

    def test_scope_matching_is_exact_wildcard_or_path_prefix_only(self):
        self.add(scope="queue")
        self.assertEqual(self.run_cli("check", "--scope", "queue/q9")[0], 1)
        self.assertEqual(self.run_cli("check", "--scope", "queue")[0], 1)
        self.assertEqual(self.run_cli("check", "--scope", "queueing")[0], 0)
        self.assertEqual(self.run_cli("check", "--scope", "other")[0], 0)

    def test_an_expired_hold_lapses_by_itself_and_is_rechecked_not_inherited(self):
        self.add(hours="1")
        self.assertEqual(self.run_cli("check", "--scope", "queue/q1", now=NOW + 3 * 3600)[0], 0)
        self.assertEqual(self.run_cli("list", now=NOW + 3 * 3600)[1], "")
        self.assertIn('"state": "expired"', self.run_cli("list", "--all", now=NOW + 3 * 3600)[1])

    def test_every_field_and_a_bounded_expiry_are_required(self):
        base = ["add", "--kind", "resource", "--source", "s", "--scope", "x", "--owner", "o", "--resume-condition", "r"]
        self.assertEqual(self.run_cli(*base)[0], 2)                                            # no expiry
        self.assertEqual(self.run_cli(*base, "--expires-hours", "0")[0], 2)
        self.assertEqual(self.run_cli(*base, "--expires-hours", str(31 * 24))[0], 2)
        self.assertEqual(self.run_cli("add", "--kind", "resource", "--source", " ", "--scope", "x", "--owner", "o", "--resume-condition", "r", "--expires-hours", "1")[0], 2)
        self.assertEqual(self.run_cli("add", "--kind", "bogus", "--source", "s", "--scope", "x", "--owner", "o", "--resume-condition", "r", "--expires-hours", "1")[0], 2)

    def test_an_owner_stop_cannot_carry_an_expiry_so_it_never_lapses_silently(self):
        base = ["add", "--kind", "owner_stop", "--source", "owner", "--scope", "x", "--owner", "owner", "--resume-condition", "owner releases"]
        self.assertEqual(self.run_cli(*base, "--expires-hours", "1")[0], 2)
        self.assertEqual(self.run_cli(*base, "--expires-hours", "1", "--owner-stop")[0], 2)

    def test_the_first_add_of_an_id_wins_even_when_a_later_add_is_appended_directly(self):
        self.run_cli("add", "--kind", "owner_stop", "--source", "owner", "--scope", "x", "--owner", "owner", "--resume-condition", "r", "--no-expiry", "--owner-stop", "--id", "s1")
        hr.append({"event": "add", "id": "s1", "kind": "one_shot", "source": "x", "scope": "x", "owner": "x", "resume_condition": "x", "created": hr.stamp(NOW),
                   "expires": hr.stamp(NOW + 60), "at": hr.stamp(NOW)})
        self.assertEqual(hr.states(NOW + 3600)["s1"]["kind"], "owner_stop")
        self.assertEqual(self.run_cli("check", "--scope", "x", now=NOW + 3600)[0], 1)

    def test_concurrent_adds_of_one_id_record_exactly_one(self):
        import threading
        gate, codes = threading.Barrier(8), []

        def worker():
            gate.wait()
            codes.append(self.add(ident="dup", hours="1")[0])

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(codes), [0] + [2] * 7)
        self.assertEqual(len([e for e in hr.read_events() if e["id"] == "dup"]), 1)

    def test_an_unreadable_ledger_fails_closed_but_an_absent_one_is_simply_empty(self):
        self.assertEqual(self.run_cli("check", "--scope", "x")[0], 0)                          # no ledger yet
        os.mkdir(os.path.join(self.dir, "ledger.jsonl"))                                       # exists but cannot be read as a file
        code, out, _ = self.run_cli("check", "--scope", "x")
        self.assertEqual(code, 1)
        self.assertIn("damaged", out)

    def test_absolute_path_scopes_are_allowed_and_normalised(self):
        self.add(scope="/Users/x/repo/")
        self.assertEqual(self.run_cli("check", "--scope", "/Users/x/repo/sub")[0], 1)
        self.assertEqual(self.run_cli("check", "--scope", "/Users/x/other")[0], 0)
        self.assertEqual(self.run_cli("check", "--scope", "//Users")[0], 2)

    def test_scope_spellings_are_normalised_and_malformed_scopes_are_refused(self):
        self.add(scope="queue/q1/")
        self.assertEqual(self.run_cli("check", "--scope", "queue/q1")[0], 1)
        self.assertEqual(self.run_cli("check", "--scope", " queue/q1/sub/ ")[0], 1)
        for bad in ("", "a/../b", "a//b", "./a"):
            self.assertEqual(self.run_cli("check", "--scope", bad)[0], 2, repr(bad))
        self.assertEqual(self.add(ident="bad", scope="a/../b")[0], 2)

    def test_an_overlong_scope_is_refused_and_an_unreadable_stored_scope_fails_closed(self):
        self.assertEqual(self.add(ident="long", scope="a/" * 200)[0], 2)                          # truncation would widen it to a different scope
        self.assertEqual(self.run_cli("list", "--all")[1], "")
        self.assertEqual(self.add(ident="ok", scope="queue/q1")[0], 0)
        with open(os.path.join(self.dir, "ledger.jsonl"), "a") as handle:                        # a scope written by something other than `add`
            handle.write(json.dumps({"event": "add", "id": "raw", "kind": "resource", "source": "s", "scope": "a/../b", "owner": "o",
                                     "resume_condition": "r", "created": hr.stamp(NOW), "expires": hr.stamp(NOW + 3600), "at": hr.stamp(NOW)}) + "\n")
        code, out, _ = self.run_cli("check", "--scope", "unrelated")
        self.assertEqual(code, 1)
        self.assertIn("unreadable scope", out)

    def test_normalisation_is_idempotent_so_a_stored_scope_matches_what_was_checked(self):
        for bad in ("x /", "* /", "/ /", "a/ b", "a /b"):
            self.assertEqual(self.add(ident="i", scope=bad)[0], 2, repr(bad))
        self.assertEqual(self.add(ident="ok", scope="  a/b/ ")[0], 0)
        stored = json.loads(self.run_cli("list")[1].splitlines()[0])["scope"]
        self.assertEqual((stored, hr.normalise_scope(stored)), ("a/b", "a/b"))

    def test_only_an_explicit_owner_stop_may_have_no_expiry(self):
        base = ["add", "--source", "owner message", "--scope", "x", "--owner", "owner", "--resume-condition", "owner releases it", "--no-expiry"]
        self.assertEqual(self.run_cli(*base, "--kind", "resource")[0], 2)
        self.assertEqual(self.run_cli(*base, "--kind", "owner_stop")[0], 2)                    # missing --owner-stop
        self.assertEqual(self.run_cli(*base, "--kind", "owner_stop", "--owner-stop", "--id", "stop1")[0], 0)
        self.assertEqual(self.run_cli("check", "--scope", "x", now=NOW + 365 * 86400)[0], 1)  # never lapses by itself

    def test_release_appends_an_event_and_deletes_nothing(self):
        self.add()
        self.assertEqual(self.run_cli("release", "--id", "h1", "--reason", "disk recovered", "--by", "NCC")[0], 0)
        self.assertEqual(self.run_cli("check", "--scope", "queue/q1")[0], 0)
        lines = pathlib.Path(self.dir, "ledger.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(l)["event"] for l in lines], ["add", "release"])
        self.assertEqual(self.run_cli("release", "--id", "h1", "--reason", "again", "--by", "NCC")[0], 2)
        self.assertEqual(self.run_cli("release", "--id", "nope", "--reason", "x", "--by", "NCC")[0], 2)
        self.assertEqual(self.run_cli("release", "--id", "h1", "--reason", " ", "--by", "NCC")[0], 2)

    def test_an_owner_stop_or_host_denial_is_released_only_from_a_terminal_and_the_releaser_is_recorded(self):
        for kind in ("owner_stop", "host_denial"):
            ident = "k-" + kind
            extra = ["--no-expiry", "--owner-stop"] if kind == "owner_stop" else ["--expires-hours", "5"]
            self.run_cli("add", "--kind", kind, "--source", "s", "--scope", "x", "--owner", "owner", "--resume-condition", "r", "--id", ident, *extra)
            with mock.patch.object(sys.stdin, "isatty", return_value=False):
                self.assertEqual(self.run_cli("release", "--id", ident, "--reason", "agent says so", "--by", "agent")[0], 2, kind)
            self.assertEqual(self.run_cli("check", "--scope", "x")[0], 1, kind)
            with mock.patch.object(sys.stdin, "isatty", return_value=True):
                self.assertEqual(self.run_cli("release", "--id", ident, "--reason", "owner decided", "--by", "owner")[0], 0, kind)
        holds = hr.states(NOW)
        self.assertEqual(holds["k-owner_stop"]["released_by_claimed"], "owner")      # recorded as a claim, not as verified identity
        self.add(ident="plain")
        self.assertEqual(self.run_cli("release", "--id", "plain", "--reason", "recovered", "--by", "NCC")[0], 0)   # a transient hold needs no terminal
        self.assertEqual(self.run_cli("release", "--id", "k-host_denial", "--reason", "x", "--by", " ")[0], 2)

    def test_a_duplicate_or_malformed_id_is_refused_and_the_ledger_is_private(self):
        self.assertEqual(self.add()[0], 0)
        self.assertEqual(self.add()[0], 2)
        self.assertEqual(self.add(ident="../x")[0], 2)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir, "ledger.jsonl")).st_mode), 0o600)

    def test_a_damaged_ledger_fails_closed_and_text_is_cleaned(self):
        self.add()
        with open(os.path.join(self.dir, "ledger.jsonl"), "a") as handle:
            handle.write("{ not json\n" + json.dumps({"event": "bogus", "id": "x"}) + "\n")
        self.run_cli("add", "--kind", "policy", "--source", "line1\nline2", "--scope", "p", "--owner", "o", "--resume-condition", "r", "--id", "h2", "--expires-hours", "1")
        holds = hr.states(NOW)
        self.assertEqual(sorted(holds), ["h1", "h2"])
        self.assertNotIn("\n", holds["h2"]["source"])
        code, out, _ = self.run_cli("check", "--scope", "anything/else")
        self.assertEqual(code, 1)                                                  # fail CLOSED even for an unrelated scope
        self.assertIn("damaged", out)
        self.assertIn("warning", self.run_cli("list")[2])


if __name__ == "__main__":
    unittest.main()
