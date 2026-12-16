"""Offline tests for jlc_cpl.py and jlc_lookup.py: no network, no KiCad.

    python3 -m unittest discover -s tests       # from the repo's top folder
"""
import csv
import io
import json
import math
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import jlc_cpl as cpl        # noqa: E402
import jlc_lookup as jl      # noqa: E402


def turned(pads, deg, shift=(0, 0)):
    """pads ({number: [(x, y)]}) turned by deg about the origin, then shifted"""
    return {n: [(cpl.rot(p, deg)[0] + shift[0], cpl.rot(p, deg)[1] + shift[1]) for p in pts] for n, pts in pads.items()}


# An SOIC-8 as KiCad draws it (pin 1 top left, y up), and LCSC's: the same pads a quarter turn round
SOIC8 = {str(i + 1): [(-2.7, 1.905 - 1.27 * i)] for i in range(4)}
SOIC8.update({str(8 - i): [(2.7, 1.905 - 1.27 * i)] for i in range(4)})
LED_KICAD = {"1": [(-0.79, 0)], "2": [(0.79, 0)]}                 # K on pad 1, on the left
LED_LCSC = {"1": [(0.75, 0)], "2": [(-0.75, 0)]}                  # A on pad 1, on the right: K still left


class Geometry(unittest.TestCase):
    def test_rot(self):
        x, y = cpl.rot((1, 0), 90)
        self.assertAlmostEqual(x, 0)
        self.assertAlmostEqual(y, 1)

    def test_by_number_finds_the_turn(self):
        for deg in (0, 90, 180, 270):
            lcsc = turned(SOIC8, -deg)                 # LCSC's drawn turned back by deg: we need +deg
            r, t, worst = cpl.by_number(SOIC8, lcsc)
            self.assertEqual(r, deg)
            self.assertLess(worst, 1e-6)

    def test_by_number_finds_the_shift(self):
        lcsc = turned(SOIC8, 0, (0, -1.5))            # LCSC's origin 1.5 mm off ours
        r, t, worst = cpl.by_number(SOIC8, lcsc)
        self.assertEqual(r, 0)
        self.assertAlmostEqual(t[1], 1.5)

    def test_no_fit(self):
        other = {str(i + 1): [(i * 3.0, 0)] for i in range(8)}
        self.assertIsNone(cpl.by_number(SOIC8, other))

    def test_mirrored_is_reported(self):
        fix, how, warn = cpl.match(SOIC8, cpl.mirror(SOIC8))
        self.assertIsNone(fix)
        self.assertIn("mirrored", how)


class PinNames(unittest.TestCase):
    def test_norm(self):
        self.assertEqual(cpl.norm("K_1", "1"), "K")
        self.assertEqual(cpl.norm("CATHODE"), "K")
        self.assertEqual(cpl.norm("-"), "K")            # (- is the cathode, + the anode)
        self.assertEqual(cpl.norm("+"), "A")
        self.assertEqual(cpl.norm("~{RESET}"), "RESET")

    def test_led_numbered_differently(self):
        """KiCad's K is pad 1, LCSC's A is: by number it would come out 180 degrees, by name it's right as it is"""
        r, _, _ = cpl.by_number(LED_KICAD, LED_LCSC)
        self.assertEqual(r, 180)                        # (the trap)
        fix, how, warn = cpl.match(LED_KICAD, LED_LCSC, {"1": "K", "2": "A"}, {"1": "A", "2": "K"})
        self.assertEqual(fix[0], 0)
        self.assertIn("pin name", how)
        self.assertEqual(warn, [])

    def test_diode_signed_pins(self):
        """C8598 (SOD-123 Schottky): LCSC's symbol names pad 1 "-" and its silkscreen bar, the cathode, is there too; KiCad's
        D_SOD-123 has K on pad 1, on the left as well: it goes as it is (it was turned 180 when + was taken for K)"""
        d_kicad = {"1": [(-1.65, 0)], "2": [(1.65, 0)]}
        d_lcsc = {"1": [(-1.70, 0)], "2": [(1.70, 0)]}
        fix, how, warn = cpl.match(d_kicad, d_lcsc, {"1": "K", "2": "A"},
                                   {"1": cpl.norm("-"), "2": cpl.norm("+")})
        self.assertEqual(fix[0], 0)
        self.assertIn("pin name", how)
        self.assertEqual(warn, [])

    def test_names_agree(self):
        kind, _ = cpl.compare_names(SOIC8, {"1": "VCC", "2": "X1", "8": "GND"}, {"1": "VCC", "2": "X1", "8": "GND"})
        self.assertEqual(kind, "same")

    def test_paired_names_agree(self):
        """an ESD part with I/O1 on two pins and I/O2 on two: the sets agree"""
        ours = {"1": "I/O1", "6": "I/O1", "3": "I/O2", "4": "I/O2", "2": "GND", "5": "VBUS"}
        theirs = {"1": "I/O1", "6": "I/O1", "3": "I/O2", "4": "I/O2", "2": "GND", "5": "VCC"}
        self.assertEqual(cpl.compare_names({}, ours, theirs)[0], "same")

    def test_polarised_without_names_warns(self):
        fix, how, warn = cpl.match(LED_KICAD, LED_KICAD, {"1": "K", "2": "A"}, {})
        self.assertEqual(fix[0], 0)
        self.assertTrue(warn)

    def test_asymmetric_polarised_without_names_is_quiet(self):
        """the layout settles it: pads on one side only"""
        pads = {"1": [(0, 0)], "2": [(1, 0)], "3": [(0, 2)]}
        fix, how, warn = cpl.match(pads, pads, {"1": "VIN", "2": "GND", "3": "OUT"}, {})
        self.assertEqual(warn, [])

    def test_names_used_twice_dont_block(self):
        ours = {"1": "OUT", "2": "FB", "4": "GND", "6": "GND", "9": "GND", "8": "IN"}
        theirs = {"1": "OUT", "2": "FB", "4": "GND", "6": "GND", "9": "EP", "8": "IN"}
        self.assertEqual(cpl.compare_names({}, ours, theirs)[0], "same")

    def test_unpolarised_without_names_is_quiet(self):
        fix, how, warn = cpl.match(LED_KICAD, LED_KICAD, {"1": "1", "2": "2"}, {})
        self.assertEqual(warn, [])

    def test_tidy_drops_small_shifts(self):
        self.assertEqual(cpl.tidy((180, (0.1, -0.05), 0.2)), {"rotation": 180, "dx": 0, "dy": 0})
        self.assertEqual(cpl.tidy((0, (0, 1.575), 0)), {"rotation": 0, "dx": 0, "dy": 1.575})


class Apply(unittest.TestCase):
    def test_top_rotation_and_shift(self):
        x, y, r, side = cpl.place(10, -20, 90, "top", {"rotation": 270, "dx": 0, "dy": 1.0})
        self.assertEqual(side, "Top")
        self.assertAlmostEqual(r, 0)                    # 90 + 270
        self.assertAlmostEqual(x, 9.0)                  # (0, 1) turned 90 degrees is (-1, 0)
        self.assertAlmostEqual(y, -20)

    def test_bottom_rotation(self):
        x, y, r, side = cpl.place(0, 0, 30, "bottom", {"rotation": 180, "dx": 0, "dy": 0})
        self.assertEqual(side, "Bottom")
        self.assertAlmostEqual(r, (180 - 30 + 180) % 360)

    def test_apply_filters_to_the_bom(self):
        pos = [{"Ref": "U1", "Package": "SOT-23", "PosX": "1", "PosY": "2", "Rot": "0", "Side": "top"},
               {"Ref": "TP1", "Package": "TestPoint", "PosX": "3", "PosY": "4", "Rot": "0", "Side": "top"},
               {"Ref": "U2", "Package": "QFN", "PosX": "5", "PosY": "6", "Rot": "90", "Side": "bottom"}]
        rows, fixed, bottom = cpl.apply(pos, {"U1", "U2"}, {"SOT-23": {"rotation": 180, "dx": 0, "dy": 0}})
        self.assertEqual([r[0] for r in rows], ["U1", "U2"])
        self.assertEqual(rows[0][3], "180.000000")
        self.assertEqual(fixed, ["U1"])
        self.assertEqual(bottom, ["U2"])

    def test_apply_cli(self):
        with tempfile.TemporaryDirectory() as d:
            p = lambda n: os.path.join(d, n)
            with open(p("pos.csv"), "w") as f:
                f.write("Ref,Val,Package,PosX,PosY,Rot,Side\nD1,LED,LED_0603,1.0,-2.0,0,top\n")
            with open(p("bom.csv"), "w") as f:
                f.write("Comment,Designator,Footprint,LCSC,Qty\nLED,D1,LED_0603,C2286,1\n")
            with open(p("fix.json"), "w") as f:
                json.dump({"_about": "x", "LED_0603": {"rotation": 90, "dx": 0, "dy": 0}}, f)
            cpl.apply_cli(["--pos", p("pos.csv"), "--bom", p("bom.csv"), "--fixes", p("fix.json"), "--out", p("cpl.csv")])
            rows = list(csv.DictReader(open(p("cpl.csv"))))
            self.assertEqual(rows[0]["Designator"], "D1")
            self.assertEqual(rows[0]["Rotation"], "90.000000")
            self.assertEqual(rows[0]["Layer"], "Top")


class Lookup(unittest.TestCase):
    ITEM = {"componentPrices": [{"startNumber": 1, "productPrice": 0.5}, {"startNumber": 10, "productPrice": 0.3}],
            "componentLibraryType": "expand", "preferredComponentFlag": True, "componentProductType": 2}

    def test_price_breaks(self):
        self.assertEqual(jl.price(self.ITEM, 1), 0.5)
        self.assertEqual(jl.price(self.ITEM, 9), 0.5)
        self.assertEqual(jl.price(self.ITEM, 10), 0.3)

    def test_lib_and_pcba(self):
        self.assertEqual(jl.lib(self.ITEM), "pref-ext")
        self.assertEqual(jl.lib(dict(self.ITEM, componentLibraryType="base")), "basic")
        self.assertEqual(jl.lib(dict(self.ITEM, preferredComponentFlag=None)), "ext?")
        self.assertEqual(jl.pcba(self.ITEM), "std-only")
        self.assertEqual(jl.pcba(dict(self.ITEM, componentProductType=0)), "econ")

    def test_is_code(self):
        self.assertTrue(jl.is_code("C8959"))
        self.assertFalse(jl.is_code("100nF"))

    def test_bom_codes(self):
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as f:
            f.write("Comment,Designator,LCSC,Qty\nR,R1,c25804,1\nX,J1,,1\nR,R2,C25804,1\n")
        try:
            self.assertEqual(jl.bom_codes(f.name), ["C25804"])
        finally:
            os.remove(f.name)

    def test_easyeda2kicad_from_env(self):
        with tempfile.NamedTemporaryFile(delete=False) as f:
            pass
        old = os.environ.get("EASYEDA2KICAD")
        os.environ["EASYEDA2KICAD"] = f.name
        try:
            self.assertEqual(jl.easyeda2kicad(), f.name)
        finally:
            os.remove(f.name)
            if old is None:
                del os.environ["EASYEDA2KICAD"]
            else:
                os.environ["EASYEDA2KICAD"] = old

    def test_download_pdf_rejects_pages(self):
        with tempfile.TemporaryDirectory() as d:
            page = os.path.join(d, "page.html")
            open(page, "w").write("<html>not a pdf</html>")
            self.assertFalse(jl.download_pdf("file://" + page, os.path.join(d, "out.pdf")))
            pdf = os.path.join(d, "real.pdf")
            open(pdf, "wb").write(b"%PDF-1.4 test")
            self.assertTrue(jl.download_pdf("file://" + pdf, os.path.join(d, "out.pdf")))


if __name__ == "__main__":
    unittest.main()
