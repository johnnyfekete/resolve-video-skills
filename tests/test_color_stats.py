import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "skills" / "video-color" / "scripts"))

from balance import checks, next_cdl  # noqa: E402
from stats import hue_chroma, luma, measure_still, neutral_highlights, pixels, region_stats  # noqa: E402

TARGETS = json.loads((ROOT / "skills" / "video-color" / "assets" / "house_look.json")
                     .read_text())["targets"]


class FormulaTests(unittest.TestCase):
    def test_luma_formula(self):
        self.assertAlmostEqual(luma((197, 179, 166)), 181.9, delta=0.1)

    def test_skin_hue_warm_b(self):
        self.assertAlmostEqual(hue_chroma((197, 179, 166))[0], 131.8, delta=0.5)
        self.assertAlmostEqual(hue_chroma((234, 209, 198))[0], 122.7, delta=0.5)

    def test_yellow_is_above_138(self):
        self.assertGreater(hue_chroma((200, 190, 140))[0], 138)

    def test_grey_has_no_chroma(self):
        self.assertAlmostEqual(hue_chroma((120, 120, 120))[1], 0, delta=0.01)

    def test_region_stats_black_and_clip(self):
        px = [(255, 255, 255)] * 50 + [(100, 100, 100)] * 50
        s = region_stats(px)
        self.assertAlmostEqual(s["clip_pct"], 50.0)
        self.assertAlmostEqual(s["black"], 100.0, delta=0.5)
        self.assertAlmostEqual(s["luma"], 177.5, delta=0.1)

    def test_neutral_highlights_needs_20_pixels(self):
        self.assertIsNone(neutral_highlights([(200, 200, 200)] * 19))
        n = neutral_highlights([(200, 200, 200)] * 15 + [(100, 100, 100)] * 15)
        self.assertEqual([round(c) for c in n["rgb"]], [200, 200, 200])
        self.assertAlmostEqual(n["chroma"], 0, delta=0.01)

    def test_neutral_highlights_keep_a_cream_cast(self):
        # A cream wall (chroma ~17) is a neutral surface with a cast, not a colour: it must be
        # measured, or a white-balance target of 12 could never be missed.
        cream = (240, 228, 200)
        self.assertGreater(hue_chroma(cream)[1], 16)
        n = neutral_highlights([cream] * 30 + [(90, 90, 90)] * 30)
        self.assertEqual([round(c) for c in n["rgb"]], list(cream))

    def test_neutral_highlights_skip_saturated(self):
        px = [(250, 200, 120)] * 40 + [(180, 180, 180)] * 40
        n = neutral_highlights(px)
        self.assertEqual([round(c) for c in n["rgb"]], [180, 180, 180])


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class StillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def make(self, name, *filters_inputs):
        out = self.dir / name
        subprocess.run(["ffmpeg", "-v", "error", "-y", *filters_inputs, "-frames:v", "1", str(out)],
                       check=True)
        return out

    def test_clip_pct(self):
        still = self.make(
            "half.png", "-f", "lavfi", "-i", "color=c=#808080:s=192x108",
            "-vf", "drawbox=x=0:y=0:w=96:h=108:color=#FFFFFF:t=fill")
        s = measure_still(still, None)
        self.assertAlmostEqual(s["frame"]["clip_pct"], 50.0, delta=2)

    def test_face_box_crop(self):
        # patch at x 0.25-0.5, y 0.25-0.75 of a 192x108 frame
        still = self.make(
            "face.png", "-f", "lavfi", "-i", "color=c=#202020:s=192x108",
            "-vf", "drawbox=x=48:y=27:w=48:h=54:color=#C5B3A6:t=fill")
        s = measure_still(still, [0.25, 0.25, 0.5, 0.75])
        for got, want in zip(s["face"]["rgb"], (197, 179, 166)):
            self.assertAlmostEqual(got, want, delta=3)

    def test_no_face(self):
        still = self.make("plain.png", "-f", "lavfi", "-i", "color=c=#C5B3A6:s=192x108")
        s = measure_still(still, None)
        self.assertIsNone(s["face"])
        self.assertIn("luma", s["frame"])

    def test_pixels_count_and_size(self):
        still = self.make("px.png", "-f", "lavfi", "-i", "color=c=#C5B3A6:s=192x108")
        self.assertEqual(len(pixels(still)), 96 * 54)
        self.assertEqual(len(pixels(still, [0, 0, 0.5, 0.5], size=(10, 6))), 60)

    def test_background_is_bright_non_face(self):
        # dark left, bright right 40%, face box on the left
        still = self.make(
            "bg.png", "-f", "lavfi", "-i", "color=c=#303030:s=192x108",
            "-vf", "drawbox=x=112:y=0:w=80:h=108:color=#B0B0B0:t=fill,"
                   "drawbox=x=20:y=30:w=30:h=40:color=#C5B3A6:t=fill")
        s = measure_still(still, [0.1, 0.28, 0.26, 0.65])
        self.assertIsNotNone(s["background"])
        self.assertAlmostEqual(s["background"]["luma"], 176, delta=3)
        self.assertIsNotNone(s["neutral"])

    def wall(self, name, colour):
        # dark room, a face patch on the left, a bright wall over the right 40%
        return self.make(
            name, "-f", "lavfi", "-i", "color=c=#303030:s=192x108",
            "-vf", f"drawbox=x=112:y=0:w=80:h=108:color={colour}:t=fill,"
                   "drawbox=x=20:y=30:w=30:h=40:color=#C5B3A6:t=fill")

    def test_warm_wall_is_flagged_and_corrected(self):
        m = measure_still(self.wall("cream.png", "#F0E4C8"), [0.1, 0.28, 0.26, 0.65])
        self.assertIsNotNone(m["neutral"])
        self.assertGreater(m["neutral"]["chroma"], TARGETS["neutral_chroma_max"])
        flags = checks(m, "on_camera", TARGETS)
        self.assertTrue(any(f.startswith("white balance off") for f in flags), flags)
        ident = {"slope": [1, 1, 1], "offset": [0, 0, 0], "power": [1, 1, 1], "sat": 1}
        slope = next_cdl(ident, m, "on_camera", 0.78, TARGETS)["slope"]
        self.assertGreater(slope[2], slope[0])      # blue up against the yellow cast

    def test_grey_wall_is_not_flagged(self):
        m = measure_still(self.wall("grey.png", "#E2E2E2"), [0.1, 0.28, 0.26, 0.65])
        self.assertLess(m["neutral"]["chroma"], 1)
        flags = checks(m, "on_camera", TARGETS)
        self.assertFalse(any("white balance" in f for f in flags), flags)


if __name__ == "__main__":
    unittest.main()
