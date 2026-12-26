#!/usr/bin/env python3
"""Tests for scripts/wake_binding.py (SPE-217): wakes bound to host, session, task, SHA, route generation and the real producer.

Pure functions plus the consume markers under a fresh temp directory (retained, never deleted).
"""
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("wake_binding_t", ROOT / "scripts/wake_binding.py")
wb = importlib.util.module_from_spec(spec)
sys.modules["wake_binding_t"] = wb
spec.loader.exec_module(wb)

SHA = "a" * 40
START = "Sat Dec 26 12:00:00 2026"


def record(**kw):
    base = dict(host="m3-max", repo="Chisanan232/fornax-core", session="sess-1", task="pr-445", sha=SHA, producer_pid=4242, producer_start=START, wrapper_pid=4100, generation=1, stall_s=600)
    base.update(kw)
    return wb.new_wake(**base)


def obs(**kw):
    base = {"host": "m3-max", "repo": "Chisanan232/fornax-core", "session": "sess-1", "task": "pr-445", "sha": SHA, "generation": 1,
            "producer": {"pid": 4242, "alive": True, "start_token": START}, "progress": {"idle_s": 5}}
    base.update(kw)
    return base


def gone(**kw):
    kw.setdefault("producer", {"pid": 4242, "alive": False})
    return obs(progress=None, **kw)


class Verdicts(unittest.TestCase):
    def test_a_live_producer_with_progress_is_running_and_does_not_fire(self):
        v = wb.evaluate(record(), obs())
        self.assertEqual((v["state"], v["fire"]), ("RUNNING", False))

    def test_a_silent_stall_fires_a_stall_notice_not_completion(self):
        v = wb.evaluate(record(), obs(progress={"idle_s": 601}))
        self.assertEqual((v["state"], v["fire"]), ("STALLED", True))
        self.assertEqual(wb.evaluate(record(stall_s=0), obs(progress={"idle_s": 99999}))["state"], "RUNNING")   # no window: never a stall

    def test_the_producers_exit_receipt_decides_pass_or_fail(self):
        ok = wb.evaluate(record(), gone(exit={"pid": 4242, "start_token": START, "code": 0}))
        bad = wb.evaluate(record(), gone(exit={"pid": 4242, "start_token": START, "code": 3}))
        self.assertEqual((ok["state"], ok["fire"], ok["exit_code"]), ("EXITED_OK", True, 0))
        self.assertEqual((bad["state"], bad["fire"], bad["exit_code"]), ("EXITED_FAIL", True, 3))

    def test_a_wrapper_status_is_not_exit_evidence(self):
        # the wrapper exited 0 and nothing observed the producer: not verified, and nothing fires
        v = wb.evaluate(record(), obs(producer={"pid": 4242, "alive": None}, wrapper={"pid": 4100, "alive": False, "code": 0}))
        self.assertEqual((v["state"], v["fire"]), ("NOT_VERIFIED", False))
        # the wrapper is gone but the producer still runs
        self.assertEqual(wb.evaluate(record(), obs(wrapper={"pid": 4100, "alive": False, "code": 0}))["state"], "RUNNING")

    def test_a_receipt_for_another_pid_or_start_token_does_not_count(self):
        for receipt in ({"pid": 9999, "start_token": START, "code": 0}, {"pid": 4242, "start_token": "Sat Dec 26 13:00:00 2026", "code": 0},
                        {"pid": 4242, "start_token": START, "code": True}, {"pid": 4242, "start_token": START}):
            v = wb.evaluate(record(), gone(exit=receipt))
            self.assertEqual((v["state"], v["fire"]), ("EXITED_UNKNOWN", True), receipt)
            self.assertNotEqual(v["state"], "EXITED_OK")

    def test_gone_without_a_code_fires_only_as_unverified(self):
        v = wb.evaluate(record(), gone())
        self.assertEqual((v["state"], v["exit_code"]), ("EXITED_UNKNOWN", None))
        q = wb.evaluate(record(), gone(queue_release={"holder_pid": 4242, "holder_start_token": START, "evidence": "holder-exited", "holder_alive": False}))
        self.assertEqual(q["state"], "EXITED_UNKNOWN")
        self.assertFalse(q["exit_code"] is not None)

    def test_pid_reuse_is_not_our_producer(self):
        v = wb.evaluate(record(), obs(producer={"pid": 4242, "alive": True, "start_token": "Sat Dec 26 14:00:00 2026"}))
        self.assertEqual((v["state"], v["fire"]), ("NOT_VERIFIED", False))

    def test_an_unobserved_producer_never_fires(self):
        v = wb.evaluate(record(), obs(producer={}))
        self.assertEqual((v["state"], v["fire"]), ("NOT_VERIFIED", False))

    def test_no_bound_producer_identity_never_fires(self):
        self.assertEqual(wb.evaluate(record(producer_pid=None), gone())["state"], "NOT_VERIFIED")
        self.assertEqual(wb.evaluate(record(producer_start=""), gone())["state"], "NOT_VERIFIED")


class Targets(unittest.TestCase):
    def test_a_wake_for_another_host_session_task_or_sha_never_fires(self):
        for key, value in (("host", "intel"), ("repo", "Chisanan232/fornax-cloud"), ("session", "sess-2"), ("task", "pr-446"), ("sha", "b" * 40)):
            v = wb.evaluate(record(), gone(**{key: value}, exit={"pid": 4242, "start_token": START, "code": 0}))
            self.assertEqual((v["state"], v["fire"]), ("WRONG_TARGET", False), key)

    def test_an_oss_event_never_wakes_a_cloud_session(self):
        """Synthetic: a completed producer in the OSS repository (core) must not fire a wake bound to the Cloud repository, even with a valid exit receipt
        for the same pid, session name and SHA text."""
        cloud = record(repo="Chisanan232/fornax-cloud")
        oss_event = gone(exit={"pid": 4242, "start_token": START, "code": 0})           # observation comes from the OSS repo (the default fixture repo)
        v = wb.evaluate(cloud, oss_event)
        self.assertEqual((v["state"], v["fire"]), ("WRONG_TARGET", False))
        self.assertIn("repo", v["reason"])
        self.assertEqual(wb.evaluate(record(), oss_event)["state"], "EXITED_OK")         # the matching OSS record still fires
        self.assertEqual(wb.evaluate(cloud, dict(oss_event, repo="Chisanan232/fornax-cloud"))["state"], "EXITED_OK")

    def test_a_stale_trigger_after_a_route_change_is_ignored_and_the_new_one_fires(self):
        old = record(generation=1)
        new = record(generation=2, producer_pid=5151, producer_start="Sat Dec 26 15:00:00 2026", route="external:/Volumes/x/target")
        now_obs = obs(generation=2, producer={"pid": 5151, "alive": False}, progress=None, exit={"pid": 5151, "start_token": "Sat Dec 26 15:00:00 2026", "code": 0})
        self.assertEqual(wb.evaluate(old, now_obs)["state"], "STALE")
        self.assertFalse(wb.evaluate(old, now_obs)["fire"])
        self.assertEqual(wb.evaluate(new, now_obs)["state"], "EXITED_OK")
        self.assertNotEqual(old["id"], new["id"])


class Delivery(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="wake-binding-", dir=os.environ.get("TMPDIR"))

    def test_a_wake_fires_once_and_the_duplicate_is_consumed(self):
        o = gone(exit={"pid": 4242, "start_token": START, "code": 0})
        first, second = wb.deliver(record(), o, self.dir), wb.deliver(record(), o, self.dir)
        self.assertEqual((first["state"], first["fire"]), ("EXITED_OK", True))
        self.assertEqual((second["state"], second["fire"]), ("CONSUMED", False))

    def test_concurrent_deliveries_fire_exactly_once(self):
        o = gone(exit={"pid": 4242, "start_token": START, "code": 1})
        results = []
        gate = threading.Barrier(12)

        def worker():
            gate.wait()
            results.append(wb.deliver(record(), o, self.dir)["fire"])

        threads = [threading.Thread(target=worker) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(True), 1)

    def test_a_stall_notice_does_not_use_up_the_completion_wake(self):
        stalled = obs(progress={"idle_s": 900})
        self.assertTrue(wb.deliver(record(), stalled, self.dir)["fire"])
        self.assertFalse(wb.deliver(record(), stalled, self.dir)["fire"])            # one stall notice only
        done = gone(exit={"pid": 4242, "start_token": START, "code": 0})
        self.assertTrue(wb.deliver(record(), done, self.dir)["fire"])                 # the real exit still reports

    def test_non_firing_verdicts_consume_nothing(self):
        wb.deliver(record(), obs(), self.dir)
        wb.deliver(record(), gone(session="other"), self.dir)
        self.assertEqual(os.listdir(self.dir), [])

    def test_a_malformed_wake_id_is_refused(self):
        for bad in ("", "../x", "a/b", ".hidden"):
            with self.assertRaises(ValueError):
                wb.consume(self.dir, bad)
        self.assertEqual(wb.binding_key(record(), "completion")[:2].strip("0123456789abcdef"), "")

    def test_cli_exit_codes_and_consumption(self):
        rec, ob = os.path.join(self.dir, "r.json"), os.path.join(self.dir, "o.json")
        pathlib.Path(rec).write_text(json.dumps(record()))
        pathlib.Path(ob).write_text(json.dumps(gone(exit={"pid": 4242, "start_token": START, "code": 0})))
        marks = os.path.join(self.dir, "marks")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(wb.main(["--record", rec, "--observation", ob, "--consume-dir", marks]), 0)
            self.assertEqual(wb.main(["--record", rec, "--observation", ob, "--consume-dir", marks]), 1)
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([l["state"] for l in lines], ["EXITED_OK", "CONSUMED"])


class Review(unittest.TestCase):
    """Regressions from the independent reviews of #447: generation, shared-store dedup, wrong-process observations, malformed input."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="wake-review-", dir=os.environ.get("TMPDIR"))

    def receipt(self, pid=4242, start=START, code=0):
        return {"pid": pid, "start_token": start, "code": code}

    def test_a_generation_2_wake_never_fires_on_a_generation_1_observation_even_with_a_receipt(self):
        new = record(generation=2)
        for observed in (1, 3):
            v = wb.evaluate(new, gone(generation=observed, exit=self.receipt()))
            self.assertEqual((v["state"], v["fire"]), ("STALE", False), observed)
        self.assertTrue(wb.evaluate(new, gone(generation=2, exit=self.receipt()))["fire"])

    def test_the_observation_must_carry_an_exact_integer_generation(self):
        for bad in (True, 1.0, "1", None):
            v = wb.evaluate(record(), gone(generation=bad, exit=self.receipt()))
            self.assertEqual((v["state"], v["fire"]), ("NOT_VERIFIED", False), repr(bad))
        no_generation = gone(exit=self.receipt())
        del no_generation["generation"]
        self.assertFalse(wb.evaluate(record(), no_generation)["fire"])
        broken = record()
        del broken["generation"]
        self.assertEqual(wb.evaluate(broken, gone())["state"], "NOT_VERIFIED")               # no KeyError

    def test_two_sessions_sharing_one_marker_directory_never_consume_each_others_wake(self):
        a, b = record(session="sess-a", producer_pid=111, producer_start="A"), record(session="sess-b", producer_pid=222, producer_start="B")
        oa = gone(session="sess-a", producer={"pid": 111, "alive": False}, exit={"pid": 111, "start_token": "A", "code": 0})
        ob = gone(session="sess-b", producer={"pid": 222, "alive": False}, exit={"pid": 222, "start_token": "B", "code": 0})
        self.assertEqual([wb.deliver(a, oa, self.dir)["state"], wb.deliver(b, ob, self.dir)["state"]], ["EXITED_OK", "EXITED_OK"])
        self.assertEqual([wb.deliver(a, oa, self.dir)["state"], wb.deliver(b, ob, self.dir)["state"]], ["CONSUMED", "CONSUMED"])

    def test_the_same_default_wake_id_for_different_bindings_does_not_collide(self):
        one, two = record(wake_id="same"), record(wake_id="same", producer_pid=7, producer_start="other")
        o1 = gone(exit=self.receipt())
        o2 = gone(producer={"pid": 7, "alive": False}, exit=self.receipt(7, "other"))
        self.assertTrue(wb.deliver(one, o1, self.dir)["fire"])
        self.assertTrue(wb.deliver(two, o2, self.dir)["fire"])

    def test_a_dead_observation_of_another_process_never_fires_or_uses_up_the_wake(self):
        for seen in ({"alive": False}, {"pid": 4100, "alive": False}, {"pid": 4242 + 1, "alive": False}):
            v = wb.deliver(record(), obs(producer=seen), self.dir)
            self.assertEqual((v["state"], v["fire"]), ("NOT_VERIFIED", False), seen)
        self.assertEqual(os.listdir(self.dir), [])                                           # nothing consumed
        self.assertEqual(wb.deliver(record(), gone(exit=self.receipt()), self.dir)["state"], "EXITED_OK")

    def test_an_unverified_gone_notice_does_not_use_up_the_real_completion(self):
        first = wb.deliver(record(), gone(), self.dir)
        self.assertEqual((first["state"], first["fire"]), ("EXITED_UNKNOWN", True))
        self.assertFalse(wb.deliver(record(), gone(), self.dir)["fire"])
        self.assertEqual(wb.deliver(record(), gone(exit=self.receipt()), self.dir)["state"], "EXITED_OK")

    def test_a_bound_receipt_wins_over_a_reused_pid(self):
        v = wb.evaluate(record(), obs(producer={"pid": 4242, "alive": True, "start_token": "Sat Dec 26 20:00:00 2026"}, exit=self.receipt()))
        self.assertEqual(v["state"], "EXITED_OK")

    def test_missing_bound_fields_never_match_each_other(self):
        for key in ("host", "repo", "session", "task", "sha"):
            broken = record()
            broken[key] = None
            self.assertEqual(wb.evaluate(broken, obs())["state"], "NOT_VERIFIED", key)
            seen = gone(exit=self.receipt())
            del seen[key]
            self.assertEqual(wb.evaluate(record(), seen)["state"], "WRONG_TARGET", key)
            both = record()
            del both[key]
            self.assertEqual(wb.evaluate(both, seen)["fire"], False, key)

    def test_a_bool_or_non_positive_pid_and_a_negative_stall_window_are_refused(self):
        for pid in (True, 0, -5, "4242", None):
            self.assertEqual(wb.evaluate(record(producer_pid=pid), gone())["state"], "NOT_VERIFIED", repr(pid))
        for stall in (-1, True, "10", 1.5):
            self.assertEqual(wb.evaluate(record(stall_s=stall), obs(progress={"idle_s": 99}))["state"], "NOT_VERIFIED", repr(stall))

    def test_consume_takes_hex_binding_keys_only(self):
        for bad in ("../x", "x.stall", "ABC", "a b", None, 5):
            with self.assertRaises(ValueError):
                wb.consume(self.dir, bad)
        self.assertTrue(wb.consume(self.dir, "0123abcd"))
        self.assertFalse(wb.consume(self.dir, "0123abcd"))


if __name__ == "__main__":
    unittest.main()
