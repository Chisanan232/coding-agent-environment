#!/usr/bin/env python3
"""SPE-215: a read-only monitor notice when a queue waiter runs a heavy-run or la-cargo that differs from the deployed one."""
import importlib.util
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("mon_stale", ROOT / "scripts/admission-monitor.py")
mon = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mon)


def entry(qid, state="QUEUED", pid=None, holder=None):
    e = {"id": qid, "state": state}
    if pid is not None:
        e["waiter"] = {"pid": pid, "start_token": "t"}
    if holder is not None:
        e["holder"] = {"pid": holder, "start_token": "t"}
    return e


class Probe(unittest.TestCase):
    def table(self, rows):
        """rows: pid -> (ppid, argv). Returns command and cwd probes over that fake process table."""
        calls = {"cwd": []}

        def command(pid):
            return rows.get(pid)

        def cwd(pid):
            calls["cwd"].append(pid)
            return rows[pid][2] if len(rows[pid]) > 2 else None
        return command, cwd, calls

    def test_script_token_rules(self):
        tok = mon.waiter_script_token
        self.assertEqual(tok(["/x/heavy-run", "--label", "a"]), "/x/heavy-run")
        self.assertEqual(tok(["python3", "-u", "-B", "scripts/la-cargo"]), "scripts/la-cargo")
        self.assertEqual(tok(["bash", "/a/heavy-run"]), "/a/heavy-run")
        for argv in ([], ["python3", "-c", "heavy-run"], ["python3", "x.py", "heavy-run"], ["vim", "heavy-run-notes.md"],
                     ["python3", "-m", "heavy-run"], ["python3"]):
            self.assertIsNone(tok(argv), argv)

    def test_a_queued_entry_is_found_through_its_waiter_pid_and_a_relative_script_through_the_cwd(self):
        command, cwd, calls = self.table({50: (1, ["python3", "scripts/heavy-run", "--label", "x"], "/work/cae-main")})
        found = mon.waiter_script_probe([entry("q1", pid=50)], command=command, cwd=cwd)
        self.assertEqual(found, {"q1": ("heavy-run", "/work/cae-main/scripts/heavy-run")})
        self.assertEqual(calls["cwd"], [50])

    def test_a_claimed_entry_walks_up_from_the_holder_to_the_waiting_wrapper(self):
        command, cwd, _ = self.table({
            70: (60, ["cargo", "test"]), 60: (55, ["bash", "run.sh"]),
            55: (1, ["/usr/bin/python3", "/Users/x/cae/scripts/la-cargo", "--", "cargo"])})
        found = mon.waiter_script_probe([entry("q2", "CLAIMED", holder=70)], command=command, cwd=cwd)
        self.assertEqual(found, {"q2": ("la-cargo", "/Users/x/cae/scripts/la-cargo")})

    def test_other_files_flags_and_unrelated_processes_are_not_waiters(self):
        command, cwd, _ = self.table({
            10: (1, ["vim", "heavy-run-notes.md"]), 11: (1, ["python3", "-c", "heavy-run"]), 12: (1, ["sleep", "5"])})
        entries = [entry("q1", pid=10), entry("q2", pid=11), entry("q3", pid=12), entry("q4", pid=99999)]
        self.assertEqual(mon.waiter_script_probe(entries, command=command, cwd=cwd), {})

    def test_released_entries_and_a_bounded_ancestry_are_not_probed(self):
        command, cwd, _ = self.table({n: (n + 1, ["x"]) for n in range(2, 40)})
        self.assertEqual(mon.waiter_script_probe([entry("q1", "RELEASED", pid=2)], command=command, cwd=cwd), {})
        seen = []
        mon.waiter_script_probe([entry("q1", pid=2)], command=lambda p: seen.append(p) or (p + 1, ["x"]), cwd=cwd)
        self.assertEqual(len(seen), mon.WAITER_ANCESTORS)

    def test_the_probe_stops_at_its_time_budget(self):
        ticks = iter(range(0, 1000))
        command, cwd, _ = self.table({50: (1, ["python3", "/a/heavy-run"])})
        found = mon.waiter_script_probe([entry("q1", pid=50)], budget_s=2, command=command, cwd=cwd, mono=lambda: next(ticks) * 5)
        self.assertEqual(found, {})

    def test_a_failing_probe_means_no_entry_not_a_failed_tick(self):
        def boom(pid):
            raise subprocess.SubprocessError("ps")
        self.assertEqual(mon.waiter_script_probe([entry("q1", pid=50)], command=boom), {})
        env = type("E", (), {"waiter_scripts": staticmethod(lambda entries: 1 / 0)})()
        self.assertEqual(mon.stale_waiters(env, [entry("q1", pid=50)]), [])


class Notices(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.deployed = self.root / "deployed"
        self.deployed.mkdir()
        (self.deployed / "heavy-run").write_text("deployed bytes\n")
        (self.deployed / "la-cargo").write_text("deployed cargo\n")

    def copy(self, name, text):
        d = self.root / ("copy-" + name + str(len(list(self.root.iterdir()))))
        d.mkdir()
        (d / name).write_text(text)
        return str(d / name)

    def test_a_waiter_on_a_different_script_gets_one_status_line_naming_entry_script_and_directory(self):
        stale = self.copy("heavy-run", "old bytes\n")
        out = mon.stale_waiter_notices({"q9": ("heavy-run", stale)}, str(self.deployed))
        self.assertEqual(len(out), 1)
        self.assertIn("q9 waiter runs a heavy-run that differs from the deployed one", out[0])
        self.assertIn(os.path.dirname(stale), out[0])

    def test_no_notice_for_the_deployed_file_a_symlink_to_it_or_an_identical_copy(self):
        link = self.root / "link"
        link.mkdir()
        (link / "heavy-run").symlink_to(self.deployed / "heavy-run")
        same = self.copy("la-cargo", "deployed cargo\n")
        found = {"q1": ("heavy-run", str(self.deployed / "heavy-run")), "q2": ("heavy-run", str(link / "heavy-run")), "q3": ("la-cargo", same)}
        self.assertEqual(mon.stale_waiter_notices(found, str(self.deployed)), [])

    def test_an_unreadable_script_gives_no_notice(self):
        self.assertEqual(mon.stale_waiter_notices({"q1": ("heavy-run", str(self.root / "gone" / "heavy-run"))}, str(self.deployed)), [])

    def test_the_list_is_bounded_and_the_overflow_is_counted(self):
        found = {f"q{n:03d}": ("heavy-run", self.copy("heavy-run", f"v{n}\n")) for n in range(12)}
        out = mon.stale_waiter_notices(found, str(self.deployed))
        self.assertEqual(len(out), mon.NOTICE_LIST_MAX + 1)
        self.assertIn("4 more waiters run a non-deployed script", out[-1])

    def test_a_fifo_a_huge_file_or_a_symlinked_last_component_is_never_read_blockingly_or_fully(self):
        fifo_dir = self.root / "fifo"
        fifo_dir.mkdir()
        os.mkfifo(fifo_dir / "heavy-run")
        big = self.root / "big"
        big.mkdir()
        (big / "heavy-run").write_bytes(b"x" * (mon.WAITER_SCRIPT_MAX_BYTES + 1))
        link = self.root / "lnk"
        link.mkdir()
        (link / "heavy-run").symlink_to(self.deployed / "heavy-run")
        found = {"q1": ("heavy-run", str(fifo_dir / "heavy-run")), "q2": ("heavy-run", str(big / "heavy-run"))}
        started = time.monotonic()
        self.assertEqual(mon.stale_waiter_notices(found, str(self.deployed)), [])      # would hang on the FIFO if it were read
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(mon.stale_waiter_notices({"q3": ("heavy-run", str(self.deployed / "heavy-run"))}, str(big)), [])      # a huge deployed file too
        with self.assertRaises(OSError):      # O_NOFOLLOW: the digest refuses a symlink in the last component (the caller treats OSError as no notice)
            mon._script_digest(str(link / "heavy-run"))
        self.assertEqual(mon.stale_waiter_notices({"q4": ("heavy-run", str(link / "heavy-run"))}, str(self.deployed)), [])

    def test_the_default_probe_calls_get_a_timeout_that_cannot_outlive_the_budget(self):
        seen = []
        real = mon.subprocess.run
        mon.subprocess.run = lambda *a, **k: seen.append(k["timeout"]) or subprocess.CompletedProcess(a, 1, "", "")
        try:
            mon.waiter_script_probe([entry("q1", pid=50)], budget_s=1)
        finally:
            mon.subprocess.run = real
        self.assertTrue(seen and all(0.5 <= t <= 1.0 for t in seen), seen)

    def test_one_entry_without_an_id_does_not_hide_the_others(self):
        rows = {50: (1, ["python3", "/a/heavy-run"])}
        found = mon.waiter_script_probe([{"state": "QUEUED", "waiter": {"pid": 50}}, entry("q2", pid=50)], command=lambda p: rows.get(p))
        self.assertEqual(found, {"q2": ("heavy-run", "/a/heavy-run")})

    def test_nothing_from_the_command_line_reaches_a_notice(self):
        command = lambda pid: (1, ["python3", self.copy("heavy-run", "old\n"), "--token", "ghp_SECRETSECRETSECRET1234"])  # noqa: E731
        found = mon.waiter_script_probe([entry("q1", pid=7)], command=command)
        self.assertNotIn("ghp_", " ".join(mon.stale_waiter_notices(found, str(self.deployed))))


@unittest.skipUnless(os.path.exists("/usr/sbin/lsof") and os.path.exists("/bin/ps"), "needs ps and lsof")
class RealProcess(unittest.TestCase):
    def test_a_real_waiter_process_started_with_a_relative_script_is_found_through_ps_and_lsof(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.realpath(d)
            script = pathlib.Path(root) / "scripts" / "heavy-run"
            script.parent.mkdir()
            script.write_text("import time\ntime.sleep(30)\n")
            proc = subprocess.Popen([sys.executable, "scripts/heavy-run"], cwd=root, stdin=subprocess.DEVNULL)
            try:
                time.sleep(0.5)
                found = mon.waiter_script_probe([entry("q1", pid=proc.pid)])
                self.assertEqual(found, {"q1": ("heavy-run", str(script))})
                deployed = pathlib.Path(root) / "deployed"
                deployed.mkdir()
                (deployed / "heavy-run").write_text("other\n")
                self.assertEqual(len(mon.stale_waiter_notices(found, str(deployed))), 1)
            finally:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    unittest.main()
