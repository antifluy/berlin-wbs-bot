"""WBS rules, Jobcenter limits and chance calculation."""
import unittest

from support import mkad, mkcfg
from wbsbot.wbs import (
    _wbs_label_match, is_wg, jc_base, jc_heat, jobcenter_chance,
    parse_wbs_detail, wbs_fit, wbs_income_limit,
)


class WbsTests(unittest.TestCase):
    def test_income_limits(self):
        self.assertEqual(wbs_income_limit(100, 1), 12000)
        self.assertEqual(wbs_income_limit(100, 2), 18000)
        self.assertEqual(wbs_income_limit(100, 3), 22100)
        self.assertEqual(wbs_income_limit(100, 3, children=1), 22600)
        self.assertEqual(wbs_income_limit(140, 1), 16800)
        self.assertEqual(wbs_income_limit(160, 1), 19200)
        self.assertEqual(wbs_income_limit(180, 1), 21600)
        self.assertEqual(wbs_income_limit(220, 1), 26400)
        # Unknown level and household < 1 fall back safely.
        self.assertEqual(wbs_income_limit(999, 1), 12000)
        self.assertEqual(wbs_income_limit(100, 0), 12000)

    def test_parse_wbs_detail(self):
        self.assertEqual(parse_wbs_detail(""), ("", False))
        self.assertEqual(parse_wbs_detail("WBS 100 erforderlich"), ("WBS 100", False))
        self.assertEqual(parse_wbs_detail("WBS 140 - 220 möglich"), ("WBS 140–220", False))
        self.assertEqual(parse_wbs_detail("160 % WBS nötig"), ("WBS 160", False))
        self.assertEqual(parse_wbs_detail("WBS 100 oder WBS 100"), ("WBS 100", False))
        label, special = parse_wbs_detail(
            "Wohnung für Personen mit besonderem Wohnbedarf, WBS 100")
        self.assertEqual(label, "WBS 100")
        self.assertTrue(special)
        self.assertEqual(parse_wbs_detail("WBS 999"), ("", False))

    def test_label_match(self):
        self.assertTrue(_wbs_label_match("", 100))
        self.assertTrue(_wbs_label_match("WBS 100", 100))
        self.assertFalse(_wbs_label_match("WBS 100", 140))
        self.assertTrue(_wbs_label_match("WBS 100–160", 100))
        self.assertTrue(_wbs_label_match("WBS 100–160", 140))
        self.assertFalse(_wbs_label_match("WBS 100–160", 180))

    def test_wbs_fit(self):
        plain = mkad("a:1", "howoge", "https://x/1", wbs="none")
        self.assertEqual(wbs_fit(plain, 100), (True, "не нужен"))
        labelled = mkad("a:2", "howoge", "https://x/2", wbs="required")
        labelled.wbs_label = "WBS 100"
        ok, text = wbs_fit(labelled, 100)
        self.assertTrue(ok)
        self.assertIn("подходит", text)
        bad, text = wbs_fit(labelled, 140)
        self.assertFalse(bad)
        self.assertIn("не подходит", text)
        special = mkad("a:3", "howoge", "https://x/3", wbs="required")
        special.wbs_special = True
        self.assertFalse(wbs_fit(special, 100)[0])
        required = mkad("a:4", "howoge", "https://x/4", wbs="required")
        ok, text = wbs_fit(required, 100)
        self.assertTrue(ok)
        self.assertIn("уровень не указан", text)
        unknown = mkad("a:5", "howoge", "https://x/5", wbs="unknown")
        self.assertIn("неизвестно", wbs_fit(unknown, 100)[1])
        # Bad level value must not crash.
        self.assertEqual(wbs_fit(plain, "abc"), (True, "не нужен"))

    def test_is_wg(self):
        self.assertTrue(is_wg(mkad("a:1", "ka", "https://x/1", title="WG-Zimmer")))
        self.assertTrue(is_wg(mkad("a:2", "ka", "https://x/2",
                                   body="Schöne Wohngemeinschaft")))
        self.assertTrue(is_wg(mkad("a:3", "ka", "https://x/3", body="Co-Living")))
        self.assertFalse(is_wg(mkad("a:4", "ka", "https://x/4",
                                    title="2-Zimmer-Wohnung", body="ruhige Lage")))

    def test_jobcenter_tables(self):
        self.assertEqual(jc_base(1), 449.0)
        self.assertEqual(jc_base(5), 903.72)
        self.assertAlmostEqual(jc_base(6), 903.72 + 106.32)
        self.assertEqual(jc_base(1, social=True), 494.0)
        self.assertAlmostEqual(jc_base(6, social=True), 994.5 + 117.0)
        self.assertEqual(jc_heat(1), 133.0)
        self.assertAlmostEqual(jc_heat(6), 271.32 + 31.0)

    def test_jobcenter_chance_levels(self):
        cfg = mkcfg()
        mk = lambda price, **kw: mkad("a:1", "howoge", "https://x/1",
                                      price=price, **kw)
        self.assertEqual(jobcenter_chance(mk(None), cfg)[0], "unknown")
        self.assertEqual(jobcenter_chance(mk(500), cfg)[0], "high")
        self.assertEqual(jobcenter_chance(mk(600), cfg)[0], "medium")
        self.assertEqual(jobcenter_chance(mk(650), cfg)[0], "low")
        self.assertEqual(jobcenter_chance(mk(800), cfg)[0], "no")
        level, note = jobcenter_chance(mk(700), cfg)
        self.assertEqual(level, "no")
        self.assertIn("лимит 582", note)
        self.assertIn("выше на 118", note)
        # WBS flat: social limit is higher (494 + 133 = 627).
        wbs_ad = mk(600, wbs="required")
        self.assertEqual(jobcenter_chance(wbs_ad, cfg)[0], "high")
        self.assertIn("WBS-жильё", jobcenter_chance(wbs_ad, cfg)[1])
        # Big flat lowers the chance by one step and says why.
        big = mkad("a:2", "howoge", "https://x/2", price=500, size=60.0)
        level, note = jobcenter_chance(big, cfg)
        self.assertEqual(level, "medium")
        self.assertIn("площадь", note)
        # Household size changes the limit.
        cfg2 = mkcfg()
        cfg2["household_size"] = 3
        self.assertEqual(jobcenter_chance(mk(700), cfg2)[0], "high")


if __name__ == "__main__":
    unittest.main()
