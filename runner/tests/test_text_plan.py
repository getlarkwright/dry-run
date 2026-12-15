import unittest

from dryrun import change as ch

TEXT = """# drain spine1 from leaf3 for a cable swap
APPLY leaf3
router bgp 65103
 neighbor 10.255.1.4 shutdown
link eth1 mtu 1400

backout leaf3:
router bgp 65103
 no neighbor 10.255.1.4 shutdown
LINK eth1 MTU 1500

MAY CHANGE
bgp:leaf3~spine1, bgp:spine1~leaf3
rib:leaf3~*

Must hold:
reach:noc1->web1 = true
"""
LAB = {"spine1", "spine2", "leaf1", "leaf2", "leaf3"}


class TextPlanTests(unittest.TestCase):
    def test_parses_all_sections(self):
        raw = ch.parse_text(TEXT)
        self.assertEqual(raw["apply"]["leaf3"]["vtysh"], ["router bgp 65103", " neighbor 10.255.1.4 shutdown"])
        self.assertEqual(raw["apply"]["leaf3"]["links"], [{"iface": "eth1", "mtu": 1400}])
        self.assertEqual(raw["backout"]["leaf3"]["links"], [{"iface": "eth1", "mtu": 1500}])
        self.assertEqual(raw["expect"]["may_change"], ["bgp:leaf3~spine1", "bgp:spine1~leaf3", "rib:leaf3~*"])
        self.assertEqual(raw["expect"]["after"], [{"check": "reach:noc1->web1", "value": True}])
        change, missing = ch.parse(raw, LAB)
        self.assertEqual(missing, [])
        self.assertTrue(change.expected("rib:leaf3~10.1.1.0/24"))

    def test_round_trip(self):
        raw = ch.parse_text(TEXT)
        self.assertEqual(ch.parse_text(ch.to_text(raw)), raw)

    def test_no_backout_section(self):
        raw = ch.parse_text("APPLY leaf1\nrouter bgp 65101\n network 10.9.9.0/24\n")
        self.assertNotIn("backout", raw)

    def test_errors_name_the_line(self):
        cases = {"router bgp 1\n": "line 1",
                 "APPLY leaf1\nlink eth1 speed 10\n": "line 2",
                 "APPLY leaf1\nlink eth1 mtu big\n": "line 2",
                 "MUST HOLD\nreach:a->b\n": "line 2"}
        for text, where in cases.items():
            with self.subTest(text=text), self.assertRaises(ch.ChangeError) as e:
                ch.parse_text(text)
            self.assertIn(where, str(e.exception))

    def test_dangerous_lines_still_refused_after_text_parse(self):
        raw = ch.parse_text("APPLY leaf1\nstart-shell\n")
        with self.assertRaises(ch.ChangeError):
            ch.parse(raw, LAB)

    def test_limits(self):
        with self.assertRaises(ch.ChangeError):
            ch.parse_text("x" * 40_000)
        with self.assertRaises(ch.ChangeError):
            ch.parse_text(None)


if __name__ == "__main__":
    unittest.main()
