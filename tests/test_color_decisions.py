import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# video-framing has a module with the same name, so load this one under its own name instead of
# putting the scripts dir on sys.path: a plain `import decisions` would shadow the other one when
# the whole suite runs in one process.
_spec = importlib.util.spec_from_file_location(
    "color_decisions", ROOT / "skills" / "video-color" / "scripts" / "decisions.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
night_hints, template, validate, merge = _mod.night_hints, _mod.template, _mod.validate, _mod.merge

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
        with self.assertRaisesRegex(ValueError, "reclassify k"):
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
        with self.assertRaisesRegex(ValueError, "unit A night"):
            validate(d)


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


if __name__ == "__main__":
    unittest.main()
