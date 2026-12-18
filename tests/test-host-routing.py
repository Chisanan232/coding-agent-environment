#!/usr/bin/env python3
"""Regression tests for host-aware routing (SPE-261): cross-host misrouting, incorrect resource objections,
Docker context differences, reliable acknowledgement."""
import importlib.util
import json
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


def P(session, name, host):
    return {"session": session, "name": name, "host": host}


class CrossHostMisrouting(unittest.TestCase):
    PEERS = [P("s1", "AASM", M3), P("s2", "Libra", M3), P("s3", "CIB2", INTEL), P("s4", "Mystery", None)]

    def names(self, r):
        return [t["name"] for t in r["targets"]]

    def test_intel_disk_request_never_reaches_m3_sessions(self):
        r = hr.route({"kind": "disk", "resource_host": INTEL}, INTEL, self.PEERS)
        self.assertEqual(r["decision"], hr.SAME_HOST_PEERS)
        self.assertEqual(self.names(r), ["CIB2"])
        self.assertTrue({"s1", "s2", "s4"} <= {e["session"] for e in r["excluded"]})

    def test_m3_request_excludes_intel_and_unverified(self):
        r = hr.route({"kind": "worktree", "resource_host": M3}, M3, self.PEERS)
        self.assertEqual(self.names(r), ["AASM", "Libra"])

    def test_unverified_peer_never_targeted(self):
        r = hr.route({"kind": "ram", "resource_host": M3}, M3, [P("s1", "AASM", None)])
        self.assertEqual(r["targets"], [])
        self.assertIn("no verified same-host peer", r["reason"])

    def test_unverified_origin_refused(self):
        r = hr.route({"kind": "disk", "resource_host": M3}, None, self.PEERS)
        self.assertEqual((r["decision"], r["targets"]), (hr.REFUSE_UNVERIFIED, []))

    def test_resource_on_other_host_than_requester_refused(self):
        self.assertEqual(hr.route({"kind": "disk", "resource_host": INTEL}, M3, self.PEERS)["targets"], [])

    def test_unknown_or_malformed_kind_not_routed(self):
        self.assertEqual(hr.route({"kind": "vibes", "resource_host": M3}, M3, self.PEERS)["decision"], hr.REFUSE_UNKNOWN_KIND)
        self.assertEqual(hr.route({"kind": ["disk"]}, M3, self.PEERS)["decision"], hr.REFUSE_UNKNOWN_KIND)
        self.assertEqual(hr.route({}, M3, self.PEERS)["decision"], hr.REFUSE_UNKNOWN_KIND)

    def test_duplicate_names_on_different_hosts_stay_separate(self):
        peers = [P("a", "CIB", M3), P("b", "CIB", INTEL)]
        r = hr.route({"kind": "disk", "resource_host": M3}, M3, peers)
        self.assertEqual([t["session"] for t in r["targets"]], ["a"])
        self.assertEqual([e["session"] for e in r["excluded"]], ["b"])

    def test_duplicate_or_missing_session_ids_refused(self):
        self.assertEqual(hr.route({"kind": "disk", "resource_host": M3}, M3, [P("a", "X", M3), P("a", "Y", M3)])["targets"], [])
        self.assertEqual(hr.route({"kind": "disk", "resource_host": M3}, M3, [{"name": "X", "host": M3}])["targets"], [])

    def test_shared_needs_explicit_true(self):
        self.assertEqual(hr.scope_of("repository"), "UNKNOWN")
        r = hr.route({"kind": "repository", "shared": True}, M3, self.PEERS)
        self.assertEqual(r["decision"], hr.CROSS_HOST_ALLOWED)
        self.assertEqual(sorted(t["session"] for t in r["targets"]), ["s1", "s2", "s3"])  # unverified s4 never addressed
        self.assertEqual(hr.route({"kind": "repository", "shared": "false"}, M3, self.PEERS)["decision"], hr.REFUSE_UNKNOWN_KIND)

    def test_host_local_kind_cannot_be_declared_shared(self):
        r = hr.route({"kind": "disk", "shared": True, "resource_host": M3}, M3, self.PEERS)
        self.assertEqual(r["decision"], hr.SAME_HOST_PEERS)

    def test_route_output_feeds_ack_state(self):
        r = hr.route({"kind": "disk", "resource_host": M3}, M3, self.PEERS)
        req = {"id": "r1", "created": 0, "expires": 100, "targets": r["targets"], "delivered": True}
        self.assertEqual(hr.ack_state(req, [], 10), "DELIVERED")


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

    def test_different_daemons(self):
        self.assertFalse(hr.same_daemon(hr.docker_scope("unix:///a", "A"), hr.docker_scope("unix:///b", "B")))

    def test_unknown_daemon_id_is_unknown_not_equal(self):
        self.assertIsNone(hr.same_daemon(hr.docker_scope("unix:///a", None), hr.docker_scope("unix:///b", None)))

    def test_unix_socket_without_daemon_id_is_not_local(self):
        s = hr.docker_scope("unix:///x.sock", None)
        self.assertFalse(s["local"])
        self.assertFalse(s["verified"])

    def test_unix_socket_with_id_is_local_but_flags_forwarding_risk(self):
        s = hr.docker_scope("unix:///x.sock", "A")
        self.assertTrue(s["local"])
        self.assertEqual(s["basis"], "unix-socket-forwarding-not-excluded")

    def test_remote_endpoint_not_local_unless_daemon_known_local(self):
        self.assertFalse(hr.docker_scope("ssh://user@intel-mac", "R")["local"])
        self.assertFalse(hr.docker_scope("tcp://10.0.0.5:2375", "R", local_daemon_ids=["X"])["local"])
        self.assertFalse(hr.docker_scope("tcp://localhost:2375", None, local_daemon_ids=["X"])["local"])
        self.assertTrue(hr.docker_scope("tcp://localhost:2375", "X", local_daemon_ids=["X"])["local"])

    def test_docker_resource_host_only_when_verified_local(self):
        self.assertEqual(hr.docker_resource_host(hr.docker_scope("unix:///a", "A"), M3), M3)
        self.assertIsNone(hr.docker_resource_host(hr.docker_scope("ssh://x", "A"), M3))
        self.assertIsNone(hr.docker_resource_host(hr.docker_scope("unix:///a", None), M3))

    def test_cli_docker_host_override_decides_endpoint(self):
        import os, unittest.mock as mock, io, contextlib
        calls = []

        def fake(cmd, **kw):
            calls.append(cmd)
            class R:
                returncode = 0
                stdout = "REMOTE-ID\n"
            return R()
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "tcp://remote:2375"}), mock.patch.object(hr.subprocess, "run", fake), \
                contextlib.redirect_stdout(out):
            hr.main(["docker"])
        res = json.loads(out.getvalue())
        self.assertFalse(res["local"])
        self.assertFalse(any(c[:3] == ["docker", "context", "inspect"] for c in calls))

    def test_cli_rejects_flag_like_context(self):
        import io, contextlib
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hr.main(["docker", "--context=--help"]), 2)

    def test_cli_failed_info_gives_no_daemon_id(self):
        import os, unittest.mock as mock, io, contextlib

        def fake(cmd, **kw):
            class R:
                returncode = 1
                stdout = "<no value>\n"
            return R()
        out = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(hr.subprocess, "run", fake), contextlib.redirect_stdout(out):
            os.environ.pop("DOCKER_HOST", None)
            hr.main(["docker"])
        self.assertIsNone(json.loads(out.getvalue())["daemon_id"])


class ReliableAck(unittest.TestCase):
    T = [{"session": "s1", "host": M3}, {"session": "s2", "host": M3}]
    REQ = {"id": "r1", "created": 10, "expires": 100, "targets": T, "delivered": True}

    def ack(self, s, h=M3, rid="r1", at=20):
        return {"session": s, "host": h, "request": rid, "at": at}

    def test_progression(self):
        self.assertEqual(hr.ack_state({**self.REQ, "delivered": False}, [], 20), "CREATED")
        self.assertEqual(hr.ack_state(self.REQ, [], 20), "DELIVERED")
        self.assertEqual(hr.ack_state(self.REQ, [self.ack("s1")], 20), "DELIVERED")
        self.assertEqual(hr.ack_state(self.REQ, [self.ack("s1"), self.ack("s2")], 20), "ACKNOWLEDGED")

    def test_ack_implies_delivery(self):
        self.assertEqual(hr.ack_state({**self.REQ, "delivered": False}, [self.ack("s1")], 20), "DELIVERED")

    def test_wrong_host_does_not_count(self):
        self.assertEqual(hr.ack_state(self.REQ, [self.ack("s1", INTEL), self.ack("s2")], 20), "DELIVERED")

    def test_untargeted_session_does_not_count(self):
        self.assertEqual(hr.ack_state(self.REQ, [self.ack("s9", INTEL)], 20), "DELIVERED")

    def test_ack_for_another_request_does_not_count(self):
        self.assertEqual(hr.ack_state(self.REQ, [self.ack("s1", rid="old"), self.ack("s2", rid="old")], 20), "DELIVERED")

    def test_ack_outside_window_does_not_count(self):
        late = [self.ack("s1", at=500), self.ack("s2", at=500)]
        early = [self.ack("s1", at=1), self.ack("s2", at=1)]
        self.assertEqual(hr.ack_state(self.REQ, late, 600), "EXPIRED")
        self.assertEqual(hr.ack_state(self.REQ, early, 20), "DELIVERED")

    def test_expiry(self):
        self.assertEqual(hr.ack_state({**self.REQ, "delivered": False}, [], 200), "NOT_DELIVERED")
        self.assertEqual(hr.ack_state(self.REQ, [], 200), "EXPIRED")

    def test_no_targets_not_delivered(self):
        self.assertEqual(hr.ack_state({"targets": []}, [], 1), "NOT_DELIVERED")


class HostIdPlatform(unittest.TestCase):
    def test_placeholder_machine_id_rejected(self):
        import unittest.mock as mock
        with mock.patch.object(hr.platform, "system", lambda: "Linux"), \
                mock.patch.object(hr.pathlib.Path, "is_file", lambda self: True), \
                mock.patch.object(hr.pathlib.Path, "read_text", lambda self: "uninitialized\n"):
            self.assertIsNone(hr.host_id())

    def test_undecodable_machine_id_is_unverified_not_a_crash(self):
        import unittest.mock as mock

        def boom(self):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
        with mock.patch.object(hr.platform, "system", lambda: "Linux"), \
                mock.patch.object(hr.pathlib.Path, "is_file", lambda self: True), \
                mock.patch.object(hr.pathlib.Path, "read_text", boom):
            self.assertIsNone(hr.host_id())


if __name__ == "__main__":
    unittest.main()
