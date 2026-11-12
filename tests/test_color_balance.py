import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "skills" / "video-color" / "scripts"))

from balance import checks, drift, next_cdl, solve, source_clipped  # noqa: E402
from stats import hue_chroma, luma  # noqa: E402

TARGETS = json.loads((ROOT / "skills" / "video-color" / "assets" / "house_look.json")
                     .read_text())["targets"]
K = 0.78
SKIN = (235, 208, 195)  # hue ~124 degrees, inside the skin range


def region(rgb, clip_pct=0.0):
    hue, chroma = hue_chroma(rgb)
    return {"luma": luma(rgb), "rgb": tuple(rgb), "hue": hue, "chroma": chroma,
            "clip_pct": clip_pct, "black": 10.0}


def scaled(rgb, target_y):
    f = target_y / luma(rgb)
    return tuple(c * f for c in rgb)


def measurement(face=None, frame=(140, 140, 140), background=None, neutral=None,
                clip_pct=0.0):
    return {
        "frame": region(frame, clip_pct),
        "face": region(face) if face else None,
        "background": region(background) if background else None,
        "neutral": {"rgb": tuple(neutral), "chroma": hue_chroma(neutral)[1]} if neutral else None,
    }


class FakePipeline:
    """Models Resolve as channel' = channel * slope ** exponent."""

    def __init__(self, base: dict, exponent: float = 1 / K, ignore_slope: bool = False):
        self.base = base
        self.exponent = exponent
        self.ignore_slope = ignore_slope
        self.cdl = None
        self.calls = 0

    def set_cdl(self, cdl):
        self.calls += 1
        self.cdl = cdl

    def _apply(self, rgb):
        if rgb is None or self.ignore_slope:
            return rgb
        return tuple(c * s ** self.exponent for c, s in zip(rgb, self.cdl["slope"]))

    def measure(self, cdl):
        b = self.base
        return measurement(face=self._apply(b.get("face")), frame=self._apply(b["frame"]),
                           background=self._apply(b.get("background")),
                           neutral=self._apply(b.get("neutral")))


def mid(lo_hi):
    return (lo_hi[0] + lo_hi[1]) / 2


class SolveTest(unittest.TestCase):
    def test_converges_to_face_target(self):
        for exponent in (1 / K, 1.0):
            fake = FakePipeline({"face": scaled(SKIN, 215), "frame": (180, 180, 180),
                                 "background": (200, 200, 200), "neutral": (230, 230, 230)},
                                exponent=exponent)
            cdl, m, flags = solve(fake.measure, fake.set_cdl, "on_camera", K, TARGETS)
            lo, hi = TARGETS["on_camera"]["face_y"]
            self.assertTrue(lo <= m["face"]["luma"] <= hi, (exponent, m["face"]["luma"]))
            self.assertLessEqual(fake.calls, 3)
            self.assertEqual(flags, [])
            self.assertLess(cdl["slope"][0], 1.0)

    def test_wb_corrects_cast_partially(self):
        neutral = (240, 220, 190)
        self.assertGreater(hue_chroma(neutral)[1], TARGETS["neutral_chroma_max"] + 5)
        fake = FakePipeline({"face": scaled(SKIN, 162), "frame": (140, 140, 140),
                             "neutral": neutral})
        before = checks(measurement(face=scaled(SKIN, 162), frame=(140, 140, 140), neutral=neutral),
                        "on_camera", TARGETS)
        self.assertTrue(any(f.startswith("white balance off") for f in before), before)
        cdl, m, flags = solve(fake.measure, fake.set_cdl, "on_camera", K, TARGETS)
        self.assertLessEqual(m["neutral"]["chroma"], TARGETS["neutral_chroma_max"])
        self.assertGreater(cdl["slope"][2], cdl["slope"][0])
        self.assertFalse(any("white balance" in f for f in flags), flags)

    def test_no_face_uses_frame_mean_and_flags(self):
        fake = FakePipeline({"frame": (200, 200, 200)})
        cdl, m, flags = solve(fake.measure, fake.set_cdl, "on_camera", K, TARGETS)
        lo, hi = TARGETS["on_camera"]["frame_y"]
        self.assertTrue(lo <= m["frame"]["luma"] <= hi, m["frame"]["luma"])
        self.assertTrue(any("face not found" in f for f in flags), flags)

    def test_non_converging_stops_at_3_and_flags(self):
        fake = FakePipeline({"face": scaled(SKIN, 100), "frame": (140, 140, 140)},
                            ignore_slope=True)
        cdl, m, flags = solve(fake.measure, fake.set_cdl, "on_camera", K, TARGETS)
        self.assertEqual(fake.calls, 3)
        lo, hi = TARGETS["on_camera"]["face_y"]
        self.assertIn(f"face too dark (Y' 100, target {lo}-{hi})", flags)

    def test_night_targets(self):
        fake = FakePipeline({"frame": (140, 140, 140)})
        cdl, m, flags = solve(fake.measure, fake.set_cdl, "night", K, TARGETS)
        lo, hi = TARGETS["night"]["frame_y"]
        self.assertTrue(lo <= m["frame"]["luma"] <= hi, m["frame"]["luma"])
        self.assertEqual(flags, [])

    def test_broll_targets(self):
        fake = FakePipeline({"frame": (70, 70, 70)})
        cdl, m, flags = solve(fake.measure, fake.set_cdl, "broll", K, TARGETS)
        lo, hi = TARGETS["broll"]["frame_y"]
        self.assertTrue(lo <= m["frame"]["luma"] <= hi, m["frame"]["luma"])


class NextCdlTest(unittest.TestCase):
    IDENTITY = {"slope": [1, 1, 1], "offset": [0, 0, 0], "power": [1, 1, 1], "sat": 1}

    def test_step_is_clamped(self):
        m = measurement(face=scaled(SKIN, 40), frame=(40, 40, 40))
        cdl = next_cdl(self.IDENTITY, m, "on_camera", K, TARGETS)
        self.assertEqual(cdl["slope"], [1.33, 1.33, 1.33])
        self.assertEqual(cdl["offset"], [0, 0, 0])
        self.assertEqual(cdl["power"], [1, 1, 1])

    def test_total_slope_is_clamped(self):
        m = measurement(face=scaled(SKIN, 40), frame=(40, 40, 40))
        start = dict(self.IDENTITY, slope=[1.5, 1.5, 1.5])
        self.assertEqual(next_cdl(start, m, "on_camera", K, TARGETS)["slope"], [1.6, 1.6, 1.6])

    def test_wb_step_is_clamped_to_6_percent(self):
        m = measurement(face=scaled(SKIN, 162), frame=(140, 140, 140), neutral=(250, 220, 150))
        slope = next_cdl(self.IDENTITY, m, "on_camera", K, TARGETS)["slope"]
        self.assertAlmostEqual(slope[2], 1.06, places=2)
        self.assertGreaterEqual(slope[0], 0.94 - 1e-9)

    def test_exposure_and_wb_together_stay_within_one_step(self):
        # far too dark (exposure wants the full +33%) and a yellow cast (blue wants +6% more)
        m = measurement(face=scaled(SKIN, 40), frame=(40, 40, 40), neutral=(250, 220, 150))
        slope = next_cdl(self.IDENTITY, m, "on_camera", K, TARGETS)["slope"]
        self.assertLessEqual(max(slope), 1.33)
        self.assertEqual(slope[2], 1.33)
        m = measurement(face=scaled(SKIN, 400), frame=(250, 250, 250), neutral=(150, 220, 250))
        slope = next_cdl(self.IDENTITY, m, "on_camera", K, TARGETS)["slope"]
        self.assertGreaterEqual(min(slope), 0.75)

    def test_no_wb_below_threshold(self):
        m = measurement(face=scaled(SKIN, mid(TARGETS["on_camera"]["face_y"])),
                        frame=(140, 140, 140), neutral=(232, 230, 228))
        slope = next_cdl(self.IDENTITY, m, "on_camera", K, TARGETS)["slope"]
        self.assertAlmostEqual(slope[0], slope[2])


class ChecksTest(unittest.TestCase):
    def test_yellow_flag(self):
        m = measurement(face=scaled(SKIN, 162))
        m["face"]["hue"] = 141.0
        flags = checks(m, "on_camera", TARGETS)
        self.assertIn("skin looks yellow (hue 141°)", flags)

    def test_hue_outside_range_but_not_yellow(self):
        m = measurement(face=scaled(SKIN, 162))
        m["face"]["hue"] = 112.0
        flags = checks(m, "on_camera", TARGETS)
        self.assertEqual(len(flags), 1)
        self.assertNotIn("yellow", flags[0])
        self.assertIn("112°", flags[0])

    def test_clean_on_camera(self):
        m = measurement(face=scaled(SKIN, 162), background=(190, 190, 190),
                        neutral=(230, 230, 230))
        self.assertEqual(checks(m, "on_camera", TARGETS), [])

    def test_background_too_bright(self):
        m = measurement(face=scaled(SKIN, 155), background=(200, 200, 200))
        self.assertTrue(any("background" in f for f in checks(m, "on_camera", TARGETS)))
        m = measurement(face=scaled(SKIN, 175), background=(210, 210, 210))
        self.assertTrue(any("background" in f for f in checks(m, "on_camera", TARGETS)))

    def test_frame_and_clip_and_neutral_flags(self):
        m = measurement(face=scaled(SKIN, 162), frame=(100, 100, 100), clip_pct=3.24,
                        neutral=(240, 220, 180))
        flags = checks(m, "on_camera", TARGETS)
        self.assertIn("highlights clipped on 3.2% of the frame", flags)
        self.assertTrue(any(f.startswith("frame too dark (Y' 100") for f in flags), flags)
        self.assertTrue(any("white balance" in f for f in flags), flags)

    def test_night_on_camera_checks_skin(self):
        m = measurement(face=scaled(SKIN, 100), frame=(70, 70, 70))
        self.assertEqual(checks(m, "night", TARGETS), [])
        m["face"]["hue"] = 141.0
        self.assertIn("skin looks yellow (hue 141°)", checks(m, "night", TARGETS))
        m["face"]["hue"] = 112.0
        self.assertTrue(any(f.startswith("skin hue off") for f in checks(m, "night", TARGETS)))

    def test_broll_ignores_face(self):
        m = measurement(frame=(130, 130, 130))
        self.assertEqual(checks(m, "broll", TARGETS), [])


class DriftTest(unittest.TestCase):
    def test_drift(self):
        ref = measurement(face=scaled(SKIN, 162))
        ref["face"]["hue"] = 125.0
        far = measurement(face=scaled(SKIN, 170))
        far["face"]["hue"] = 125.0
        self.assertEqual(len(drift(ref, far, TARGETS)), 1)
        near = measurement(face=scaled(SKIN, 164))
        near["face"]["hue"] = 127.0
        self.assertEqual(drift(ref, near, TARGETS), [])

    def test_hue_drift(self):
        ref = measurement(face=scaled(SKIN, 162))
        ref["face"]["hue"] = 125.0
        m = measurement(face=scaled(SKIN, 162))
        m["face"]["hue"] = 130.0
        flags = drift(ref, m, TARGETS)
        self.assertEqual(len(flags), 1)
        self.assertIn("hue", flags[0])

    def test_no_face_no_drift(self):
        self.assertEqual(drift(measurement(), measurement(face=scaled(SKIN, 162)), TARGETS), [])


class SourceClippedTest(unittest.TestCase):
    def test_source_clipped(self):
        before = measurement(clip_pct=3.0)
        self.assertTrue(source_clipped(before, measurement(clip_pct=2.0)))
        self.assertFalse(source_clipped(before, measurement(clip_pct=0.2)))
        self.assertFalse(source_clipped(measurement(clip_pct=0.5), measurement(clip_pct=2.0)))


if __name__ == "__main__":
    unittest.main()
