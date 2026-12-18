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
        s = hr.docker_scope("unix:///var/run/docker.sock", None)
        self.assertFalse(s["local"])
        self.assertFalse(s["verified"])

    def test_default_socket_with_id_is_local(self):
        self.assertTrue(hr.docker_scope("unix:///var/run/docker.sock", "A")["local"])
        s = hr.docker_scope("unix:///Users/u/.docker/run/docker.sock", "A", home="/Users/u")
        self.assertTrue(s["local"])
        self.assertEqual(s["basis"], "default-socket-path")

    def test_forwarded_or_nonstandard_socket_is_not_local(self):
        self.assertFalse(hr.docker_scope("unix:///tmp/d.sock", "A")["local"])
        self.assertFalse(hr.docker_scope("unix:///Users/other/.docker/run/docker.sock", "A", home="/Users/u")["local"])
        self.assertFalse(hr.docker_scope("npipe:////./pipe/docker_engine", "A")["local"])

    def test_remote_endpoint_not_local_unless_daemon_known_local(self):
        self.assertFalse(hr.docker_scope("ssh://user@intel-mac", "R")["local"])
        self.assertFalse(hr.docker_scope("tcp://10.0.0.5:2375", "R", local_daemon_ids=["X"])["local"])
        self.assertFalse(hr.docker_scope("tcp://localhost:2375", None, local_daemon_ids=["X"])["local"])
        self.assertTrue(hr.docker_scope("tcp://localhost:2375", "X", local_daemon_ids=["X"])["local"])

    def test_docker_resource_host_only_when_verified_local(self):
        self.assertEqual(hr.docker_resource_host(hr.docker_scope("unix:///var/run/docker.sock", "A"), M3), M3)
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


class StrictAck(unittest.TestCase):
    OK = {"id": "r1", "created": 10, "expires": 100, "targets": [{"session": "s1", "host": M3}], "delivered": True}
    A = {"session": "s1", "host": M3, "request": "r1", "at": 20}

    def test_baseline_acknowledged(self):
        self.assertEqual(hr.ack_state(self.OK, [self.A], 30), "ACKNOWLEDGED")

    def test_fail_closed_on_incomplete_request(self):
        for bad in ({**self.OK, "id": None}, {**self.OK, "id": ""}, {k: v for k, v in self.OK.items() if k != "created"},
                    {k: v for k, v in self.OK.items() if k != "expires"}, {**self.OK, "created": 100, "expires": 100},
                    {**self.OK, "created": "10"}, {**self.OK, "targets": []}, {**self.OK, "targets": [self.OK["targets"][0], "junk"]},
                    {**self.OK, "targets": [{"session": "s1", "host": None}]}, {**self.OK, "targets": [{"name": "x"}]},
                    {**self.OK, "targets": [{"session": ["s"], "host": M3}]}):
            self.assertEqual(hr.ack_state(bad, [self.A], 30), "NOT_DELIVERED", bad)

    def test_ack_without_request_id_or_with_none_host_rejected(self):
        self.assertNotEqual(hr.ack_state(self.OK, [{**self.A, "request": None}], 30), "ACKNOWLEDGED")
        self.assertNotEqual(hr.ack_state(self.OK, [{**self.A, "host": None}], 30), "ACKNOWLEDGED")

    def test_future_dated_ack_rejected(self):
        self.assertNotEqual(hr.ack_state(self.OK, [{**self.A, "at": 90}], 30), "ACKNOWLEDGED")

    def test_truthy_delivered_string_not_delivered(self):
        self.assertEqual(hr.ack_state({**self.OK, "delivered": "false"}, [], 30), "CREATED")

    def test_malformed_acks_do_not_crash(self):
        self.assertNotEqual(hr.ack_state(self.OK, ["x", None, {"session": ["a"]}, {"at": "z"}], 30), "ACKNOWLEDGED")

    def test_malformed_route_input_refused_not_crash(self):
        self.assertEqual(hr.route(None, M3, [])["targets"], [])
        self.assertEqual(hr.route({"kind": "disk"}, M3, None)["targets"], [])
        self.assertEqual(hr.route({"kind": "disk"}, M3, ["x"])["targets"], [])


class HostIdPlatform(unittest.TestCase):
    def _linux(self, text):
        import unittest.mock as mock
        with mock.patch.object(hr.platform, "system", lambda: "Linux"), \
                mock.patch.object(hr.pathlib.Path, "is_file", lambda self: True), \
                mock.patch.object(hr.pathlib.Path, "read_text", lambda self: text):
            return hr.host_id()

    def test_placeholder_machine_ids_rejected(self):
        for bad in ("uninitialized\n", "0" * 32, "f" * 32, "not-hex!!", "abc", ""):
            self.assertIsNone(self._linux(bad), bad)
        self.assertTrue(hr.valid_host(self._linux("0123456789abcdef0123456789abcdef\n")))

    def test_valid_host_rejects_trailing_newline(self):
        self.assertFalse(hr.valid_host("0123456789abcdef\n"))

    def test_undecodable_machine_id_is_unverified_not_a_crash(self):
        import unittest.mock as mock

        def boom(self):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
        with mock.patch.object(hr.platform, "system", lambda: "Linux"), \
                mock.patch.object(hr.pathlib.Path, "is_file", lambda self: True), \
                mock.patch.object(hr.pathlib.Path, "read_text", boom):
            self.assertIsNone(hr.host_id())


class FakeProbe(hr.Probe):
    """Substitutes every process/file/env fact; defaults describe one healthy same-user session."""
    UID = 501

    def __init__(self, listing, alive=(), starts=None, files=None, parents=None, own=900, env=None):
        self.listing, self._alive, self.starts = listing, set(alive), starts or {}
        self.files, self.parents, self.own, self.env = files if files is not None else {}, parents or {}, own, env

    def agents_json(self):
        return self.listing

    def uid(self):
        return self.UID

    def alive(self, pid):
        return pid in self._alive

    def start_time(self, pid):
        return self.starts.get(pid)

    def parent(self, pid):
        return self.parents.get(pid)

    def lstat(self, path):
        return self.files.get(path)

    def own_pid(self):
        return self.own

    def session_env(self):
        return self.env


class St:
    def __init__(self, kind, mode, uid=FakeProbe.UID):
        self.st_mode, self.st_uid = kind | mode, uid


def good_files(pid, dir_mode=0o700, sock_mode=0o600, sock_uid=FakeProbe.UID, dir_uid=FakeProbe.UID):
    import stat
    return {hr.SOCK_DIR: St(stat.S_IFDIR, dir_mode, dir_uid), f"{hr.SOCK_DIR}/{pid}.sock": St(stat.S_IFSOCK, sock_mode, sock_uid)}


def sess(sid, pid, name="N", started=1_000_000_000_000):
    return {"pid": pid, "sessionId": sid, "name": name, "status": "idle", "kind": "interactive", "cwd": "/x", "startedAt": started}


def listing(*sessions):
    return json.dumps(list(sessions))


def healthy(pid=100, sid="s1", **kw):
    return FakeProbe(listing(sess(sid, pid)), alive=[pid], starts={pid: 1_000_000_000.0}, files=good_files(pid), **kw)


class LocalPeers(unittest.TestCase):
    def host_of(self, probe, sid="s1"):
        r = hr.local_peers(probe, own_host=M3)
        self.assertEqual(r["status"], hr.OK)
        return next(p["host"] for p in r["peers"] if p["session"] == sid)

    def test_proven_session_gets_local_host(self):
        self.assertEqual(self.host_of(healthy()), M3)

    def test_missing_socket(self):
        p = healthy()
        del p.files[f"{hr.SOCK_DIR}/100.sock"]
        self.assertIsNone(self.host_of(p))

    def test_foreign_owned_socket(self):
        p = healthy()
        p.files = good_files(100, sock_uid=0)
        self.assertIsNone(self.host_of(p))

    def test_foreign_owned_dir(self):
        p = healthy()
        p.files = good_files(100, dir_uid=0)
        self.assertIsNone(self.host_of(p))

    def test_wrong_dir_mode(self):
        p = healthy()
        p.files = good_files(100, dir_mode=0o755)
        self.assertIsNone(self.host_of(p))

    def test_socket_mode_not_0600(self):
        p = healthy()
        p.files = good_files(100, sock_mode=0o666)
        self.assertIsNone(self.host_of(p))

    def test_regular_file_is_not_a_socket(self):
        import stat
        p = healthy()
        p.files[f"{hr.SOCK_DIR}/100.sock"] = St(stat.S_IFREG, 0o600)
        self.assertIsNone(self.host_of(p))

    def test_dead_pid(self):
        p = healthy()
        p._alive.clear()
        self.assertIsNone(self.host_of(p))

    def test_reused_pid_start_time_mismatch(self):
        p = healthy()
        p.starts[100] = 1_000_000_000.0 + 3600
        self.assertIsNone(self.host_of(p))

    def test_unknown_start_time(self):
        p = healthy()
        p.starts.clear()
        self.assertIsNone(self.host_of(p))

    def test_remote_only_session_gets_host_none_and_routes_nowhere(self):
        p = FakeProbe(listing(sess("r1", 4242, "Remote")), starts={}, files={})
        r = hr.local_peers(p, own_host=M3)
        self.assertEqual((r["status"], r["peers"][0]["host"]), (hr.OK, None))
        routed = hr.route({"kind": "disk", "resource_host": M3}, M3, r["peers"])
        self.assertEqual(routed["targets"], [])

    def test_duplicate_names_stay_separate(self):
        p = FakeProbe(listing(sess("a", 100, "CIB"), sess("b", 101, "CIB")), alive=[100], starts={100: 1_000_000_000.0},
                      files=good_files(100))
        r = hr.local_peers(p, own_host=M3)
        self.assertEqual([(x["session"], x["host"]) for x in r["peers"]], [("a", M3), ("b", None)])

    def test_duplicate_session_ids_unverified(self):
        p = FakeProbe(listing(sess("a", 100), sess("a", 101)))
        self.assertEqual(hr.local_peers(p, own_host=M3)["status"], hr.UNVERIFIED)

    def test_failure_timeout_or_garbage_is_unverified_not_empty(self):
        for raw in (None, "", "not json", "{}", "[1, 2]", '[{"pid": 1}]'):
            r = hr.local_peers(FakeProbe(raw), own_host=M3)
            self.assertEqual((r["status"], r["peers"]), (hr.UNVERIFIED, []), raw)

    def test_real_probe_failure_and_timeout_are_unverified(self):
        from unittest import mock
        for effect in (OSError("no claude"), hr.subprocess.TimeoutExpired("claude", 5)):
            with mock.patch.object(hr.subprocess, "run", side_effect=effect):
                self.assertEqual(hr.local_peers(own_host=M3)["status"], hr.UNVERIFIED)

    def test_unverified_own_host_never_marks_peers_local(self):
        from unittest import mock
        with mock.patch.object(hr, "host_id", lambda: None):
            r = hr.local_peers(healthy())
        self.assertIsNone(r["peers"][0]["host"])


class CallerIs(unittest.TestCase):
    def probe(self, env="s1", parents=None, own=900):
        p = healthy(parents=parents if parents is not None else {900: 500, 500: 100}, own=own, env=env)
        return p

    def check(self, sid, p):
        from unittest import mock
        with mock.patch.object(hr, "host_id", lambda: M3):
            return hr.caller_is(sid, p)

    def test_env_and_chain_match(self):
        self.assertTrue(self.check("s1", self.probe()))

    def test_caller_is_own_pid(self):
        self.assertTrue(self.check("s1", self.probe(own=100)))

    def test_env_matches_but_chain_does_not(self):
        self.assertFalse(self.check("s1", self.probe(parents={900: 500, 500: 1})))

    def test_chain_matches_but_env_does_not(self):
        self.assertFalse(self.check("s1", self.probe(env="other")))
        self.assertFalse(self.check("s1", self.probe(env=None)))

    def test_unproven_session_fails_even_if_env_and_chain_match(self):
        p = self.probe()
        p._alive.clear()
        self.assertFalse(self.check("s1", p))

    def test_unverified_listing_fails_closed(self):
        p = self.probe()
        p.listing = "garbage"
        self.assertFalse(self.check("s1", p))

    def test_parent_cycle_terminates(self):
        self.assertFalse(self.check("s1", self.probe(parents={900: 500, 500: 900})))

    def test_empty_or_non_text_id(self):
        self.assertFalse(self.check("", self.probe(env="")))
        self.assertFalse(hr.caller_is(None, self.probe()))

    def test_peers_parameter_removed_so_forged_listing_cannot_be_passed(self):
        forged = {"status": hr.OK, "peers": [{"session": "s1", "host": M3, "pid": 900, "started_at": 1}]}
        with self.assertRaises(TypeError):
            hr.caller_is("s1", self.probe(env="s1"), peers=forged)

    def test_pid_reused_during_chain_walk_rejected(self):
        p = self.probe()
        calls = {"n": 0}
        orig = p.start_time

        def drifting(pid):
            calls["n"] += 1
            return orig(pid) if calls["n"] == 1 else 1_000_000_000.0 + 3600

        p.start_time = drifting
        self.assertFalse(self.check("s1", p))
        self.assertGreaterEqual(calls["n"], 2)

    def test_target_died_during_walk_rejected(self):
        p = self.probe()
        orig = p.parent

        def killing(pid):
            p._alive.discard(100)
            return orig(pid)

        p.parent = killing
        self.assertFalse(self.check("s1", p))

    def test_socket_removed_during_walk_rejected(self):
        p = self.probe()
        orig = p.parent

        def unlink(pid):
            p.files.pop(f"{hr.SOCK_DIR}/100.sock", None)
            return orig(pid)

        p.parent = unlink
        self.assertFalse(self.check("s1", p))


class LocalPeersBoundaries(unittest.TestCase):
    def host_for(self, started, start_time=1_000_000_000.0, pid=100):
        s = sess("s1", pid)
        s["startedAt"] = started
        p = FakeProbe(listing(s), alive=[pid], starts={pid: start_time}, files=good_files(pid))
        return hr.local_peers(p, own_host=M3)["peers"][0]["host"]

    def test_tolerance_boundary(self):
        self.assertEqual(hr.START_TOLERANCE_S, 10)
        base = 1_000_000_000_000
        self.assertEqual(self.host_for(base + 9000), M3)
        self.assertIsNone(self.host_for(base + 11000))
        self.assertEqual(self.host_for(base - 9000), M3)
        self.assertIsNone(self.host_for(base - 11000))

    def test_started_at_must_be_a_finite_number(self):
        for bad in (True, "1000000000000", None, float("nan"), float("inf"), [1]):
            self.assertIsNone(self.host_for(bad), repr(bad))

    def test_invalid_pids_never_same_host(self):
        for bad in (0, -5, True, "100", 1.5, None):
            s = sess("s1", bad)
            p = FakeProbe(listing(s), alive=[bad] if isinstance(bad, (int, bool)) else [], starts={bad: 1_000_000_000.0} if not isinstance(bad, list) else {},
                          files=good_files(bad))
            r = hr.local_peers(p, own_host=M3)
            self.assertEqual(r["status"], hr.OK)
            self.assertIsNone(r["peers"][0]["host"], repr(bad))

    def test_duplicate_pids_unverified(self):
        p = FakeProbe(listing(sess("a", 100), sess("b", 100)), alive=[100], starts={100: 1_000_000_000.0}, files=good_files(100))
        r = hr.local_peers(p, own_host=M3)
        self.assertEqual((r["status"], r["peers"]), (hr.UNVERIFIED, []))

    def test_kind_and_state_must_be_text(self):
        s = sess("s1", 100)
        s["kind"], s["status"] = {"x": 1}, 7
        p = FakeProbe(listing(s), alive=[100], starts={100: 1_000_000_000.0}, files=good_files(100))
        peer = hr.local_peers(p, own_host=M3)["peers"][0]
        self.assertEqual((peer["kind"], peer["state"]), (None, None))


class RealProbeParsing(unittest.TestCase):
    """Probe against a mocked ps: ownership, zombies, timezone-free start time, claude path resolution."""

    @staticmethod
    def ps(text, rc=0):
        from unittest import mock
        return mock.patch.object(hr.subprocess, "run", return_value=mock.Mock(stdout=text, returncode=rc))

    def probe(self, uid=501):
        p = hr.Probe()
        p.uid = lambda: uid
        return p

    def test_alive_requires_own_uid(self):
        with self.ps(" 501 S 01:00 7\n"):
            self.assertTrue(self.probe().alive(10))
        with self.ps(" 0 S 01:00 7\n"):
            self.assertFalse(self.probe().alive(10))

    def test_zombie_is_not_alive(self):
        with self.ps(" 501 Z 01:00 7\n"):
            self.assertFalse(self.probe().alive(10))
        with self.ps(" 501 Ss+ 01:00 7\n"):
            self.assertTrue(self.probe().alive(10))

    def test_missing_or_garbage_ps_output(self):
        for out in ("", "garbage", "501 S bogus 7"):
            with self.ps(out):
                self.assertFalse(self.probe().alive(10), out)
                self.assertIsNone(self.probe().start_time(10))
                self.assertIsNone(self.probe().parent(10))

    def test_invalid_pid_never_calls_ps(self):
        from unittest import mock
        with mock.patch.object(hr.subprocess, "run") as run:
            for bad in (0, -1, True, None, "5"):
                self.assertFalse(hr.Probe().alive(bad))
            run.assert_not_called()

    def test_etime_formats(self):
        self.assertEqual(hr._etime_seconds("05:09"), 309)
        self.assertEqual(hr._etime_seconds("02:05:09"), 7509)
        self.assertEqual(hr._etime_seconds("3-02:05:09"), 3 * 86400 + 7509)
        self.assertIsNone(hr._etime_seconds("x"))

    def test_start_time_independent_of_timezone(self):
        import os
        import time
        results = []
        old = os.environ.get("TZ")
        try:
            for tz in ("UTC", "America/Los_Angeles", "Asia/Kolkata"):
                os.environ["TZ"] = tz
                time.tzset()
                p = self.probe()
                p.now = lambda: 2_000_000_000.0
                with self.ps(" 501 S 1-00:00:10 7\n"):
                    results.append(p.start_time(10))
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()
        self.assertEqual(results, [2_000_000_000.0 - 86410] * 3)

    def test_parent_from_ps(self):
        with self.ps(" 501 S 01:00 42\n"):
            self.assertEqual(self.probe().parent(10), 42)

    def test_claude_path_resolution(self):
        import os
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            exe = os.path.join(d, "claude")
            open(exe, "w").close()
            os.chmod(exe, 0o755)
            with mock.patch.dict(os.environ, {"HOST_ROUTING_CLAUDE_BIN": exe}):
                self.assertEqual(hr._claude_bin(), exe)
            with mock.patch.dict(os.environ, {"HOST_ROUTING_CLAUDE_BIN": "claude"}):
                self.assertIsNone(hr._claude_bin())
            with mock.patch.dict(os.environ, {"HOST_ROUTING_CLAUDE_BIN": os.path.join(d, "missing")}):
                self.assertIsNone(hr._claude_bin())

    def test_no_claude_binary_is_unverified(self):
        from unittest import mock
        with mock.patch.object(hr, "_claude_bin", lambda: None):
            self.assertEqual(hr.local_peers(own_host=M3)["status"], hr.UNVERIFIED)


if __name__ == "__main__":
    unittest.main()
