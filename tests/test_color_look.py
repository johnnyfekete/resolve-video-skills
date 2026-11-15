"""The bundled look and the look-LUT configuration (per video, per user)."""
import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "skills" / "video-color" / "scripts"))

import look as looks  # noqa: E402

BUNDLED = json.loads((ROOT / "skills" / "video-color" / "assets" / "look.json").read_text())


class ValidateTest(unittest.TestCase):
    def test_bundled_look_is_valid(self):
        self.assertEqual(looks.load_look()["name"], BUNDLED["name"])

    def bad(self, path, value):
        d = copy.deepcopy(BUNDLED)
        node = d
        *parents, last = path.split(".")
        for part in parents:
            node = node[part]
        node[last] = value
        with self.assertRaises(ValueError) as cm:
            looks.validate_look(d)
        return str(cm.exception)

    def test_errors_name_the_field(self):
        self.assertIn("targets.on_camera.face_y", self.bad("targets.on_camera.face_y", [150]))
        self.assertIn("targets.on_camera.face_y", self.bad("targets.on_camera.face_y", [150, 100]))
        self.assertIn("targets.on_camera.skin_chroma", self.bad("targets.on_camera.skin_chroma", "x"))
        self.assertIn("targets.night.frame_y", self.bad("targets.night.frame_y", None))
        self.assertIn("targets.yellow_hue", self.bad("targets.yellow_hue", -1))
        self.assertIn("targets.drift", self.bad("targets.drift", 3))
        self.assertIn("saturation_range", self.bad("saturation_range", [2]))
        self.assertIn("saturation", self.bad("saturation", 0))
        self.assertIn("white_balance_max", self.bad("white_balance_max", "a"))
        self.assertIn("exposure_gain", self.bad("exposure_gain", True))
        self.assertIn("version", self.bad("version", "2"))
        self.assertIn("name", self.bad("name", 3))

    def test_the_repo_ships_no_lut(self):
        assets = ROOT / "skills" / "video-color" / "assets"
        self.assertEqual(sorted(p.name for p in assets.iterdir()), ["look.json", "nodes_template.drx"])
        self.assertNotIn("lut", json.dumps(BUNDLED).lower())


class LutConfigTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name).resolve()
        self.work, self.lut_root, self.config = root / "video", root / "LUT", root / "config"
        (self.lut_root / "Vendor").mkdir(parents=True)
        for name in ("Day.cube", "Night.cube", "Other.cube"):
            (self.lut_root / "Vendor" / name).write_text("LUT")
        (self.work / ".edit").mkdir(parents=True)
        (self.work / ".edit" / "config.json").write_text(json.dumps({"pace": "brisk"}))
        self._env = mock.patch.dict(os.environ, {"RVS_CONFIG_DIR": str(self.config)})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._td.cleanup()

    def video(self):
        return json.loads((self.work / ".edit" / "config.json").read_text())

    def test_nothing_configured_leaves_the_look_node_empty_and_says_so(self):
        luts, notes = looks.luts(self.work, self.lut_root)
        self.assertEqual(luts, {"day": None, "night": None})
        self.assertTrue(any("no look LUT configured" in n for n in notes), notes)
        self.assertEqual(self.video(), {"pace": "brisk"})

    def test_set_luts_records_for_the_video_and_as_the_default(self):
        looks.set_luts(self.work, self.lut_root, "Vendor/Day.cube", "Vendor/Night.cube")
        self.assertEqual(self.video(), {"pace": "brisk", "color_look_lut": "Vendor/Day.cube",
                                        "color_look_lut_night": "Vendor/Night.cube"})
        user = json.loads((self.config / "color.json").read_text())
        self.assertEqual(user, {"color_look_lut": "Vendor/Day.cube", "color_look_lut_night": "Vendor/Night.cube"})
        luts, notes = looks.luts(self.work, self.lut_root)
        self.assertEqual(luts, {"day": "Vendor/Day.cube", "night": "Vendor/Night.cube"})
        self.assertEqual(notes, [])

    def test_a_new_video_takes_the_default_and_keeps_it(self):
        looks.set_luts(self.work, self.lut_root, "Vendor/Day.cube", "Vendor/Night.cube")
        other = self.work.parent / "video2"
        luts, notes = looks.luts(other, self.lut_root)
        self.assertEqual(luts["day"], "Vendor/Day.cube")
        self.assertTrue(any("from your default" in n for n in notes))
        looks.set_luts(self.work, self.lut_root, "Vendor/Other.cube")        # the default moves on
        luts, notes = looks.luts(other, self.lut_root)
        self.assertEqual(luts["day"], "Vendor/Day.cube")                       # this video keeps its own
        self.assertEqual(notes, [])

    def test_night_falls_back_to_the_day_lut(self):
        looks.set_luts(self.work, self.lut_root, "Vendor/Day.cube")
        luts, notes = looks.luts(self.work, self.lut_root)
        self.assertEqual(luts, {"day": "Vendor/Day.cube", "night": "Vendor/Day.cube"})
        self.assertTrue(any("night scenes use the day LUT" in n for n in notes))

    def test_lut_must_be_a_file_inside_the_lut_folder(self):
        for bad, word in (("/abs/Day.cube", "relative"), ("../Day.cube", "relative"),
                          ("Vendor/Missing.cube", "not in Resolve's LUT folder"),
                          ("Vendor/Day.txt", "not a LUT file"), ("", "relative")):
            with self.assertRaises(ValueError) as cm:
                looks.check_lut(bad, self.lut_root)
            self.assertIn(word, str(cm.exception), bad)
        with self.assertRaises(ValueError):
            looks.set_luts(self.work, self.lut_root, "Vendor/Missing.cube")
        self.assertEqual(self.video(), {"pace": "brisk"})                      # nothing half-written

    def test_a_configured_lut_that_vanished_is_an_error(self):
        looks.set_luts(self.work, self.lut_root, "Vendor/Day.cube")
        (self.lut_root / "Vendor" / "Day.cube").unlink()
        with self.assertRaises(ValueError):
            looks.luts(self.work, self.lut_root)


if __name__ == "__main__":
    unittest.main()
