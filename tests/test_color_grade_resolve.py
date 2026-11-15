import contextlib
import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "skills" / "video-color" / "scripts"))

import grade_resolve  # noqa: E402
from grade_resolve import (LOOK_NODE, NODE_LABELS, OLD_LABELS, GradeError, apply_grade,  # noqa: E402
                           ensure_unmanaged, export_grade, export_item_still, fingerprint, grade_text,
                           hand_graded, node_shape, untouched_fingerprints)
import drx  # noqa: E402
from probe import INPUT_FORMATS  # noqa: E402

grade_resolve.SETTLE = 0      # no waiting for a viewer in tests
TEMPLATE = (ROOT / "skills" / "video-color" / "assets" / "nodes_template.drx").read_text()


class FakeGraph:
    def __init__(self, item, labels):
        self.item, self.labels = item, labels

    def GetNumNodes(self):
        return len(self.labels)

    def GetNodeLabel(self, i):
        return self.labels[i - 1]

    def GetLUT(self, i):
        return self.item.luts.get(i, "")

    def SetLUT(self, node, path):
        self.item.calls.append(("SetLUT", node, path))
        if self.item.lut_ok:
            self.item.luts[node] = path
        return self.item.lut_ok

    def ApplyGradeFromDRX(self, path, mode):
        self.item.calls.append(("ApplyGradeFromDRX", path, mode))
        self.item.applied = True
        return self.item.drx_ok


class FakeItem:
    def __init__(self, labels=NODE_LABELS, track=2, start=100, end=300):
        self.labels, self.track, self.start, self.end = list(labels), track, start, end
        self.calls, self.applied, self.lut_ok, self.graphs, self.luts = [], False, True, 0, {}
        self.drx_ok = self.export_ok = True

    def GetName(self):
        return "clip.mov"

    def GetNodeGraph(self):
        self.graphs += 1
        return FakeGraph(self, self.labels if self.applied else ["Node 1"])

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


class ApplyGradeTest(unittest.TestCase):
    def test_applies_the_file_and_checks_the_labels(self):
        item = FakeItem()
        apply_grade(item, Path("/t/unit.drx"))
        self.assertEqual(item.calls, [("ApplyGradeFromDRX", "/t/unit.drx", 0)])
        self.assertEqual(item.graphs, 2)  # re-fetched after applying

    def test_sets_the_lut_on_the_look_node(self):
        item = FakeItem()
        apply_grade(item, Path("t.drx"), "Vendor/Look.cube")
        self.assertEqual(LOOK_NODE, 5)
        self.assertIn(("SetLUT", 5, "Vendor/Look.cube"), item.calls)

    def test_raises_when_the_lut_fails(self):
        item = FakeItem()
        item.lut_ok = False
        with self.assertRaises(GradeError):
            apply_grade(item, Path("t.drx"), "Vendor/Look.cube")

    def test_raises_on_wrong_labels_or_count(self):
        for labels in (("CST >", "Other", "Contrast", "Saturation", "Look", "< CST"), NODE_LABELS[:3]):
            item = FakeItem(labels=labels)
            with self.assertRaises(GradeError):
                apply_grade(item, Path("t.drx"), "Vendor/Look.cube")
            self.assertFalse(any(c[0] == "SetLUT" for c in item.calls))

    def test_a_copied_hand_grade_may_have_any_layout(self):
        item = FakeItem(labels=("CST >", "Balance", "", "Look", "< CST"))
        apply_grade(item, Path("hand.drx"), labels=None)
        self.assertEqual(len(item.calls), 1)

    def test_refused_file_raises(self):
        item = FakeItem()
        item.drx_ok = False
        with self.assertRaises(GradeError):
            apply_grade(item, Path("t.drx"))


class GradeTextTest(unittest.TestCase):
    def nodes(self, text):
        return {n["label"]: n for n in drx.nodes(drx.read_body(text))}

    def test_input_transform_follows_the_format(self):
        for name in ("hlg", "pq", "rec709", "applelog", "slog3-sgamut3cine"):
            fmt = INPUT_FORMATS[name]
            n = self.nodes(grade_text(TEMPLATE, fmt, {"offset": [0, 0, 0], "sat": 1.34}))
            first = n["CST >"]["ofx"]
            self.assertEqual((first["inputColorSpace"], first["inputGamma"]), (fmt["space"], fmt["gamma"]))
            self.assertEqual(first["doInvOOTF"], int(fmt["inverse_ootf"]))
            self.assertEqual((first["outputColorSpace"], first["outputGamma"]),
                             ("DWG_COLORSPACE", "DAV_INTER_OETF_GAMMA"))
            self.assertEqual(n["< CST"], self.nodes(TEMPLATE)["< CST"])     # the way out never changes

    def test_template_grade_changes_nothing_else(self):
        base = self.nodes(TEMPLATE)
        n = self.nodes(grade_text(TEMPLATE, INPUT_FORMATS["hlg"], {"offset": [0.0, 0.0, 0.0], "sat": 1.34}))
        self.assertEqual(n, base)

    def test_offset_and_saturation(self):
        n = self.nodes(grade_text(TEMPLATE, INPUT_FORMATS["hlg"], {"offset": [0.05, 0.04, 0.03], "sat": 1.5}))
        bal = n["Balance"]["values"]
        for pid, want in zip(drx.OFFSET, (0.05, 0.04, 0.03)):
            self.assertAlmostEqual(bal[pid], want, places=5)
        self.assertAlmostEqual(bal[drx.GAIN[0]], 0.838, places=5)        # the template's balance stays
        self.assertAlmostEqual(bal[drx.LIFT[0]], -0.058, places=5)
        self.assertAlmostEqual(n["Saturation"]["values"][drx.SATURATION], 1.5, places=5)
        self.assertEqual(n["Contrast"], self.nodes(TEMPLATE)["Contrast"])
        self.assertEqual(n["Look"]["values"], {})


class FakeProject:
    def __init__(self, **settings):
        self.settings, self.set_ok, self.sets = dict(settings), True, []

    def GetSetting(self, k):
        return self.settings.get(k)

    def SetSetting(self, k, v):
        self.sets.append((k, v))
        if self.set_ok:
            self.settings[k] = v
        return self.set_ok


class UnmanagedTest(unittest.TestCase):
    def test_a_project_already_set_up_is_left_alone(self):
        p = FakeProject(colorScienceMode="davinciYRGB", colorSpaceTimeline="DaVinci WG/Intermediate")
        self.assertEqual(ensure_unmanaged(p), [])
        self.assertEqual(p.sets, [])

    def test_a_colour_managed_project_is_switched_and_reported(self):
        p = FakeProject(colorScienceMode="davinciYRGBColorManagedv2", colorSpaceTimeline="Rec.709 Gamma 2.4")
        self.assertEqual(ensure_unmanaged(p), [
            ("colorScienceMode", "davinciYRGBColorManagedv2", "davinciYRGB"),
            ("colorSpaceTimeline", "Rec.709 Gamma 2.4", "DaVinci WG/Intermediate")])
        self.assertEqual(ensure_unmanaged(p), [])

    def test_failed_set_raises(self):
        p = FakeProject(colorScienceMode="davinciYRGBColorManagedv2")
        p.set_ok = False
        with self.assertRaises(GradeError):
            ensure_unmanaged(p)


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
    """`pictures`: what the viewer shows on each export in turn (the last one repeats)."""

    def __init__(self, tl, fail=False, write=True, pictures=(b"png",)):
        self.tl, self.fail, self.write, self.pictures, self.exports = tl, fail, write, list(pictures), 0

    def ExportCurrentFrameAsStill(self, path):
        self.disabled_at_export = sorted(n for n, on in self.tl.enabled.items() if not on)
        if self.fail:
            raise RuntimeError("boom")
        if self.write:
            Path(path).write_bytes(self.pictures[min(self.exports, len(self.pictures) - 1)])
        self.exports += 1
        return True


class StillTest(unittest.TestCase):
    def setUp(self):
        grade_resolve._seen.clear()

    def test_exports_until_the_picture_stops_changing(self):
        with tempfile.TemporaryDirectory() as d:
            tl = FakeTimeline()
            proj = FakeStillProject(tl, pictures=(b"previous clip", b"this clip"))
            out = export_item_still(FakeResolve(), proj, tl, FakeItem(), Path(d) / "a.png", solo=False)
            self.assertEqual(out.read_bytes(), b"this clip")
            self.assertEqual(proj.exports, 3)       # stale, fresh, fresh again

    def test_a_picture_already_exported_for_another_clip_is_tried_again(self):
        with tempfile.TemporaryDirectory() as d:
            tl = FakeTimeline()
            first = FakeStillProject(tl, pictures=(b"clip one",))
            export_item_still(FakeResolve(), first, tl, FakeItem(start=100), Path(d) / "a.png", solo=False)
            self.assertEqual(first.exports, 2)
            late = FakeStillProject(tl, pictures=(b"clip one", b"clip one", b"clip two"))   # the viewer lags
            out = export_item_still(FakeResolve(), late, tl, FakeItem(start=900), Path(d) / "b.png", solo=False)
            self.assertEqual(out.read_bytes(), b"clip two")
            again = FakeStillProject(tl, pictures=(b"clip one",))     # the same clip again: no retry
            export_item_still(FakeResolve(), again, tl, FakeItem(start=100), Path(d) / "c.png", solo=False)
            self.assertEqual(again.exports, 2)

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


class FakeAlbum:
    def __init__(self, write=True):
        self.write, self.exported, self.deleted = write, [], []

    def ExportStills(self, stills, folder, prefix, fmt):
        self.exported.append((stills, folder, prefix, fmt))
        if self.write:
            (Path(folder) / f"{prefix}_1.2.1.drx").write_text("<drx/>")
            (Path(folder) / f"{prefix}_1.2.1.png").write_bytes(b"png")
        return True

    def DeleteStills(self, stills):
        self.deleted.append(stills)
        return True


class FakeGalleryProject:
    def __init__(self, album):
        self.album = album

    def GetGallery(self):
        return self

    def GetCurrentStillAlbum(self):
        return self.album


class GrabTimeline(FakeTimeline):
    still = "still-1"

    def GrabStill(self):
        self.log.append("grab")
        self.disabled_at_grab = sorted(n for n, on in self.enabled.items() if not on)
        return self.still


class ExportGradeTest(unittest.TestCase):
    def test_grabs_exports_and_deletes_the_still(self):
        with tempfile.TemporaryDirectory() as d:
            tl, album = GrabTimeline(tracks=3), FakeAlbum()
            (Path(d) / "hand-V1_50_9.9.9.drx").write_text("old")     # from an earlier run
            out = export_grade(FakeResolve(), FakeGalleryProject(album), tl, FakeItem(track=1, start=1000, end=1100),
                               Path(d), "hand-V1_50")
            self.assertEqual(out, Path(d) / "hand-V1_50_1.2.1.drx")
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()), ["hand-V1_50_1.2.1.drx"])
            self.assertEqual(album.exported[0][0], ["still-1"])
            self.assertEqual(album.deleted, [["still-1"]])           # the gallery is left as it was
            self.assertEqual(tl.disabled_at_grab, [2, 3])            # the grabbed clip is the one showing
            self.assertEqual(tl.enabled, {2: True, 3: True})
            self.assertIn(("tc", "00:00:42:00"), tl.log)

    def test_nothing_exported_raises_and_still_cleans_up(self):
        with tempfile.TemporaryDirectory() as d:
            tl, album = GrabTimeline(), FakeAlbum(write=False)
            with self.assertRaises(GradeError):
                export_grade(FakeResolve(), FakeGalleryProject(album), tl, FakeItem(), Path(d), "hand-x")
            self.assertEqual(album.deleted, [["still-1"]])

    def test_no_still_raises(self):
        with tempfile.TemporaryDirectory() as d:
            tl = GrabTimeline()
            tl.still = None
            with self.assertRaises(GradeError):
                export_grade(FakeResolve(), FakeGalleryProject(FakeAlbum()), tl, FakeItem(), Path(d), "hand-x")
            with self.assertRaises(GradeError):
                export_grade(FakeResolve(), FakeGalleryProject(None), GrabTimeline(), FakeItem(), Path(d), "hand-x")


PLAIN = (("", ""),)
OURS = tuple((label, "Vendor/Look.cube" if label == "Look" else "") for label in NODE_LABELS)
OLD = tuple((label, "") for label in OLD_LABELS)


class ShapeGraph:
    def __init__(self, nodes):
        self.nodes = nodes

    def GetNumNodes(self):
        return len(self.nodes)

    def GetNodeLabel(self, i):
        return self.nodes[i - 1][0]

    def GetLUT(self, i):
        return self.nodes[i - 1][1]


def rec(fp, shape=OURS):
    return {"fp": fp, "shape": shape}


class HandGradedTest(unittest.TestCase):
    def test_node_shape(self):
        g = ShapeGraph([("Balance", ""), ("Look", "Vendor/Look.cube")])
        self.assertEqual(node_shape(g), (("Balance", ""), ("Look", "Vendor/Look.cube")))
        self.assertIsNone(node_shape(None))
        g = ShapeGraph([(None, None)])
        self.assertEqual(node_shape(g), PLAIN)

    def test_hand_graded(self):
        ours = {"V1@50": rec("mine")}
        untouched = {"default"}
        self.assertFalse(hand_graded("V1@50", "default", PLAIN, ours, untouched))
        self.assertFalse(hand_graded("V1@50", "mine", OURS, ours, untouched))
        self.assertTrue(hand_graded("V1@50", "other", OURS, ours, untouched))
        self.assertTrue(hand_graded("V2@50", "mine", OURS, ours, untouched))
        self.assertTrue(hand_graded("V1@50", "x", None, ours, untouched))

    def test_the_users_own_chain_has_our_labels_and_is_still_his(self):
        # same six labels, never recorded: labels alone cannot make a grade ours
        self.assertTrue(hand_graded("V1@50", "his", OURS, {}, set()))
        # recorded by an earlier run, then regraded by hand with the same labels
        self.assertTrue(hand_graded("V1@50", "his", OURS, {"V1@50": rec("mine")}, set()))

    def test_structure_must_match_too(self):
        # The LUT fingerprint cannot see a window or blur change: the node layout is the guard.
        ours, untouched = {"V1@50": rec("mine")}, {"default"}
        added_node = (("", ""), ("", ""))
        self.assertTrue(hand_graded("V1@50", "default", added_node, ours, untouched))
        self.assertTrue(hand_graded("V1@50", "default", (("Skin", ""),), ours, untouched))
        self.assertTrue(hand_graded("V1@50", "default", (("", "a.cube"),), ours, untouched))
        self.assertTrue(hand_graded("V1@50", "mine", OURS + (("", ""),), ours, untouched))
        other_lut = tuple((label, "Other.cube" if label == "Look" else "") for label in NODE_LABELS)
        self.assertTrue(hand_graded("V1@50", "mine", other_lut, ours, untouched))

    def test_a_copy_of_a_hand_grade_is_ours_with_whatever_layout_it_has(self):
        seven = OURS[:4] + (("", ""),) + OURS[4:]
        ours = {"V1@50": rec("copied", seven)}
        self.assertFalse(hand_graded("V1@50", "copied", seven, ours, set()))
        self.assertTrue(hand_graded("V1@50", "copied", OURS, ours, set()))

    def test_first_design_layout_is_ours_when_recorded_whatever_its_fingerprint(self):
        # recorded under a colour-managed project: the fingerprint no longer matches
        ours = {"V1@50": {"fp": "from-the-managed-project", "shape": None}}
        self.assertFalse(hand_graded("V1@50", "different-now", OLD, ours, set()))
        self.assertTrue(hand_graded("V2@50", "different-now", OLD, ours, set()))       # never recorded
        renamed = (("RVS Balance", ""), ("My look", ""), ("RVS Vignette", ""))
        self.assertTrue(hand_graded("V1@50", "different-now", renamed, ours, set()))
        self.assertFalse(hand_graded("V1@50", "from-the-managed-project", renamed, ours, set()))

    def test_untouched_needs_a_plain_majority_of_two(self):
        shapes = [PLAIN, PLAIN, PLAIN, OURS, (("", "x.cube"),)]
        fps = ["u", "u", "tweaked", "graded", "lut"]
        self.assertEqual(untouched_fingerprints(list(zip(shapes, fps))), {"u"})
        self.assertEqual(untouched_fingerprints([(PLAIN, "a"), (OURS, "a")]), set())
        self.assertEqual(untouched_fingerprints([(PLAIN, "a"), (PLAIN, "b")]), set())
        self.assertEqual(untouched_fingerprints([(OURS, "a"), (None, "a")]), set())


if __name__ == "__main__":
    unittest.main()
