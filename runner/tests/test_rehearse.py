import json
import unittest

from dryrun import checks, rehearse as rh
from dryrun.change import ChangeError
from dryrun.lab import LabError
from tests.fakelab import FakeLab, INVENTORY, healthy_state


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def run(raw, lab, **timing):
    clock = FakeClock()
    steps = []
    t = rh.Timing(**timing) if timing else rh.Timing()
    result = rh.rehearse(raw, lab, progress=steps.append, timing=t, sleep=clock.sleep,
                         clock=clock, wall=lambda: 1765800000.0)
    return result, steps


SHUT = "neighbor 10.255.1.4 shutdown"
UNSHUT = "no neighbor 10.255.1.4 shutdown"


def shut_effects():
    return {SHUT: {"bgp:leaf3~spine1": "Shutdown", "bgp:spine1~leaf3": "Down",
                   "rib:leaf3~10.1.1.0/24": 1, "rib:leaf3~10.1.2.0/24": 1},
            UNSHUT: {k: v for k, v in healthy_state().items() if k in (
                "bgp:leaf3~spine1", "bgp:spine1~leaf3", "rib:leaf3~10.1.1.0/24",
                "rib:leaf3~10.1.2.0/24")}}


def drain_plan(**over):
    raw = {"apply": {"leaf3": {"vtysh": ["router bgp 65103", " " + SHUT]}},
           "backout": {"leaf3": {"vtysh": ["router bgp 65103", " " + UNSHUT]}},
           "expect": {"may_change": ["bgp:leaf3~spine1", "bgp:spine1~leaf3", "rib:leaf3~*"]}}
    raw.update(over)
    return raw


class ParserTests(unittest.TestCase):
    def test_bgp_states(self):
        out = json.dumps({"ipv4Unicast": {"peers": {
            "10.255.1.0": {"state": "Established", "peerState": "OK"},
            "10.255.2.0": {"state": "Idle", "peerState": "Admin"},
            "10.255.3.0": {"state": "Idle (Admin)"},
            "10.255.4.0": {"state": "Connect", "peerState": "OK"}}}})
        self.assertEqual(checks.bgp_states(out), {"10.255.1.0": "Established", "10.255.2.0": "Shutdown",
                                                  "10.255.3.0": "Shutdown", "10.255.4.0": "Down"})

    def test_bgp_states_bad_input(self):
        for bad in ["", "not json", "{}", '{"ipv4Unicast": null}', "% Unknown command"]:
            self.assertEqual(checks.bgp_states(bad), {})

    def test_rib_counts_lab_prefixes_and_installed_hops(self):
        out = json.dumps({
            "10.1.3.0/24": [{"selected": True, "nexthops": [{"fib": True}, {"fib": True}]}],
            "10.1.1.0/24": [{"selected": True, "nexthops": [{"directlyConnected": True}]}],
            "10.9.9.0/24": [{"selected": False, "nexthops": [{"fib": True}]}],
            "10.8.8.0/24": [{"selected": True, "nexthops": [{"fib": False, "active": False}]}],
            "172.31.254.0/24": [{"selected": True, "nexthops": [{"directlyConnected": True}]}],
            "198.51.100.0/24": [{"selected": True, "nexthops": [{"fib": True}]}],
            "0.0.0.0/0": [{"selected": True, "nexthops": [{"fib": True}]}],
            "garbage": [{"selected": True}]})
        # Every prefix counts (a new default route or a 192.168 route is a change), except the
        # lab's management network, which is not part of the network under test.
        self.assertEqual(checks.rib(out), {"10.1.3.0/24": 2, "10.1.1.0/24": 1, "10.8.8.0/24": 0,
                                           "198.51.100.0/24": 1, "0.0.0.0/0": 1})

    def test_rib_ipv6_skips_link_local(self):
        out = json.dumps({"fe80::/64": [{"selected": True, "nexthops": [{"fib": True}] * 3}],
                          "2001:db8::/64": [{"selected": True, "nexthops": [{"fib": True}]}],
                          "::/0": [{"selected": True, "nexthops": [{"fib": True}]}]})
        self.assertEqual(checks.rib(out), {"2001:db8::/64": 1, "::/0": 1})
        self.assertEqual(checks.rib("[1, 2]"), {})

    def test_snapshot_of_healthy_fake_matches_state(self):
        lab = FakeLab()
        lab.deploy()
        self.assertEqual(checks.snapshot(lab, INVENTORY), dict(sorted(healthy_state().items())))
        self.assertEqual(checks.healthy(checks.snapshot(lab, INVENTORY), INVENTORY), [])

    def test_mtu_ping_flushes_the_hosts_path_mtu_cache_first(self):
        lab = FakeLab()
        lab.deploy()
        checks._ping(lab, "web1", "10.1.2.10", mtu=True)
        self.assertEqual([argv for _, argv in lab.calls],
                         [("ip", "route", "flush", "cache"),
                          ("ping", "-c", "2", "-W", "1", "-q", "-M", "do", "-s", "1472", "10.1.2.10")])

    def test_ping_plan_covers_all_pairs(self):
        jobs = checks.plan_pings(INVENTORY)
        self.assertEqual(len(jobs), 3 * 2 * 2 + 5)
        self.assertIn(("mtu:web1->db1", "web1", "10.1.2.10", True), jobs)


class RehearseTests(unittest.TestCase):
    def test_go_for_a_clean_drain(self):
        lab = FakeLab(effects=shut_effects())
        r, steps = run(drain_plan(), lab)
        self.assertEqual(r["verdict"]["status"], "GO", r["verdict"]["reasons"])
        self.assertTrue(r["verdict"]["rollback_ok"])
        self.assertEqual((lab.deployed, lab.destroyed), (1, 1))
        self.assertEqual(steps[0], "Starting a fresh copy of the lab")
        self.assertEqual(len(r["receipt"]), 64)

    def test_no_go_when_change_hits_something_unexpected(self):
        eff = shut_effects()
        eff[SHUT] = {**eff[SHUT], "reach:noc1->spine1": False}
        r, _ = run(drain_plan(), FakeLab(effects=eff))
        self.assertEqual(r["verdict"]["status"], "NO-GO")
        self.assertEqual([d["check"] for d in r["verdict"]["unexpected"]], ["reach:noc1->spine1"])

    def test_no_go_when_backout_forgets_something(self):
        eff = shut_effects()
        eff[UNSHUT] = {"bgp:leaf3~spine1": "Established"}       # spine side and routes stay down
        lab = FakeLab(effects=eff)
        r, _ = run(drain_plan(), lab)
        self.assertEqual(r["verdict"]["status"], "NO-GO")
        self.assertFalse(r["verdict"]["rollback_ok"])
        self.assertGreater(r["timings"]["backout_s"], rh.Timing().backout_max_s - 1)

    def test_typo_line_is_a_no_go_not_a_crash(self):
        lab = FakeLab(effects=shut_effects(), bad_lines={"neighbor 10.255.1.4 shutdwn"})
        raw = drain_plan(apply={"leaf3": {"vtysh": ["router bgp 65103", " neighbor 10.255.1.4 shutdwn"]}})
        r, _ = run(raw, lab)
        self.assertEqual(r["verdict"]["status"], "NO-GO")
        self.assertIn("Unknown command", " ".join(r["verdict"]["reasons"]))

    def test_unknown_device_needs_review_and_is_never_touched(self):
        raw = drain_plan(apply={"core9": {"vtysh": ["router bgp 1"]}}, backout={"core9": {"vtysh": ["router bgp 1"]}},
                         expect={"may_change": []})
        lab = FakeLab()
        r, _ = run(raw, lab)
        self.assertEqual(r["verdict"]["status"], "NEEDS REVIEW")
        self.assertFalse(any(node == "core9" for node, _ in lab.calls))

    def test_bad_plan_never_deploys(self):
        lab = FakeLab()
        with self.assertRaises(ChangeError):
            run({"apply": {"leaf1": {"vtysh": ["start-shell"]}}}, lab)
        self.assertEqual(lab.deployed, 0)

    def test_lab_that_never_converges_is_a_lab_error_and_is_destroyed(self):
        lab = FakeLab(warmup_polls=10_000)
        with self.assertRaises(LabError):
            run(drain_plan(), lab)
        self.assertEqual(lab.destroyed, 1)

    def test_waits_for_slow_convergence(self):
        lab = FakeLab(effects=shut_effects(), warmup_polls=3)
        r, _ = run(drain_plan(), lab)
        self.assertEqual(r["verdict"]["status"], "GO")
        self.assertGreater(r["timings"]["baseline_s"], 3 * rh.Timing().poll_s)

    def test_receipt_covers_the_result(self):
        r, _ = run(drain_plan(), FakeLab(effects=shut_effects()))
        body = {k: v for k, v in r.items() if k != "receipt"}
        import hashlib
        self.assertEqual(r["receipt"], hashlib.sha256(rh.canonical(body).encode()).hexdigest())
        body["verdict"]["status"] = "GO!"
        self.assertNotEqual(r["receipt"], hashlib.sha256(rh.canonical(body).encode()).hexdigest())


if __name__ == "__main__":
    unittest.main()
