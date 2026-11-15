"""The per-unit solver and its plain-words checks, against the bundled look's targets."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "skills" / "video-color" / "scripts"))

import balance  # noqa: E402

LOOK = json.loads((ROOT / "skills" / "video-color" / "assets" / "look.json").read_text())
T = LOOK["targets"]


def m(face_y=120.0, frame_y=140.0, hue=115.0, chroma=17.0, bg=200.0, neutral=None, clip=0.0, face=True):
    return {"frame": {"luma": frame_y, "clip_pct": clip},
            "face": {"luma": face_y, "hue": hue, "chroma": chroma, "clip_pct": 0.0} if face else None,
            "background": {"luma": bg} if bg is not None else None,
            "neutral": neutral}


def cast(rgb, chroma):
    return {"rgb": rgb, "chroma": chroma}


def balance_chroma(rgb):
    from stats import hue_chroma
    return hue_chroma(rgb)[1]


class Plant:
    """A fake clip: face and frame Y' follow the mean offset, skin colour follows saturation."""

    def __init__(self, face_y, chroma=17.0, frame_y=140.0, kind_face=True, neutral=None):
        self.face_y, self.chroma, self.frame_y, self.face, self.neutral = face_y, chroma, frame_y, kind_face, neutral
        self.grades = []

    def __call__(self, grade):
        self.grades.append(grade)
        mean = sum(grade["offset"]) / 3
        d = LOOK["exposure_gain"] * mean
        neutral = self.neutral
        if neutral:     # the wall follows each channel's own offset
            rgb = [c + LOOK["exposure_gain"] * (o - mean) for c, o in zip(neutral["rgb"], grade["offset"])]
            neutral = {"rgb": rgb, "chroma": balance_chroma(rgb)}
        return m(self.face_y + d, self.frame_y + d, chroma=self.chroma * grade["sat"] / LOOK["saturation"],
                 neutral=neutral, face=self.face)


class SolveTest(unittest.TestCase):
    def test_a_unit_that_fits_keeps_the_template_grade(self):
        plant = Plant(120.0)
        grade, meas, flags = balance.solve(plant, "on_camera", LOOK)
        self.assertEqual(grade, {"offset": [0.0, 0.0, 0.0], "sat": LOOK["saturation"]})
        self.assertEqual(len(plant.grades), 1)
        self.assertEqual(flags, [])

    def test_dark_face_is_lifted_just_inside_the_range(self):
        lo, hi = T["on_camera"]["face_y"]
        plant = Plant(lo - 25.0, frame_y=110.0)
        grade, meas, flags = balance.solve(plant, "on_camera", LOOK)
        self.assertGreater(grade["offset"][0], 0)
        self.assertEqual(len(set(grade["offset"])), 1)             # exposure only: no tint
        self.assertTrue(lo <= meas["face"]["luma"] <= lo + (hi - lo) / 2, meas["face"]["luma"])
        self.assertEqual(flags, [])

    def test_bright_face_is_pulled_down(self):
        lo, hi = T["on_camera"]["face_y"]
        grade, meas, _ = balance.solve(Plant(hi + 30.0, frame_y=150.0), "on_camera", LOOK)
        self.assertLess(grade["offset"][0], 0)
        self.assertTrue(hi - (hi - lo) / 2 <= meas["face"]["luma"] <= hi)

    def test_offset_is_limited_and_the_miss_is_flagged(self):
        grade, meas, flags = balance.solve(Plant(-80.0, frame_y=-60.0), "on_camera", LOOK)
        self.assertLessEqual(max(grade["offset"]), LOOK["offset_max"])
        self.assertGreater(max(grade["offset"]), 0.5)
        self.assertTrue(any("face too dark" in f for f in flags), flags)

    def test_pale_skin_gets_more_saturation_within_limits(self):
        lo, hi = T["on_camera"]["skin_chroma"]
        grade, meas, flags = balance.solve(Plant(120.0, chroma=lo - 2.0), "on_camera", LOOK)
        self.assertGreater(grade["sat"], LOOK["saturation"])
        self.assertLessEqual(grade["sat"], LOOK["saturation_range"][1])
        grade, _, flags = balance.solve(Plant(120.0, chroma=2.0), "on_camera", LOOK)
        self.assertEqual(grade["sat"], LOOK["saturation_range"][1])
        self.assertTrue(any("pale or grey" in f for f in flags), flags)

    def test_too_much_skin_colour_gets_less_saturation(self):
        hi = T["on_camera"]["skin_chroma"][1]
        grade, meas, _ = balance.solve(Plant(120.0, chroma=hi + 2.0), "on_camera", LOOK)
        self.assertLess(grade["sat"], LOOK["saturation"])
        self.assertGreaterEqual(grade["sat"], LOOK["saturation_range"][0])
        self.assertLessEqual(meas["face"]["chroma"], hi)

    def test_broll_and_night_use_the_frame(self):
        lo, hi = T["night"]["frame_y"]
        grade, meas, flags = balance.solve(Plant(0, frame_y=120.0, kind_face=False), "night", LOOK)
        self.assertLess(grade["offset"][0], 0)
        self.assertTrue(lo <= meas["frame"]["luma"] <= hi, meas["frame"]["luma"])
        self.assertEqual(grade["sat"], LOOK["saturation"])          # no face: saturation stays
        grade, _, _ = balance.solve(Plant(0, frame_y=120.0, kind_face=False), "broll", LOOK)
        self.assertEqual(grade["offset"], [0.0, 0.0, 0.0])

    def test_on_camera_without_a_face_balances_on_the_frame(self):
        grade, _, flags = balance.solve(Plant(0, frame_y=60.0, kind_face=False), "on_camera", LOOK)
        self.assertGreater(grade["offset"][0], 0)
        self.assertIn("face not found; balanced on the whole frame", flags)

    def test_warm_wall_gets_a_small_cool_correction_only(self):
        warm = cast((240.0, 215.0, 170.0), 99.0)
        plant = Plant(120.0, neutral=warm)
        grade, _, flags = balance.solve(plant, "on_camera", LOOK)
        r, g, b = grade["offset"]
        self.assertLess(r, g)
        self.assertLess(g, b)
        mean = (r + g + b) / 3
        for v in (r, g, b):
            self.assertLessEqual(abs(v - mean), LOOK["white_balance_max"] + 1e-6)
        self.assertTrue(any("white balance off" in f for f in flags), flags)   # too warm for a tweak

    def test_broll_and_night_never_get_a_colour_correction(self):
        warm = cast((230.0, 200.0, 160.0), 30.0)
        for kind in ("broll", "night"):
            y = sum(T[kind]["frame_y"]) / 2
            grade, _, flags = balance.solve(Plant(0, frame_y=y, kind_face=False, neutral=warm), kind, LOOK)
            self.assertEqual(grade["offset"], [0.0, 0.0, 0.0], kind)
            self.assertEqual(flags, [], kind)

    def test_best_round_wins_when_later_rounds_get_worse(self):
        calls = []

        def measure(grade):
            calls.append(grade)
            return m(face_y=70.0) if len(calls) == 1 else m(face_y=20.0)   # the correction backfires
        grade, meas, _ = balance.solve(measure, "on_camera", LOOK)
        self.assertEqual(grade, calls[0])
        self.assertEqual(meas["face"]["luma"], 70.0)
        self.assertLessEqual(len(calls), 4)


class NextGradeTest(unittest.TestCase):
    def test_one_step_is_bounded(self):
        g = balance.next_grade(balance.base_grade(LOOK), m(face_y=1.0, frame_y=1.0), "on_camera", LOOK)
        self.assertEqual(g["offset"], [balance.STEP_MAX] * 3)

    def test_inside_the_range_nothing_moves(self):
        base = balance.base_grade(LOOK)
        self.assertEqual(balance.next_grade(base, m(), "on_camera", LOOK), base)
        self.assertTrue(balance.settled(m(), "on_camera", T))
        self.assertFalse(balance.settled(m(face_y=10.0), "on_camera", T))


class ChecksTest(unittest.TestCase):
    def test_clean_measurement_has_no_flags(self):
        self.assertEqual(balance.checks(m(), "on_camera", T), [])

    def test_levels(self):
        lo, hi = T["on_camera"]["face_y"]
        self.assertIn(f"face too dark (Y' {lo - 5:.0f}, target {lo:g}-{hi:g})",
                      balance.checks(m(face_y=lo - 5), "on_camera", T))
        self.assertTrue(any(f.startswith("face too bright") for f in balance.checks(m(face_y=hi + 5), "on_camera", T)))
        self.assertTrue(any(f.startswith("frame too dark") for f in balance.checks(m(frame_y=20.0), "on_camera", T)))
        self.assertTrue(any(f.startswith("frame too bright") for f in balance.checks(m(frame_y=250.0), "broll", T)))

    def test_never_yellow(self):
        flags = balance.checks(m(hue=T["yellow_hue"] + 2), "on_camera", T)
        self.assertIn(f"skin looks yellow (hue {T['yellow_hue'] + 2:.0f}°)", flags)
        flags = balance.checks(m(hue=T["skin_hue"][0] - 5), "on_camera", T)
        self.assertTrue(any(f.startswith("skin hue off") for f in flags), flags)
        self.assertFalse(any("yellow" in f for f in flags))

    def test_skin_colour(self):
        lo, hi = T["on_camera"]["skin_chroma"]
        self.assertTrue(any("pale or grey" in f for f in balance.checks(m(chroma=lo - 1), "on_camera", T)))
        self.assertTrue(any("too saturated" in f for f in balance.checks(m(chroma=hi + 1), "on_camera", T)))

    def test_background_close_to_white(self):
        flags = balance.checks(m(bg=T["on_camera"]["background_y_max"] + 5), "on_camera", T)
        self.assertTrue(any(f.startswith("background close to white") for f in flags), flags)
        self.assertEqual(balance.checks(m(bg=T["on_camera"]["background_y_max"] - 5), "on_camera", T), [])

    def test_cast_and_clipping(self):
        flags = balance.checks(m(neutral=cast((240, 220, 190), T["neutral_chroma_max"] + 1)), "on_camera", T)
        self.assertTrue(any(f.startswith("white balance off") for f in flags), flags)
        flags = balance.checks(m(clip=T["clip_pct_max"] + 0.5), "on_camera", T)
        self.assertTrue(any(f.startswith("highlights clipped on") for f in flags), flags)

    def test_night_checks_only_the_frame_and_clipping(self):
        y = sum(T["night"]["frame_y"]) / 2
        teal = m(frame_y=y, hue=200.0, chroma=40.0, neutral=cast((100, 130, 140), 30.0))
        self.assertEqual(balance.checks(teal, "night", T), [])
        self.assertTrue(any(f.startswith("frame too bright") for f in balance.checks(m(frame_y=120.0), "night", T)))


class DriftTest(unittest.TestCase):
    def test_within_limits(self):
        self.assertEqual(balance.drift(m(), m(face_y=120.0 + T["drift"]["face_y"]), T), [])

    def test_face_and_hue_drift(self):
        flags = balance.drift(m(), m(face_y=120.0 + T["drift"]["face_y"] + 3, hue=115.0 - T["drift"]["skin_hue"] - 2), T)
        self.assertEqual(len(flags), 2)
        self.assertIn("drifts +", flags[0])
        self.assertIn("skin hue", flags[1])

    def test_no_face_no_drift(self):
        self.assertEqual(balance.drift(m(face=False), m(face_y=10.0), T), [])


if __name__ == "__main__":
    unittest.main()
