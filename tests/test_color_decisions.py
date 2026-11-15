import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "skills" / "video-color" / "scripts"))

from color_decisions import load, night_hints, template, validate, merge  # noqa: E402

LINE = "02:41.00-02:45.00 B and then I watch TV"


class NightHintsTest(unittest.TestCase):
    def test_hint_found_in_overlapping_line(self):
        self.assertEqual(night_hints(162, 170, [LINE]), [LINE])

    def test_hint_found_within_margin(self):
        self.assertEqual(night_hints(146.5, 159, [LINE]), [LINE])

    def test_hint_ignores_far_lines(self):
        self.assertEqual(night_hints(300, 310, [LINE]), [])
        self.assertEqual(night_hints(100, 158, [LINE]), [])

    def test_hint_word_boundary(self):
        self.assertEqual(night_hints(162, 170, ["02:41.00-02:45.00 B I run tvOS builds"]), [])

    def test_hint_phrase_and_case(self):
        line = "00:10.00-00:12.00 A On the Couch at Night I read"
        self.assertEqual(night_hints(10, 12, [line]), [line])

    def test_long_minutes_and_garbage_lines(self):
        line = "125:00.50-125:03.00 A it was late"
        self.assertEqual(night_hints(7500, 7502, ["not a line", "", line]), [line])


class TemplateTest(unittest.TestCase):
    def test_template_presets_night_from_hints(self):
        d = template({"A": {"items": ["k1"], "role": "on_camera", "hints": [LINE]},
                      "B": ["k2"]})
        self.assertTrue(d["units"]["A"]["night"])
        self.assertEqual(d["units"]["A"]["hints"], [LINE])
        self.assertEqual(d["units"]["A"]["role"], "on_camera")
        self.assertFalse(d["units"]["B"]["night"])
        self.assertEqual(d["units"]["B"]["items"], ["k2"])
        self.assertEqual(d["units"]["B"]["reason"], "")
        self.assertEqual((d["reclassify"], d["issues"]), ({}, []))
        validate(d)


class ValidateTest(unittest.TestCase):
    def test_validate_rejects_bad_reclassify(self):
        d = template({"A": ["k"]})
        d["reclassify"] = {"k": "night"}
        with self.assertRaisesRegex(ValueError, "reclassify.k"):
            validate(d)
        d["reclassify"] = {"k": "graphic"}
        validate(d)

    def test_validate_rejects_empty_issue_where(self):
        d = template({"A": ["k"]})
        d["issues"] = [{"text": "grade looks off", "where": " "}]
        with self.assertRaisesRegex(ValueError, r"issues\[0\]"):
            validate(d)

    def test_validate_rejects_non_bool_night(self):
        d = template({"A": ["k"]})
        d["units"]["A"]["night"] = "yes"
        with self.assertRaisesRegex(ValueError, "units.A.night"):
            validate(d)

    def test_wrong_shapes_raise_value_error_with_a_path(self):
        unit = {"items": ["V1@0"], "role": "on_camera", "night": False, "hints": [], "reason": ""}
        cases = {
            "decisions": [],
            "units": {"units": []},
            "units.A": {"units": {"A": "day"}},
            "units.A.items": {"units": {"A": dict(unit, items="V1@0")}},
            r"units.A.items\[1\]": {"units": {"A": dict(unit, items=["V1@0", 3])}},
            "units.A.reason": {"units": {"A": dict(unit, reason=["x"])}},
            "units.A.hints": {"units": {"A": dict(unit, hints="night")}},
            "reclassify": {"reclassify": ["V1@0"]},
        }
        for path, d in cases.items():
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "^" + path + "[: ]"):
                validate(d)

    def test_load_rejects_a_non_object(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "decisions.json"
            p.write_text(json.dumps(["x"]))
            with self.assertRaisesRegex(ValueError, "^decisions"):
                load(p)


class MergeTest(unittest.TestCase):
    def test_merge_keeps_decision_when_items_same(self):
        old = template({"A": ["k1", "k2"]})
        old["units"]["A"].update(night=True, reason="lamp visible")
        old["issues"] = [{"text": "t", "where": "w"}]
        out = merge(old, {"A": ["k2", "k1"]})
        self.assertTrue(out["units"]["A"]["night"])
        self.assertEqual(out["units"]["A"]["reason"], "lamp visible")
        self.assertEqual(out["issues"], old["issues"])

    def test_merge_resets_when_items_change(self):
        old = template({"A": ["k1"]})
        old["units"]["A"].update(night=True, reason="lamp visible")
        out = merge(old, {"A": ["k1", "k3"]})
        self.assertFalse(out["units"]["A"]["night"])
        self.assertEqual(out["units"]["A"]["reason"], "")

    def test_input_formats_carry_over_and_must_be_names(self):
        old = template({"A": ["k1"]})
        self.assertEqual(old["input"], {})
        old["input"] = {"k1": "slog3-sgamut3cine"}
        self.assertEqual(merge(old, {"A": ["k1", "k3"]})["input"], {"k1": "slog3-sgamut3cine"})
        for bad in ({"k1": 3}, {"k1": ""}, ["k1"]):
            with self.assertRaises(ValueError) as cm:
                validate(dict(old, input=bad))
            self.assertIn("input", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
