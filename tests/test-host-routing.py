#!/usr/bin/env python3
"""Regression tests for host-aware routing (SPE-261): cross-host misrouting, incorrect resource objections,
Docker context differences, reliable acknowledgement."""
import importlib.util
import pathlib
import unittest

SPEC = importlib.util.spec_from_file_location("host_routing", pathlib.Path(__file__).resolve().parent.parent / "scripts" / "host-routing.py")
hr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hr)

M3 = hr.host_id(lambda: "11111111-1111-1111-1111-111111111111")
INTEL = hr.host_id(lambda: "22222222-2222-2222-2222-222222222222")


class HostId(unittest.TestCase):
    def test_stable_and_hashed(self):
        raw = "11111111-1111-1111-1111-111111111111"
        self.assertEqual(M3, hr.host_id(lambda: raw))
        self.assertNotIn(raw[:8], M3)
        self.assertTrue(hr.valid_host(M3))
        self.assertNotEqual(M3, INTEL)

    def test_unknown_is_none(self):
        self.assertIsNone(hr.host_id(lambda: ""))
        self.assertIsNone(hr.host_id(lambda: None))


class CrossHostMisrouting(unittest.TestCase):
    PEERS = [{"name": "AASM", "host": M3}, {"name": "Libra", "host": M3}, {"name": "CIB2", "host": INTEL},
             {"name": "Mystery", "host": None}]

    def test_intel_disk_request_never_reaches_m3_sessions(self):
        # CIB on the Intel Mac asks about its own disk: M3 Max AASM/Libra are not targets.
        r = hr.route({"kind": "disk", "resource_host": INTEL}, INTEL, self.PEERS)
        self.assertEqual(r["decision"], hr.SAME_HOST_PEERS)
        self.assertEqual(r["targets"], ["CIB2"])
        self.assertTrue({"AASM", "Libra", "Mystery"} <= {e["name"] for e in r["excluded"]})

    def test_m3_request_excludes_intel_and_unverified(self):
        r = hr.route({"kind": "worktree", "resource_host": M3}, M3, self.PEERS)
        self.assertEqual(r["targets"], ["AASM", "Libra"])

    def test_same_architecture_or_name_is_not_proof(self):
        # a peer with no verified host is never targeted, whatever its name or architecture
        r = hr.route({"kind": "ram", "resource_host": M3}, M3, [{"name": "AASM", "host": None}])
        self.assertEqual(r["targets"], [])

    def test_unverified_origin_refused(self):
        r = hr.route({"kind": "disk", "resource_host": M3}, None, self.PEERS)
        self.assertEqual(r["decision"], hr.REFUSE_UNVERIFIED)
        self.assertEqual(r["targets"], [])

    def test_resource_on_other_host_than_requester_refused(self):
        r = hr.route({"kind": "disk", "resource_host": INTEL}, M3, self.PEERS)
        self.assertEqual(r["targets"], [])

    def test_unknown_kind_not_routed(self):
        self.assertEqual(hr.route({"kind": "vibes", "resource_host": M3}, M3, self.PEERS)["decision"], hr.REFUSE_UNKNOWN_KIND)

    def test_shared_needs_explicit_flag(self):
        self.assertEqual(hr.scope_of("repository"), "UNKNOWN")
        r = hr.route({"kind": "repository", "shared": True}, M3, self.PEERS)
        self.assertEqual(r["decision"], hr.CROSS_HOST_ALLOWED)
        self.assertEqual(len(r["targets"]), 4)

    def test_host_local_kind_cannot_be_declared_shared(self):
        r = hr.route({"kind": "disk", "shared": True, "resource_host": M3}, M3, self.PEERS)
        self.assertEqual(r["decision"], hr.SAME_HOST_PEERS)


class IncorrectObjections(unittest.TestCase):
    def test_remote_host_busy_objection_ignored_for_local_recovery(self):
        self.assertFalse(hr.objection_applies(INTEL, M3, "HOST_LOCAL"))

    def test_unverified_objector_ignored(self):
        self.assertFalse(hr.objection_applies(None, M3, "HOST_LOCAL"))

    def test_same_host_objection_counts(self):
        self.assertTrue(hr.objection_applies(M3, M3, "HOST_LOCAL"))

    def test_shared_resource_objection_counts_from_any_host(self):
        self.assertTrue(hr.objection_applies(INTEL, M3, "SHARED"))


class DockerContexts(unittest.TestCase):
    def test_two_contexts_one_daemon(self):
        a = hr.docker_scope("unix:///Users/x/.docker/run/docker.sock", "DAEMON-A")
        b = hr.docker_scope("unix:///var/run/docker.sock", "DAEMON-A")
        self.assertTrue(hr.same_daemon(a, b))

    def test_different_names_different_daemons(self):
        a = hr.docker_scope("unix:///a.sock", "DAEMON-A")
        b = hr.docker_scope("unix:///b.sock", "DAEMON-B")
        self.assertFalse(hr.same_daemon(a, b))

    def test_unknown_daemon_id_is_unknown_not_equal(self):
        self.assertIsNone(hr.same_daemon(hr.docker_scope("unix:///a.sock", None), hr.docker_scope("unix:///b.sock", None)))

    def test_remote_endpoint_not_local_unless_daemon_is_local(self):
        self.assertFalse(hr.docker_scope("ssh://user@intel-mac", "R")["local"])
        self.assertFalse(hr.docker_scope("tcp://10.0.0.5:2375", "R", local_daemon_ids=["X"])["local"])
        self.assertTrue(hr.docker_scope("tcp://localhost:2375", "X", local_daemon_ids=["X"])["local"])

    def test_unix_socket_is_local(self):
        self.assertTrue(hr.docker_scope("unix:///x.sock", "A")["local"])


class ReliableAck(unittest.TestCase):
    REQ = {"targets": [{"name": "AASM", "host": M3}, {"name": "Libra", "host": M3}], "expires": 100, "delivered": True}

    def test_progression(self):
        self.assertEqual(hr.ack_state({**self.REQ, "delivered": False}, [], 10), "CREATED")
        self.assertEqual(hr.ack_state(self.REQ, [], 10), "DELIVERED")
        self.assertEqual(hr.ack_state(self.REQ, [{"peer": "AASM", "host": M3}], 10), "DELIVERED")
        full = [{"peer": "AASM", "host": M3}, {"peer": "Libra", "host": M3}]
        self.assertEqual(hr.ack_state(self.REQ, full, 10), "ACKNOWLEDGED")

    def test_ack_from_wrong_host_does_not_count(self):
        bad = [{"peer": "AASM", "host": INTEL}, {"peer": "Libra", "host": M3}]
        self.assertEqual(hr.ack_state(self.REQ, bad, 10), "DELIVERED")

    def test_ack_from_untargeted_peer_does_not_count(self):
        self.assertEqual(hr.ack_state(self.REQ, [{"peer": "CIB", "host": INTEL}], 10), "DELIVERED")

    def test_expiry(self):
        self.assertEqual(hr.ack_state({**self.REQ, "delivered": False}, [], 200), "NOT_DELIVERED")
        self.assertEqual(hr.ack_state(self.REQ, [], 200), "EXPIRED")

    def test_no_targets_not_delivered(self):
        self.assertEqual(hr.ack_state({"targets": []}, [], 1), "NOT_DELIVERED")


if __name__ == "__main__":
    unittest.main()
