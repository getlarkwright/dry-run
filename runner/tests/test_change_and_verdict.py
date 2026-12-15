import unittest

from dryrun import change as ch
from dryrun import verdict as vd

LAB = {"spine1", "spine2", "leaf1", "leaf2", "leaf3"}


def plan(**over):
    base = {"apply": {"leaf3": {"vtysh": ["router bgp 65103", " neighbor 10.255.1.4 shutdown"]}},
            "backout": {"leaf3": {"vtysh": ["router bgp 65103", " no neighbor 10.255.1.4 shutdown"]}},
            "expect": {"may_change": ["bgp:leaf3~spine1", "bgp:spine1~leaf3"]}}
    base.update(over)
    return base


class ParseTests(unittest.TestCase):
    def test_valid_plan(self):
        c, missing = ch.parse(plan(), LAB)
        self.assertEqual(missing, [])
        self.assertEqual(c.apply["leaf3"].vtysh[1], " neighbor 10.255.1.4 shutdown")
        self.assertTrue(c.expected("bgp:leaf3~spine1"))
        self.assertFalse(c.expected("reach:web1->db1"))

    def test_vtysh_as_one_string(self):
        c, _ = ch.parse(plan(apply={"leaf1": {"vtysh": "router bgp 65101\n network 10.9.9.0/24\n"}}), LAB)
        self.assertEqual(c.apply["leaf1"].vtysh, ("router bgp 65101", " network 10.9.9.0/24"))

    def test_shell_escapes_refused(self):
        for bad in ["start-shell", "do show run", "write memory", "copy running-config startup-config",
                    "configure file /etc/passwd", "show ip bgp", "debug bgp", "terminal length 0"]:
            with self.subTest(bad=bad), self.assertRaises(ch.ChangeError):
                ch.parse(plan(apply={"leaf1": {"vtysh": [bad]}}), LAB)

    def test_non_printable_and_long_lines_refused(self):
        for bad in ["router bgp 1\x00", "router bgp 1\n\x1b[2J", "neighbor " + "x" * 300]:
            with self.subTest(bad=repr(bad)[:30]), self.assertRaises(ch.ChangeError):
                ch.parse(plan(apply={"leaf1": {"vtysh": [bad]}}), LAB)

    def test_too_many_lines_and_devices(self):
        with self.assertRaises(ch.ChangeError):
            ch.parse(plan(apply={"leaf1": {"vtysh": ["router bgp 1"] * 201}}), LAB)
        with self.assertRaises(ch.ChangeError):
            ch.parse(plan(apply={f"r{i}": {"vtysh": ["router bgp 1"]} for i in range(11)}), LAB)

    def test_links(self):
        c, _ = ch.parse(plan(apply={"leaf2": {"links": [{"iface": "eth1", "mtu": 1400}]}}), LAB)
        self.assertEqual(c.apply["leaf2"].links[0].mtu, 1400)
        for bad in [{"iface": "eth1; reboot", "mtu": 1400}, {"iface": "eth1", "mtu": 100},
                    {"iface": "eth1", "mtu": True}, {"iface": "eth1"}, {"iface": "eth1", "state": "off"},
                    {"iface": "eth1", "mtu": 1500, "cmd": "x"}]:
            with self.subTest(bad=bad), self.assertRaises(ch.ChangeError):
                ch.parse(plan(apply={"leaf2": {"links": [bad]}}), LAB)

    def test_unknown_device_is_untestable_not_error(self):
        _, missing = ch.parse(plan(apply={"core-sw9": {"vtysh": ["router bgp 1"]}}), LAB)
        self.assertEqual(missing, ["core-sw9"])

    def test_bad_shapes(self):
        for bad in [None, [], "x", {"apply": {}}, {"apply": {"leaf1": []}}, {"surprise": 1, **plan()},
                    plan(expect={"may_change": "rib:*"}), plan(expect={"may_change": ["rm -rf /"]}),
                    plan(expect={"after": [{"check": "reach:*", "value": True}]}),
                    plan(expect={"after": [{"check": "reach:a->b"}]}),
                    {"apply": {"Bad Name": {"vtysh": ["router bgp 1"]}}}]:
            with self.subTest(bad=str(bad)[:60]), self.assertRaises(ch.ChangeError):
                ch.parse(bad, LAB)


BASE = {"reach:web1->db1": True, "reach:noc1->web1": True, "mtu:web1->db1": True,
        "bgp:leaf3~spine1": "Established", "bgp:spine1~leaf3": "Established",
        "rib:leaf1~10.1.3.0/24": 2}


class VerdictTests(unittest.TestCase):
    def decide(self, after, backout=None, **kw):
        c, missing = ch.parse(kw.pop("raw", plan()), LAB)
        return vd.decide(c, BASE, after, BASE if backout is None else backout,
                         kw.get("apply_errors", []), kw.get("backout_errors", []), missing)

    def test_go_when_only_expected_changes_and_rollback_restores(self):
        after = {**BASE, "bgp:leaf3~spine1": "Idle", "bgp:spine1~leaf3": "Active"}
        v = self.decide(after)
        self.assertEqual(v.status, vd.GO, v.reasons)
        self.assertTrue(v.rollback_ok)
        self.assertEqual(len(v.expected), 2)

    def test_no_go_on_unexpected_change(self):
        after = {**BASE, "bgp:leaf3~spine1": "Idle", "reach:noc1->web1": False}
        v = self.decide(after)
        self.assertEqual(v.status, vd.NO_GO)
        self.assertEqual([d["check"] for d in v.unexpected], ["reach:noc1->web1"])

    def test_no_go_when_rollback_does_not_restore(self):
        v = self.decide(dict(BASE), backout={**BASE, "rib:leaf1~10.1.3.0/24": 1})
        self.assertEqual(v.status, vd.NO_GO)
        self.assertFalse(v.rollback_ok)
        self.assertIn("did not restore", " ".join(v.reasons))

    def test_no_go_on_refused_line(self):
        v = self.decide(dict(BASE), apply_errors=["leaf3: % Unknown command: nieghbor"])
        self.assertEqual(v.status, vd.NO_GO)

    def test_no_go_when_after_assertion_fails(self):
        raw = plan(expect={"may_change": [], "after": [{"check": "reach:noc1->web1", "value": False}]})
        v = self.decide(dict(BASE), raw=raw)
        self.assertEqual(v.status, vd.NO_GO)
        self.assertEqual(v.failed_assertions[0]["got"], True)

    def test_needs_review_when_device_not_in_lab(self):
        raw = plan(apply={"core-sw9": {"vtysh": ["router bgp 1"]}}, backout={"core-sw9": {"vtysh": ["router bgp 1"]}})
        v = self.decide(dict(BASE), raw=raw)
        self.assertEqual(v.status, vd.NEEDS_REVIEW)

    def test_needs_review_without_backout(self):
        c, _ = ch.parse(plan(backout=None, expect={"may_change": []}), LAB)
        v = vd.decide(c, BASE, dict(BASE), None, [], [], [])
        self.assertEqual(v.status, vd.NEEDS_REVIEW)
        self.assertFalse(v.rollback_ok)

    def test_broken_beats_untestable(self):
        raw = plan(apply={"leaf3": {"vtysh": ["router bgp 65103"]}, "core-sw9": {"vtysh": ["router bgp 1"]}})
        v = self.decide({**BASE, "reach:web1->db1": False}, raw=raw)
        self.assertEqual(v.status, vd.NO_GO)

    def test_diff_sees_added_and_removed_checks(self):
        d = vd.diff({"a": 1, "b": 2}, {"b": 2, "c": 3})
        self.assertEqual([x["check"] for x in d], ["a", "c"])


if __name__ == "__main__":
    unittest.main()
