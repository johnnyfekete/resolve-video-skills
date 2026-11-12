import contextlib
import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "skills" / "video-color" / "scripts"))

from grade_resolve import (NODE_LABELS, GradeError, ensure_tone_mapping, export_item_still,  # noqa: E402
                           fingerprint, fix_input_space, grade_item, hand_graded, input_space_wrong,
                           install_lut, node_shape, set_balance, untouched_fingerprints)

IDENT = {"slope": [1, 1, 1], "offset": [0, 0, 0], "power": [1, 1, 1], "sat": 1}
LOOK = {"slope": [1.02, 1.0, 0.975], "offset": [0.0, 0.0, 0.0], "power": [0.95, 0.95, 0.95], "sat": 1.03}


class FakeGraph:
    def __init__(self, item, labels):
        self.item, self.labels, self.lut_ok, self.luts = item, labels, True, {}

    def GetNumNodes(self):
        return len(self.labels)

    def GetNodeLabel(self, i):
        return self.labels[i - 1]

    def GetLUT(self, i):
        return self.luts.get(i, "")

    def SetLUT(self, node, path):
        self.item.calls.append(("SetLUT", node, path))
        return self.lut_ok

    def ApplyGradeFromDRX(self, path, mode):
        self.item.calls.append(("ApplyGradeFromDRX", path, mode))
        self.item.applied = True
        return self.item.drx_ok


class FakeItem:
    def __init__(self, labels=NODE_LABELS, track=2, start=100, end=300):
        self.labels, self.track, self.start, self.end = list(labels), track, start, end
        self.calls, self.applied, self.lut_ok, self.graphs = [], False, True, 0
        self.cdl_ok = self.drx_ok = self.export_ok = True

    def GetNodeGraph(self):
        self.graphs += 1
        g = FakeGraph(self, self.labels if self.applied else ["Node 1"])
        g.lut_ok = self.lut_ok
        return g

    def SetCDL(self, d):
        self.calls.append(("SetCDL", d))
        return self.cdl_ok

    def GetTrackTypeAndIndex(self):
        return ("video", self.track)

    def GetStart(self):
        return self.start

    def GetEnd(self):
        return self.end

    def ExportLUT(self, kind, path):
        self.calls.append(("ExportLUT", kind, path))
        if self.export_ok:
            Path(path).write_bytes(b"lut-bytes")
        return self.export_ok


class GradeItemTest(unittest.TestCase):
    def test_grade_item_applies_template_and_look_cdl(self):
        item = FakeItem()
        grade_item(item, Path("/t/nodes.drx"), LOOK)
        self.assertEqual(item.calls[0], ("ApplyGradeFromDRX", "/t/nodes.drx", 0))
        self.assertEqual(item.graphs, 2)  # re-fetched after applying
        cdls = [c[1] for c in item.calls if c[0] == "SetCDL"]
        self.assertEqual(cdls[0], {"NodeIndex": "1", "Slope": "1 1 1", "Offset": "0 0 0",
                                  "Power": "1 1 1", "Saturation": "1"})
        self.assertEqual(cdls[1], {"NodeIndex": "2", "Slope": "1.02 1.0 0.975", "Offset": "0.0 0.0 0.0",
                                  "Power": "0.95 0.95 0.95", "Saturation": "1.03"})
        self.assertFalse(any(c[0] == "SetLUT" for c in item.calls))

    def test_grade_item_sets_lut_on_node_2(self):
        item = FakeItem()
        grade_item(item, Path("t.drx"), LOOK, lut_rel="resolve-video-skills/x.cube")
        self.assertIn(("SetLUT", 2, "resolve-video-skills/x.cube"), item.calls)

    def test_grade_item_raises_when_lut_fails(self):
        item = FakeItem()
        item.lut_ok = False
        with self.assertRaises(GradeError):
            grade_item(item, Path("t.drx"), LOOK, lut_rel="resolve-video-skills/x.cube")

    def test_grade_item_raises_on_wrong_labels(self):
        item = FakeItem(labels=("RVS Balance", "Other", "RVS Vignette"))
        with self.assertRaises(GradeError):
            grade_item(item, Path("t.drx"), LOOK)
        self.assertFalse(any(c[0] == "SetCDL" for c in item.calls))

    def test_grade_item_raises_on_wrong_count(self):
        item = FakeItem(labels=NODE_LABELS[:2])
        with self.assertRaises(GradeError):
            grade_item(item, Path("t.drx"), LOOK)

    def test_failed_calls_raise(self):
        for flag in ("cdl_ok", "drx_ok"):
            item = FakeItem()
            setattr(item, flag, False)
            with self.assertRaises(GradeError):
                grade_item(item, Path("t.drx"), LOOK)
        item = FakeItem()
        item.cdl_ok = False
        with self.assertRaises(GradeError):
            set_balance(item, IDENT)

    def test_set_balance_touches_node_1_only(self):
        item = FakeItem()
        set_balance(item, {"slope": [0.85, 0.85, 0.85], "offset": [0, 0, 0], "power": [1, 1, 1], "sat": 1})
        self.assertEqual(len(item.calls), 1)
        self.assertEqual(item.calls[0][1]["NodeIndex"], "1")
        self.assertEqual(item.calls[0][1]["Slope"], "0.85 0.85 0.85")


class FakeProject:
    def __init__(self, drt):
        self.settings, self.refreshed, self.set_ok = {"outputDRT": drt}, 0, True

    def GetSetting(self, k):
        return self.settings.get(k)

    def SetSetting(self, k, v):
        self.settings[k] = v
        return self.set_ok

    def RefreshLUTList(self):
        self.refreshed += 1
        return True


class ToneMappingTest(unittest.TestCase):
    def test_reports_change_and_noop(self):
        p = FakeProject("None")
        self.assertEqual(ensure_tone_mapping(p), ("None", "DaVinci"))
        self.assertEqual(p.settings["outputDRT"], "DaVinci")
        self.assertIsNone(ensure_tone_mapping(p))

    def test_failed_set_raises(self):
        p = FakeProject("None")
        p.set_ok = False
        with self.assertRaises(GradeError):
            ensure_tone_mapping(p)

    def test_empty_counts_as_off_and_other_kept(self):
        self.assertEqual(ensure_tone_mapping(FakeProject("")), ("", "DaVinci"))
        p = FakeProject("Custom")
        self.assertIsNone(ensure_tone_mapping(p))
        self.assertEqual(p.settings["outputDRT"], "Custom")


class FakeMedia:
    def __init__(self, value):
        self.props, self.ok = {"Input Color Space": value}, True

    def GetClipProperty(self, k):
        return self.props[k]

    def SetClipProperty(self, k, v):
        self.props[k] = v
        return self.ok


HLG = "Rec.2100 HLG"
SDR = "Rec.709 Gamma 2.4"


class InputSpaceTest(unittest.TestCase):
    def test_noop_when_equal(self):
        m = FakeMedia(SDR)
        self.assertIsNone(fix_input_space(m, SDR, HLG))

    def test_project_default_that_matches_is_left_alone(self):
        m = FakeMedia("Project")
        self.assertIsNone(fix_input_space(m, HLG, HLG))
        self.assertEqual(m.props["Input Color Space"], "Project")    # nothing written
        self.assertFalse(input_space_wrong("Project", HLG, HLG))

    def test_project_default_that_differs_is_set_explicitly(self):
        m = FakeMedia("Project")
        self.assertEqual(fix_input_space(m, SDR, HLG), ("Project", SDR))
        self.assertEqual(m.props["Input Color Space"], SDR)
        self.assertTrue(input_space_wrong("Project", SDR, HLG))

    def test_failed_set_raises(self):
        m = FakeMedia("Project")
        m.ok = False
        with self.assertRaises(GradeError):
            fix_input_space(m, SDR, HLG)

    def test_changes_other_value(self):
        m = FakeMedia(HLG)
        self.assertEqual(fix_input_space(m, SDR, SDR), (HLG, SDR))


class InstallLutTest(unittest.TestCase):
    def test_content_addressed_never_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "src" / "look.cube"
            src.parent.mkdir()
            src.write_text("LUT")
            root = Path(d) / "LUT"
            p = FakeProject("DaVinci")
            h1 = hashlib.sha1(b"LUT").hexdigest()[:8]
            rel = install_lut(p, src, root)
            self.assertEqual(rel, f"resolve-video-skills/look-{h1}.cube")
            dest = root / rel
            self.assertEqual(dest.read_text(), "LUT")
            mtime = dest.stat().st_mtime_ns
            self.assertEqual(install_lut(p, src, root), rel)
            self.assertEqual(dest.stat().st_mtime_ns, mtime)  # identical: not copied again
            self.assertEqual(p.refreshed, 2)
            src.write_text("LUT2")               # another video's look with the same file name
            rel2 = install_lut(p, src, root)
            self.assertEqual(rel2, f"resolve-video-skills/look-{hashlib.sha1(b'LUT2').hexdigest()[:8]}.cube")
            self.assertEqual(dest.read_text(), "LUT")     # the grades using the first one keep it
            self.assertEqual((root / rel2).read_text(), "LUT2")


class FakeTimeline:
    def __init__(self, tracks=3, fps="25", off=()):
        self.tracks, self.fps, self.enabled, self.log = tracks, fps, {}, []
        self.off = set(off)
        self.tc_ok = True
        self.disable_ok = self.enable_ok = True

    def GetSetting(self, k):
        assert k == "timelineFrameRate"
        return self.fps

    def GetTrackCount(self, kind):
        return self.tracks

    def GetIsTrackEnabled(self, kind, n):
        return n not in self.off

    def SetTrackEnable(self, kind, n, on):
        self.log.append((n, on))
        if not (self.enable_ok if on else self.disable_ok):
            return False
        self.enabled[n] = on
        self.off.discard(n) if on else self.off.add(n)
        return True

    def SetCurrentTimecode(self, tc):
        self.log.append(("tc", tc))
        return self.tc_ok


class FakeResolve:
    EXPORT_LUT_17PTCUBE = 7
    page_ok = True

    def OpenPage(self, name):
        self.page = name
        return self.page_ok


class FakeStillProject:
    def __init__(self, tl, fail=False, write=True):
        self.tl, self.fail, self.write = tl, fail, write

    def ExportCurrentFrameAsStill(self, path):
        self.disabled_at_export = sorted(n for n, on in self.tl.enabled.items() if not on)
        if self.fail:
            raise RuntimeError("boom")
        if self.write:
            Path(path).write_bytes(b"png")
        return True


class StillTest(unittest.TestCase):
    def test_middle_frame_timecode_and_solo(self):
        with tempfile.TemporaryDirectory() as d:
            tl, item = FakeTimeline(tracks=4), FakeItem(track=2, start=1000, end=1100)
            proj = FakeStillProject(tl)
            out = export_item_still(FakeResolve(), proj, tl, item, Path(d) / "a.png", solo=True)
            self.assertEqual(out, Path(d) / "a.png")
            self.assertIn(("tc", "00:00:42:00"), tl.log)  # frame 1050 at 25 fps
            self.assertEqual(proj.disabled_at_export, [3, 4])
            self.assertEqual(tl.enabled, {3: True, 4: True})

    def test_not_solo_leaves_tracks(self):
        with tempfile.TemporaryDirectory() as d:
            tl = FakeTimeline()
            export_item_still(FakeResolve(), FakeStillProject(tl), tl, FakeItem(), Path(d) / "a.png", solo=False)
            self.assertEqual(tl.enabled, {})

    def test_solo_restores_tracks_on_error(self):
        with tempfile.TemporaryDirectory() as d:
            tl = FakeTimeline(tracks=3)
            with self.assertRaises(RuntimeError):
                export_item_still(FakeResolve(), FakeStillProject(tl, fail=True), tl, FakeItem(track=1),
                                  Path(d) / "a.png", solo=True)
            self.assertEqual(tl.enabled, {2: True, 3: True})

    def test_solo_keeps_tracks_user_disabled(self):
        with tempfile.TemporaryDirectory() as d:
            tl = FakeTimeline(tracks=4, off=(3,))
            export_item_still(FakeResolve(), FakeStillProject(tl), tl, FakeItem(track=2), Path(d) / "a.png", solo=True)
            self.assertNotIn(3, tl.enabled)  # never touched
            self.assertEqual(tl.enabled, {4: True})
            self.assertEqual(tl.off, {3})

    def test_failed_disable_raises_and_restores_the_others(self):
        with tempfile.TemporaryDirectory() as d:
            tl = FakeTimeline(tracks=3)
            calls = []

            def flaky(kind, n, on):
                calls.append((n, on))
                if n == 3 and not on:
                    return False
                tl.enabled[n] = on
                return True
            tl.SetTrackEnable = flaky
            with self.assertRaises(GradeError):
                export_item_still(FakeResolve(), FakeStillProject(tl), tl, FakeItem(track=1),
                                  Path(d) / "a.png", solo=True)
            self.assertEqual(tl.enabled, {2: True})     # track 2 was off, so it is turned back on
            self.assertNotIn((3, True), calls)          # track 3 was never turned off

    def test_failed_restore_warns(self):
        with tempfile.TemporaryDirectory() as d:
            tl = FakeTimeline(tracks=3)
            tl.enable_ok = False
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                export_item_still(FakeResolve(), FakeStillProject(tl), tl, FakeItem(track=1),
                                  Path(d) / "a.png", solo=True)
            self.assertIn("could not turn video track 2 back on", err.getvalue())
            self.assertIn("could not turn video track 3 back on", err.getvalue())

    def test_failed_openpage_and_timecode_raise(self):
        with tempfile.TemporaryDirectory() as d:
            tl = FakeTimeline(tracks=2)
            res = FakeResolve()
            res.page_ok = False
            with self.assertRaises(GradeError):
                export_item_still(res, FakeStillProject(tl), tl, FakeItem(track=1), Path(d) / "a.png", solo=True)
            self.assertEqual(tl.enabled, {2: True})
            tl.tc_ok = False
            with self.assertRaises(GradeError):
                export_item_still(FakeResolve(), FakeStillProject(tl), tl, FakeItem(), Path(d) / "a.png", solo=False)

    def test_raises_when_file_missing(self):
        with tempfile.TemporaryDirectory() as d:
            tl = FakeTimeline()
            with self.assertRaises(GradeError):
                export_item_still(FakeResolve(), FakeStillProject(tl, write=False), tl, FakeItem(),
                                  Path(d) / "a.png", solo=False)


class FingerprintTest(unittest.TestCase):
    def test_sha1_of_exported_lut(self):
        with tempfile.TemporaryDirectory() as d:
            item = FakeItem()
            self.assertEqual(fingerprint(item, Path(d), FakeResolve()), hashlib.sha1(b"lut-bytes").hexdigest())
            self.assertEqual(item.calls[0][1], 7)

    def test_failed_export_raises_and_stale_file_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "fingerprint.cube").write_bytes(b"stale")
            item = FakeItem()
            item.export_ok = False
            with self.assertRaises(GradeError):
                fingerprint(item, Path(d), FakeResolve())


PLAIN = (("", ""),)
OURS = tuple((label, "") for label in NODE_LABELS)


class ShapeGraph:
    def __init__(self, nodes):
        self.nodes = nodes

    def GetNumNodes(self):
        return len(self.nodes)

    def GetNodeLabel(self, i):
        return self.nodes[i - 1][0]

    def GetLUT(self, i):
        return self.nodes[i - 1][1]


class HandGradedTest(unittest.TestCase):
    def test_node_shape(self):
        g = ShapeGraph([("RVS Balance", ""), ("RVS Look", "resolve-video-skills/x.cube")])
        self.assertEqual(node_shape(g), (("RVS Balance", ""), ("RVS Look", "resolve-video-skills/x.cube")))
        self.assertIsNone(node_shape(None))
        g = ShapeGraph([(None, None)])
        self.assertEqual(node_shape(g), PLAIN)

    def test_hand_graded(self):
        ours = {"V1@50": "mine"}
        untouched = {"default"}
        self.assertFalse(hand_graded("V1@50", "default", PLAIN, ours, untouched))
        self.assertFalse(hand_graded("V1@50", "mine", OURS, ours, untouched))
        self.assertTrue(hand_graded("V1@50", "other", OURS, ours, untouched))
        self.assertTrue(hand_graded("V2@50", "mine", OURS, ours, untouched))
        self.assertTrue(hand_graded("V1@50", "x", None, ours, untouched))

    def test_structure_must_match_too(self):
        # The LUT fingerprint cannot see a window or blur change: the node layout is the guard.
        ours, untouched = {"V1@50": "mine"}, {"default"}
        added_node = (("", ""), ("", ""))
        self.assertTrue(hand_graded("V1@50", "default", added_node, ours, untouched))
        self.assertTrue(hand_graded("V1@50", "default", (("Skin", ""),), ours, untouched))
        self.assertTrue(hand_graded("V1@50", "default", (("", "a.cube"),), ours, untouched))
        renamed = (("RVS Balance", ""), ("My look", ""), ("RVS Vignette", ""))
        self.assertTrue(hand_graded("V1@50", "mine", renamed, ours, untouched))
        self.assertTrue(hand_graded("V1@50", "mine", OURS + (("", ""),), ours, untouched))

    def test_untouched_needs_a_plain_majority_of_two(self):
        shapes = [PLAIN, PLAIN, PLAIN, OURS, (("", "x.cube"),)]
        fps = ["u", "u", "tweaked", "graded", "lut"]
        self.assertEqual(untouched_fingerprints(list(zip(shapes, fps))), {"u"})
        self.assertEqual(untouched_fingerprints([(PLAIN, "a"), (OURS, "a")]), set())
        self.assertEqual(untouched_fingerprints([(PLAIN, "a"), (PLAIN, "b")]), set())
        self.assertEqual(untouched_fingerprints([(OURS, "a"), (None, "a")]), set())


if __name__ == "__main__":
    unittest.main()
