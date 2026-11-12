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

import look  # noqa: E402


def make_look(name="custom", slope=1.1):
    d = json.loads(look.BUNDLED.read_text())
    d["name"] = name
    d["look"]["slope"] = [slope, 1.0, 1.0]
    return d


class LookStorageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.workdir = self.tmp / "video"
        (self.workdir / ".edit").mkdir(parents=True)
        self.cfg = self.tmp / "config"
        patcher = mock.patch.dict(os.environ, {"RVS_CONFIG_DIR": str(self.cfg)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_src(self, name="custom", slope=1.1):
        src_dir = self.tmp / "src"
        src_dir.mkdir(exist_ok=True)
        (src_dir / "rvs_shoulder.cube").write_text((look.BUNDLED.parent / "rvs_shoulder.cube").read_text())
        src = src_dir / "mylook.json"
        src.write_text(json.dumps(make_look(name, slope)))
        return src

    def test_bundled_when_nothing_set(self):
        d, source = look.load_look(self.workdir)
        self.assertEqual(source, "bundled")
        self.assertEqual(d["name"], "house-warm")
        self.assertEqual(Path(d["lut_path"]), look.BUNDLED.parent / "rvs_shoulder.cube")
        self.assertTrue(Path(d["lut_path"]).is_absolute())

    def test_user_default_wins_over_bundled(self):
        self.cfg.mkdir()
        (self.cfg / "look.json").write_text(json.dumps(make_look("mine")))
        (self.cfg / "rvs_shoulder.cube").write_text("x")
        d, source = look.load_look(self.workdir)
        self.assertEqual((d["name"], source), ("mine", "user"))
        self.assertEqual(Path(d["lut_path"]), (self.cfg / "rvs_shoulder.cube").resolve())

    def test_user_look_path_default(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("RVS_CONFIG_DIR")
            self.assertEqual(look.user_look_path(),
                             Path.home() / ".config" / "resolve-video-skills" / "look.json")

    def test_video_copy_wins_over_user_default(self):
        look.set_look(self.workdir, self.write_src("first"))
        (self.cfg / "look.json").write_text(json.dumps(make_look("changed")))
        d, source = look.load_look(self.workdir)
        self.assertEqual((d["name"], source), ("first", "video"))

    def test_set_look_updates_user_default_and_video(self):
        out = look.set_look(self.workdir, self.write_src("mine"))
        self.assertEqual(out, self.workdir / ".edit" / "color" / "look.json")
        self.assertEqual(json.loads(out.read_text())["name"], "mine")
        self.assertEqual(json.loads(look.user_look_path().read_text())["name"], "mine")
        self.assertTrue((self.workdir / ".edit" / "color" / "rvs_shoulder.cube").exists())
        self.assertTrue((self.cfg / "rvs_shoulder.cube").exists())
        cfg = json.loads((self.workdir / ".edit" / "config.json").read_text())
        self.assertEqual(cfg["color_look"], ".edit/color/look.json")
        d, _ = look.load_look(self.workdir)
        self.assertEqual(Path(d["lut_path"]),
                         (self.workdir / ".edit" / "color" / "rvs_shoulder.cube").resolve())

    def test_set_look_keeps_other_config_keys(self):
        cfg_path = self.workdir / ".edit" / "config.json"
        cfg_path.write_text(json.dumps({"pace": "brisk"}))
        look.set_look(self.workdir, self.write_src())
        cfg = json.loads(cfg_path.read_text())
        self.assertEqual(cfg["pace"], "brisk")
        self.assertIn("color_look", cfg)

    def test_set_look_rejects_invalid_and_changes_nothing(self):
        src = self.tmp / "bad.json"
        bad = make_look()
        del bad["look"]["slope"]
        src.write_text(json.dumps(bad))
        with self.assertRaisesRegex(ValueError, "look.slope"):
            look.set_look(self.workdir, src)
        self.assertFalse(look.user_look_path().exists())

    def test_pin_look_copies_current_choice_once(self):
        self.cfg.mkdir()
        (self.cfg / "look.json").write_text(json.dumps(make_look("mine")))
        (self.cfg / "rvs_shoulder.cube").write_text("x")
        look.pin_look(self.workdir)
        (self.cfg / "look.json").write_text(json.dumps(make_look("later")))
        d, source = look.load_look(self.workdir)
        self.assertEqual((d["name"], source), ("mine", "video"))

    def test_pin_look_bundled_copies_lut(self):
        look.pin_look(self.workdir)
        self.assertTrue((self.workdir / ".edit" / "color" / "rvs_shoulder.cube").exists())
        d, source = look.load_look(self.workdir)
        self.assertEqual(source, "video")
        self.assertEqual(d["name"], "house-warm")

    def test_set_look_traversal_lut_writes_nothing_outside(self):
        src = self.write_src()
        d = json.loads(src.read_text())
        d["lut"] = "../escape.cube"
        src.write_text(json.dumps(d))
        (src.parent.parent / "escape.cube").write_text("x")
        with self.assertRaisesRegex(ValueError, "lut"):
            look.set_look(self.workdir, src)
        self.assertFalse(self.cfg.exists())
        self.assertFalse((self.workdir / ".edit" / "color").exists())

    def test_second_pin_look_returns_existing_and_keeps_config(self):
        cfg_path = self.workdir / ".edit" / "config.json"
        cfg_path.write_text(json.dumps({"pace": "brisk"}))
        first = look.pin_look(self.workdir)
        second = look.pin_look(self.workdir)
        self.assertEqual(first, second)
        self.assertEqual(json.loads(cfg_path.read_text()),
                         {"pace": "brisk", "color_look": ".edit/color/look.json"})

    def test_set_look_symlinked_lut_outside_folder_rejected(self):
        src = self.write_src()
        outside = self.tmp / "outside.cube"
        outside.write_text("secret")
        lut = src.parent / "rvs_shoulder.cube"
        lut.unlink()
        lut.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "lut"):
            look.set_look(self.workdir, src)
        self.assertFalse((self.cfg / "rvs_shoulder.cube").exists())


class ValidateTest(unittest.TestCase):
    def test_bundled_is_valid(self):
        d = json.loads(look.BUNDLED.read_text())
        self.assertEqual(look.validate_look(d), d)

    def test_validate_rejects_missing_look_slope(self):
        d = make_look()
        del d["look"]["slope"]
        with self.assertRaisesRegex(ValueError, "look.slope"):
            look.validate_look(d)

    def test_validate_rejects_bad_fields(self):
        cases = {
            "name": lambda d: d.update(name=3),
            "version": lambda d: d.update(version="1"),
            "night.power": lambda d: d["night"].update(power=[1, 1]),
            "look.sat": lambda d: d["look"].update(sat="x"),
            "look.offset": lambda d: d["look"].update(offset=[0, "a", 0]),
            "exposure_k": lambda d: d.update(exposure_k=0),
            "targets": lambda d: d.update(targets=[]),
            "lut": lambda d: d.update(lut=5),
        }
        for field, mutate in cases.items():
            d = make_look()
            mutate(d)
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                look.validate_look(d)

    def test_lut_must_be_plain_cube_name(self):
        for bad in ("../x.cube", "/tmp/x.cube", "sub/x.cube", "x.lut", "..", ".", ".cube/", ""):
            d = make_look()
            d["lut"] = bad
            with self.subTest(lut=bad), self.assertRaisesRegex(ValueError, "lut"):
                look.validate_look(d)

    def test_rejects_non_finite_numbers(self):
        for field, mutate in {
            "exposure_k": lambda d: d.update(exposure_k=float("nan")),
            "look.sat": lambda d: d["look"].update(sat=float("inf")),
            "night.slope": lambda d: d["night"].update(slope=[1, float("nan"), 1]),
        }.items():
            d = make_look()
            mutate(d)
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                look.validate_look(d)

    def test_validate_checks_the_targets_balance_reads(self):
        cases = {
            "targets.on_camera.face_y": lambda t: t["on_camera"].update(face_y=[150]),
            "targets.on_camera.frame_y": lambda t: t["on_camera"].pop("frame_y"),
            "targets.on_camera.background_max_over_face":
                lambda t: t["on_camera"].update(background_max_over_face="40"),
            "targets.on_camera.background_y_max": lambda t: t["on_camera"].pop("background_y_max"),
            "targets.on_camera": lambda t: t.update(on_camera=[]),
            "targets.broll.frame_y": lambda t: t["broll"].update(frame_y=[150, 110]),
            "targets.night.frame_y": lambda t: t.update(night={}),
            "targets.skin_hue": lambda t: t.update(skin_hue=[118, "136"]),
            "targets.yellow_hue": lambda t: t.pop("yellow_hue"),
            "targets.neutral_chroma_max": lambda t: t.update(neutral_chroma_max=-1),
            "targets.clip_pct_max": lambda t: t.update(clip_pct_max=float("nan")),
            "targets.drift.face_y": lambda t: t["drift"].pop("face_y"),
            "targets.drift.skin_hue": lambda t: t.update(drift={"face_y": 6, "skin_hue": None}),
        }
        for field, mutate in cases.items():
            d = make_look()
            mutate(d["targets"])
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "^" + field + ":"):
                look.validate_look(d)

    def test_lut_optional(self):
        d = make_look()
        del d["lut"]
        look.validate_look(d)


class ScaleLookTest(unittest.TestCase):
    def test_strength_zero_is_identity(self):
        out = look.scale_look(make_look()["look"], 0)
        self.assertEqual(out["slope"], [1, 1, 1])
        self.assertEqual(out["offset"], [0, 0, 0])
        self.assertEqual(out["power"], [1, 1, 1])
        self.assertEqual(out["sat"], 1)

    def test_half_strength(self):
        cdl = {"slope": [1.06, 1.0, 0.9], "offset": [0.02, 0, 0], "power": [0.9, 1, 1], "sat": 1.2}
        out = look.scale_look(cdl, 0.5)
        self.assertAlmostEqual(out["slope"][0], 1.03)
        self.assertAlmostEqual(out["slope"][2], 0.95)
        self.assertAlmostEqual(out["offset"][0], 0.01)
        self.assertAlmostEqual(out["power"][0], 0.95)
        self.assertAlmostEqual(out["sat"], 1.1)

    def test_full_strength_unchanged_and_input_not_mutated(self):
        cdl = make_look()["look"]
        before = copy.deepcopy(cdl)
        out = look.scale_look(cdl, 1.0)
        self.assertEqual(out, before)
        self.assertEqual(cdl, before)


if __name__ == "__main__":
    unittest.main()
