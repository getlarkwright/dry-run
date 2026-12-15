"""Tests for the fixes from the second-session security review (12-15) and eval case 13."""
import hashlib
import json
import tempfile
import threading
import time
import types
import unittest

from starlette.testclient import TestClient

from dryrun import change as ch
from dryrun import checks, server, verdict as vd
from dryrun.auth import FitVerifier
from dryrun.lab import LabError
from dryrun.service import Busy, Service, MAX_PER_INSTALLATION_PER_DAY, LAB_FAILED
from tests.fakelab import FakeLab
from tests.test_rehearse import SHUT, UNSHUT, drain_plan, run, shut_effects
from tests.test_server import APP, PLAN, FakeJwks, fake_rehearse, fit

CALLER = types.SimpleNamespace(installation_id="inst-A")


def wait_for(cond, secs=5.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class PlanRuleTests(unittest.TestCase):
    def refused(self, lines, where="apply"):
        with self.assertRaises(ch.ChangeError):
            ch.parse({"apply": {"leaf1": {"vtysh": lines}}}, {"leaf1"})

    def test_end_is_not_allowed(self):
        self.refused(["router bgp 65101", "end"])

    def test_management_port_and_network_are_off_limits(self):
        self.refused(["interface eth0"])
        self.refused(["ip route 10.99.0.0/16 172.31.254.1"])
        self.refused(["router bgp 65101", " neighbor 172.31.254.9 remote-as 65000"])
        self.refused(["router bgp 65101", " neighbor 10.255.1.0 update-source eth0"])
        with self.assertRaises(ch.ChangeError):
            ch.parse({"apply": {"leaf1": {"links": [{"iface": "eth0", "state": "down"}]}}}, {"leaf1"})

    def test_mgmt_subnet_matches_the_lab(self):
        from tests.fakelab import INVENTORY
        self.assertEqual(str(ch.MGMT_NET), INVENTORY["mgmt_subnet"])
        self.assertEqual(str(checks.MGMT_NET), INVENTORY["mgmt_subnet"])

    def test_ordinary_routes_still_allowed(self):
        ch.parse({"apply": {"leaf1": {"vtysh": ["ip route 0.0.0.0/0 blackhole",
                                                "ip route 10.9.9.0/24 10.255.1.0"],
                                      "links": [{"iface": "eth10", "mtu": 9000}]}}}, {"leaf1"})

    def test_mtu_range_covers_the_labs_real_start(self):
        ch.parse({"apply": {"leaf1": {"links": [{"iface": "eth1", "mtu": 9500}]}}}, {"leaf1"})
        with self.assertRaises(ch.ChangeError):
            ch.parse({"apply": {"leaf1": {"links": [{"iface": "eth1", "mtu": 9601}]}}}, {"leaf1"})

    def test_blanket_reach_wildcards_refused(self):
        for broad in ("reach:*", "reach:*->*", "mtu:?*->*", "reach:web1"):
            with self.assertRaises(ch.ChangeError, msg=broad):
                ch.parse({"apply": {"leaf1": {"vtysh": ["router bgp 65101"]}},
                          "expect": {"may_change": [broad]}}, {"leaf1"})
        ch.parse({"apply": {"leaf1": {"vtysh": ["router bgp 65101"]}},
                  "expect": {"may_change": ["reach:*->db1", "mtu:db1->*", "rib:*", "bgp:*",
                                            "rib:leaf1~2001:db8::/64"]}}, {"leaf1"})


class VerdictRuleTests(unittest.TestCase):
    def change(self, after=()):
        c, _ = ch.parse({"apply": {"leaf1": {"vtysh": ["router bgp 65101"]}},
                         "backout": {"leaf1": {"vtysh": ["router bgp 65101"]}},
                         "expect": {"may_change": ["rib:*"], "after": list(after)}}, {"leaf1"})
        return c

    def test_true_is_not_one(self):
        c = self.change([{"check": "rib:leaf1~10.1.3.0/24", "value": True}])
        base = {"rib:leaf1~10.1.3.0/24": 2}
        v = vd.decide(c, base, {"rib:leaf1~10.1.3.0/24": 1}, base, [], [], [])
        self.assertEqual(v.status, vd.NO_GO)

    def test_unsettled_change_is_no_go(self):
        base = {"rib:leaf1~10.1.3.0/24": 2}
        v = vd.decide(self.change(), base, base, base, [], [], [], change_settled=False)
        self.assertEqual(v.status, vd.NO_GO)
        self.assertIn("still changing", " ".join(v.reasons))

    def test_backout_that_does_not_hold_is_not_proven(self):
        base = {"rib:leaf1~10.1.3.0/24": 2}
        v = vd.decide(self.change(), base, base, base, [], [], [], backout_settled=False)
        self.assertEqual(v.status, vd.NO_GO)
        self.assertFalse(v.rollback_ok)

    def test_config_left_behind_is_not_proven(self):
        base = {"rib:leaf1~10.1.3.0/24": 2}
        left = [{"device": "leaf1", "added": [" neighbor 10.255.1.0 description x"], "removed": [],
                 "links": {}, "reordered": False}]
        v = vd.decide(self.change(), base, base, base, [], [], [], config_left=left)
        self.assertEqual(v.status, vd.NO_GO)
        self.assertIn("leaf1", " ".join(v.reasons))


class FlapAfterChange(FakeLab):
    """After the first config push, leaf3's spine2 session keeps going up and down."""
    def __init__(self, **kw):
        super().__init__(**kw)
        self.pushes = 0

    def exec(self, node, argv, timeout=20):
        if argv[:3] == ["vtysh", "-c", "configure terminal"]:
            self.pushes += 1
        return super().exec(node, argv, timeout)

    def _view(self):
        view = super()._view()
        if self.pushes == 1:
            view = {**view, "bgp:leaf3~spine2": "Established" if self.reads % 2 else "Down"}
        return view


class RehearsalFixTests(unittest.TestCase):
    def test_frr_commit_notes_are_not_refusals(self):
        """Eval case 13 (12-15): FRR 10 prints '% Configuration applied with notes'."""
        r, _ = run(drain_plan(), FakeLab(effects=shut_effects(), notes=True))
        self.assertEqual(r["verdict"]["status"], "GO", r["verdict"]["reasons"])

    def test_extra_exits_that_end_vtysh_early_are_caught(self):
        raw = drain_plan(apply={"leaf3": {"vtysh": ["router bgp 65103", " " + SHUT, "exit", "exit",
                                                    "exit", "router bgp 65103", " neighbor 10.255.2.4 shutdown"]}})
        r, _ = run(raw, FakeLab(effects=shut_effects()))
        self.assertEqual(r["verdict"]["status"], "NO-GO")
        self.assertIn("vtysh stopped early with no error", " ".join(r["verdict"]["reasons"]))

    def test_refused_line_says_the_rest_never_ran(self):
        raw = drain_plan(apply={"leaf3": {"vtysh": ["router bgp 65103", " neighbor 10.255.1.4 shutdwn",
                                                    " " + SHUT]}})
        lab = FakeLab(effects=shut_effects(), bad_lines={"neighbor 10.255.1.4 shutdwn"})
        r, _ = run(raw, lab)
        self.assertEqual(r["verdict"]["status"], "NO-GO")
        self.assertIn("rest of the plan never ran", " ".join(r["verdict"]["reasons"]))
        self.assertNotEqual(r["after_change"].get("bgp:leaf3~spine1"), "Shutdown")

    def test_flapping_after_the_change_is_no_go_even_when_expected(self):
        raw = drain_plan(expect={"may_change": ["bgp:leaf3~*", "bgp:spine1~leaf3", "rib:leaf3~*"]})
        r, _ = run(raw, FlapAfterChange(effects=shut_effects()))
        self.assertEqual(r["verdict"]["status"], "NO-GO", r["verdict"]["reasons"])
        self.assertIn("still changing", " ".join(r["verdict"]["reasons"]))

    def test_config_a_backout_forgets_is_caught(self):
        raw = drain_plan(apply={"leaf3": {"vtysh": ["router bgp 65103", " " + SHUT,
                                                    " neighbor 10.255.1.4 description draining"]}})
        r, _ = run(raw, FakeLab(effects=shut_effects()))
        self.assertEqual(r["verdict"]["status"], "NO-GO", r["verdict"]["reasons"])
        self.assertEqual(r["config_left"][0]["device"], "leaf3")
        self.assertIn(" neighbor 10.255.1.4 description draining", r["config_left"][0]["added"])

    def test_interface_left_changed_is_caught(self):
        raw = {"apply": {"leaf1": {"links": [{"iface": "eth1", "mtu": 9100}]}},
               "backout": {"leaf1": {"links": [{"iface": "eth1", "state": "up"}]}}}
        r, _ = run(raw, FakeLab())
        self.assertEqual(r["verdict"]["status"], "NO-GO", r["verdict"]["reasons"])
        self.assertEqual(r["config_left"][0]["links"], {"eth1": ["mtu 9500 up", "mtu 9100 up"]})

    def test_new_default_route_is_seen(self):
        raw = {"apply": {"leaf1": {"vtysh": ["ip route 0.0.0.0/0 blackhole"]}}}
        lab = FakeLab(effects={"ip route 0.0.0.0/0 blackhole": {"rib:leaf1~0.0.0.0/0": 1}})
        r, _ = run(raw, lab)
        self.assertEqual(r["verdict"]["status"], "NO-GO")
        self.assertEqual([d["check"] for d in r["verdict"]["unexpected"]], ["rib:leaf1~0.0.0.0/0"])

    def test_running_config_noise_is_ignored(self):
        text = "Building configuration...\n\nCurrent configuration:\n!\nfrr version 10.7.1\nhostname x\n!\nend\n"
        self.assertEqual(checks.running_config(text), ["hostname x"])


class ServiceFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_worker_survives_a_full_disk(self):
        svc = Service(self.tmp.name, FakeLab(), rehearse_fn=fake_rehearse, start_worker=False)
        real, broken = svc._save, {"on": False}

        def save(job):
            if broken["on"]:
                raise OSError(28, "No space left on device")
            real(job)
        svc._save = save
        j1 = svc.submit(CALLER, PLAN, {})
        broken["on"] = True
        with self.assertLogs("dryrun", level="ERROR"):
            svc.worker = threading.Thread(target=svc._work, daemon=True)
            svc.worker.start()
            self.assertTrue(wait_for(lambda: svc.jobs[j1["id"]]["status"] == "error"))
        self.assertFalse(svc.healthy())
        broken["on"] = False
        j2 = svc.submit(types.SimpleNamespace(installation_id="inst-B"), PLAN, {})
        self.assertTrue(wait_for(lambda: svc.jobs[j2["id"]]["status"] == "done"))
        self.assertTrue(svc.worker.is_alive())
        self.assertTrue(svc.healthy())

    def test_daily_cap_per_site(self):
        svc = Service(self.tmp.name, FakeLab(), rehearse_fn=fake_rehearse, start_worker=False)
        now = time.time()
        for i in range(MAX_PER_INSTALLATION_PER_DAY):
            svc.jobs[f"{i:024x}"] = {"id": f"{i:024x}", "owner": "inst-A", "status": "done",
                                     "submitted_at": now - 60}
        with self.assertRaises(Busy):
            svc.submit(CALLER, PLAN, {})
        svc.submit(types.SimpleNamespace(installation_id="inst-B"), PLAN, {})

    def test_old_jobs_are_pruned_while_running(self):
        svc = Service(self.tmp.name, FakeLab(), rehearse_fn=fake_rehearse, start_worker=False)
        job = svc.submit(CALLER, PLAN, {})
        svc.run_one(job["id"])
        svc.jobs[job["id"]]["submitted_at"] = time.time() - 400 * 86400
        svc._prune()
        self.assertNotIn(job["id"], svc.jobs)
        self.assertFalse(svc._path(job["id"]).exists())

    def test_text_hash_goes_back_with_the_job(self):
        svc = Service(self.tmp.name, FakeLab(), rehearse_fn=fake_rehearse, start_worker=False)
        text = "APPLY leaf3\nrouter bgp 65103\n neighbor 10.255.1.4 shutdown\n"
        job = svc.submit(CALLER, ch.parse_text(text), {}, text)
        self.assertEqual(job["text_sha256"], hashlib.sha256(text.encode()).hexdigest())

    def test_lab_error_detail_stays_in_the_log(self):
        def boom(raw, lab, progress):
            raise LabError("lab deploy failed: /var/lib/dryrun/secret-path docker error")
        svc = Service(self.tmp.name, FakeLab(), rehearse_fn=boom, start_worker=False)
        job = svc.submit(CALLER, PLAN, {})
        with self.assertLogs("dryrun", level="WARNING"):
            svc.run_one(job["id"])
        self.assertEqual(svc.get(CALLER, job["id"])["error"], LAB_FAILED)


class ServerFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.service = Service(self.tmp.name, FakeLab(), rehearse_fn=fake_rehearse, start_worker=False)
        self.client = TestClient(server.create_app(self.service, FitVerifier(APP, jwks_client=FakeJwks())))

    def tearDown(self):
        self.tmp.cleanup()

    def test_deep_nesting_is_400(self):
        body = '{"text": ' + "[" * 30000 + "]" * 30000 + "}"
        r = self.client.post("/v1/validate", content=body, headers={"authorization": fit()})
        self.assertEqual(r.status_code, 400)
        self.assertIn("nested", r.json()["error"])

    def test_chunked_body_is_capped_while_reading(self):
        def chunks():
            for _ in range(70):
                yield b" " * 1024
        r = self.client.post("/v1/validate", content=chunks(), headers={"authorization": fit()})
        self.assertEqual(r.status_code, 400)
        self.assertIn("too large", r.json()["error"])

    def test_unexpected_error_is_json_500(self):
        self.service.lab_info = lambda: (_ for _ in ()).throw(RuntimeError("secret detail"))
        with self.assertLogs("dryrun", level="ERROR"):
            r = self.client.get("/v1/lab", headers={"authorization": fit()})
        self.assertEqual((r.status_code, r.json()), (500, {"error": "internal error"}))

    def test_health_reports_a_broken_worker(self):
        self.service.worker_error = "OSError"
        r = self.client.get("/healthz")
        self.assertEqual((r.status_code, r.json()), (503, {"ok": False}))


if __name__ == "__main__":
    unittest.main()


class SecondReviewTests(unittest.TestCase):
    """Fixes from the second review (12-15 evening)."""

    def test_stderr_message_is_a_refusal(self):
        lab = FakeLab(effects=shut_effects())
        lab.stderr_for = {"router ospf": "ospfd is not running"}
        raw = drain_plan(apply={"leaf3": {"vtysh": ["router ospf"]}},
                         backout={"leaf3": {"vtysh": ["router ospf"]}})
        r, _ = run(raw, lab)
        self.assertEqual(r["verdict"]["status"], "NO-GO", r["verdict"]["reasons"])
        self.assertIn("ospfd is not running", " ".join(r["verdict"]["reasons"]))

    def test_listing_every_host_is_still_blanket(self):
        raw = drain_plan(expect={"may_change": [
            "reach:web1->*", "reach:db1->*", "reach:noc1->*", "mtu:web1->*", "mtu:db1->*",
            "mtu:noc1->*", "bgp:*", "rib:*"]})
        r, _ = run(raw, FakeLab(effects=shut_effects()))
        self.assertEqual(r["verdict"]["status"], "NEEDS REVIEW", r["verdict"]["reasons"])
        self.assertIn("every host path", " ".join(r["verdict"]["reasons"]))

    def test_unreadable_config_counts_as_a_difference(self):
        before = {"leaf1": {"config": [checks.UNREADABLE], "links": {}}}
        self.assertEqual(checks.config_diff(before, before)[0]["device"], "leaf1")

    def test_destroy_runs_even_if_progress_fails(self):
        lab = FakeLab(effects=shut_effects())

        def progress(step):
            if step == "Removing the lab copy":
                raise OSError(28, "No space left on device")
        rh_result = __import__("dryrun.rehearse", fromlist=["rehearse"])
        from tests.test_rehearse import FakeClock
        clock = FakeClock()
        rh_result.rehearse(drain_plan(), lab, progress=progress, sleep=clock.sleep, clock=clock)
        self.assertEqual(lab.destroyed, 1)

    def test_failed_save_leaves_no_ghost_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = Service(tmp, FakeLab(), rehearse_fn=fake_rehearse, start_worker=False)

            def broken(job):
                raise OSError(28, "No space left on device")
            real, svc._save = svc._save, broken
            for _ in range(3):
                with self.assertRaises(OSError):
                    svc.submit(CALLER, PLAN, {})
            self.assertEqual(svc.jobs, {})
            svc._save = real
            self.assertEqual(svc.submit(CALLER, PLAN, {})["status"], "queued")

    def test_bgp_states_other_families(self):
        out = json.dumps({"ipv4Unicast": {"peers": {"10.255.1.0": {"state": "Established"}}},
                          "ipv6Unicast": {"peers": {"2001:db8::1": {"state": "Active"}}},
                          "l2VpnEvpn": {"peers": {"10.255.1.0": {"state": "Established"}}}})
        self.assertEqual(checks.bgp_states(out), {"10.255.1.0": "Established",
                                                  "2001:db8::1/ipv6Unicast": "Down",
                                                  "10.255.1.0/l2VpnEvpn": "Established"})
