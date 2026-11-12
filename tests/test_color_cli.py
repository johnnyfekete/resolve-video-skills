"""video-color CLI: units and prepare, without ffmpeg, Vision or Resolve (fakes and patches)."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "skills" / "video-color" / "scripts"))

import color  # noqa: E402
import color_decisions  # noqa: E402

T0 = 86400
CAMERA = {"transfer": "arib-std-b67", "primaries": "bt2020", "matrix": "bt2020nc", "bit_depth": 10,
          "hdr": True, "camera": True}
SCREEN = {"transfer": "unknown", "primaries": "unknown", "matrix": "unknown", "bit_depth": 8,
          "hdr": False, "camera": False}
UNTOUCHED = "fp-untouched"
MEASURED = {"frame": {"luma": 140.0, "clip_pct": 4.1}, "face": {"luma": 213.0},
            "background": None, "neutral": None}


def _item(path, start, end, track=1, media="both", clip=None):
    return {"clip": clip or Path(path).name, "path": str(path), "start": start, "end": end,
            "src_start": 0, "src_end": end - start, "src_fps": 24.0, "media": media,
            "track": track}


class Workdir:
    """A project folder: state, plan, source stand-ins, optional framing context and transcript."""

    def __init__(self, root: Path):
        self.root = root
        src = root / "src"
        src.mkdir()
        (root / "generated" / "titles").mkdir(parents=True)
        self.a, self.b, self.c = src / "S01_A.MOV", src / "S02_B.MOV", src / "S03_broll.MOV"
        self.g = root / "generated" / "titles" / "title.mov"
        for p in (self.a, self.b, self.c, self.g):
            p.write_bytes(b"x")
        self.items = [
            _item(self.a, 0, 240),
            _item(self.a, 240, 600),
            _item(self.b, 600, 840),
            _item(self.c, 100, 200, track=2, media="video"),
            _item(self.g, 300, 400, track=3, media="video"),
        ]
        self.plan = {"schema": "rvs.plan/1",
                     "timeline": {"name": "T_v01", "fps": 24.0, "width": 1920, "height": 1080,
                                  "start_frame": T0},
                     "tracks": {}, "items": self.items, "unsupported": []}
        self.edit = root / ".edit"
        (self.edit / "plans").mkdir(parents=True)
        self.write_plan()
        (self.edit / "state.json").write_text(json.dumps({
            "schema": "rvs.state/1", "resolve_project": "scratch", "base_name": "T",
            "archive_folder": "Archive", "history": [],
            "current": {"version": 1, "timeline": "T_v01", "plan": "plans/v01_adopt.json"},
            "issues": [], "skipped": {}}))

    def write_plan(self):
        (self.edit / "plans" / "v01_adopt.json").write_text(json.dumps(self.plan))

    def framing_context(self, setups):
        fdir = self.edit / "framing"
        fdir.mkdir(parents=True, exist_ok=True)
        by_key = {f"V{i['track']}@{i['start']}": i for i in self.items}
        items = {}
        for sid, keys in setups.items():
            for k in keys:
                it = by_key[k]
                items[k] = {"clip": it["clip"], "path": it["path"], "track": it["track"],
                            "start": it["start"], "end": it["end"], "setup": sid}
        (fdir / "context.json").write_text(json.dumps(
            {"setups": {sid: {"items": keys} for sid, keys in setups.items()}, "items": items}))

    def transcript(self, lines):
        fdir = self.edit / "framing"
        fdir.mkdir(parents=True, exist_ok=True)
        (fdir / "transcript.md").write_text("# On-camera speech\n\n" + "\n".join(lines) + "\n")


def fmt_of(path):
    return SCREEN if "/generated/" in path else CAMERA


# ---------------------------------------------------------------- fake Resolve

class FakeGraph:
    def __init__(self, nodes=1, lut="", label=""):
        self.nodes, self.lut, self.label = nodes, lut, label

    def GetNumNodes(self):
        return self.nodes

    def GetLUT(self, n):
        return self.lut

    def GetNodeLabel(self, n):
        return self.label


class FakeTLItem:
    def __init__(self, d, fp=UNTOUCHED, graph=None):
        self.d, self.fp, self.graph = d, fp, graph or FakeGraph()

    def GetName(self):
        return self.d["clip"]

    def GetStart(self):
        return self.d["start"] + T0

    def GetEnd(self):
        return self.d["end"] + T0

    def GetTrackTypeAndIndex(self):
        return ["video", self.d["track"]]

    def GetNodeGraph(self):
        return self.graph


class FakeTimeline:
    def __init__(self, items, log):
        self.items, self.log, self.tc = items, log, "01:00:05:00"

    def GetName(self):
        return "T_v01"

    def GetStartFrame(self):
        return T0

    def GetTrackCount(self, kind):
        return max(i.d["track"] for i in self.items) if kind == "video" else 0

    def GetItemListInTrack(self, kind, n):
        return [i for i in self.items if i.d["track"] == n]

    def GetSetting(self, key):
        return "24"

    def GetCurrentTimecode(self):
        return self.tc

    def SetCurrentTimecode(self, tc):
        self.log.append(("timecode", tc))
        self.tc = tc
        return True


class FakeProject:
    def __init__(self, tl, log):
        self.tl, self.log = tl, log

    def GetCurrentTimeline(self):
        return self.tl

    def SetCurrentTimeline(self, tl):
        self.log.append(("set_timeline", tl.GetName()))
        return True


class FakeResolve:
    EXPORT_LUT_17PTCUBE = 1

    def __init__(self, log):
        self.log, self.page = log, "edit"

    def GetCurrentPage(self):
        return self.page

    def OpenPage(self, page):
        self.log.append(("page", page))
        self.page = page
        return True


class FakeSession:
    def __init__(self, w: Workdir, log, changes=(), fps=None):
        self.w, self.log, self.changes = w, log, list(changes)
        self.workdir = w.root
        self.state = json.loads((w.edit / "state.json").read_text())
        self.tl_items = [FakeTLItem(d, fp=(fps or {}).get(f"V{d['track']}@{d['start']}", UNTOUCHED))
                         for d in w.items]
        self.tl = FakeTimeline(self.tl_items, log)
        self.project = FakeProject(self.tl, log)
        self.resolve = FakeResolve(log)

    def check(self):
        self.log.append(("check",))
        return list(self.changes)

    def sync(self, summary="hand edits in Resolve"):
        self.log.append(("sync", summary))
        changes, self.changes = self.changes, []
        return {"version": 1, "timeline": "T_v01"} if changes else None

    def load_plan(self, rel=None):
        self.log.append(("load_plan",))
        return json.loads((self.w.edit / "plans" / "v01_adopt.json").read_text())

    def current_timeline(self):
        return self.tl


def run_prepare(w: Workdir, session: FakeSession, faces=None):
    """Run `color.py prepare` with every outside call faked. Returns (code, output, export calls)."""
    log = session.log
    exports = []

    def export(resolve, project, timeline, item, out, solo):
        exports.append({"key": f"V{item.d['track']}@{item.d['start']}", "solo": solo, "out": out})
        log.append(("export", item.d["start"]))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"png")
        return out

    def fingerprint(item, tmp, resolve):
        log.append(("fingerprint", item.d["start"]))
        return item.fp

    def review_copy(png, jpg):
        jpg.parent.mkdir(parents=True, exist_ok=True)
        jpg.write_bytes(b"jpg")
        return jpg

    def probe_frames(binary, images):
        return [(faces or {}).get(Path(p).stem, {"face": None, "eyes": None}) for p in images]

    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(color, "_session", return_value=session), \
            mock.patch.object(color, "color_format", side_effect=fmt_of), \
            mock.patch.object(color, "export_item_still", side_effect=export), \
            mock.patch.object(color, "fingerprint", side_effect=fingerprint), \
            mock.patch.object(color, "review_copy", side_effect=review_copy), \
            mock.patch.object(color, "measure_still", return_value=MEASURED), \
            mock.patch.object(color, "helper_path", return_value=Path("/bin/face_probe")), \
            mock.patch.object(color, "probe_frames", side_effect=probe_frames), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = color.main(["prepare", "--workdir", str(w.root)])
    return code, out.getvalue() + err.getvalue(), exports


class TestCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.w = Workdir(Path(self._td.name).resolve())

    def tearDown(self):
        self._td.cleanup()


# ---------------------------------------------------------------- units

class UnitsTest(TestCase):
    def test_units_group_on_camera_by_framing_setups(self):
        self.w.framing_context({"A": ["V1@0", "V1@600"], "B": ["V1@240"]})
        with mock.patch.object(color, "color_format", side_effect=fmt_of):
            u = color.units(self.w.plan, self.w.root, {})
        self.assertEqual(u["A"], {"items": ["V1@0", "V1@600"], "role": "on_camera"})
        self.assertEqual(u["B"], {"items": ["V1@240"], "role": "on_camera"})

    def test_units_broll_one_unit_per_item_and_graphics_excluded(self):
        self.w.framing_context({"A": ["V1@0", "V1@240"], "B": ["V1@600"]})
        with mock.patch.object(color, "color_format", side_effect=fmt_of):
            u = color.units(self.w.plan, self.w.root, {})
        self.assertEqual(u["V2@100"], {"items": ["V2@100"], "role": "broll"})
        self.assertNotIn("V3@300", u)
        self.assertNotIn("V3@300", [k for unit in u.values() for k in unit["items"]])
        self.assertEqual(set(u), {"A", "B", "V2@100"})

    def test_reclassify_overrides_role(self):
        self.w.framing_context({"A": ["V1@0", "V1@240"], "B": ["V1@600"]})
        with mock.patch.object(color, "color_format", side_effect=fmt_of):
            u = color.units(self.w.plan, self.w.root, {"V1@600": "graphic", "V2@100": "graphic"})
        self.assertEqual(set(u), {"A"})

    def test_regroups_when_framing_context_does_not_match(self):
        self.w.framing_context({"A": ["V1@0", "V1@240"]})   # V1@600 missing: stale context
        sigs = {"V1@0": [0] * 144, "V1@240": [0] * 144, "V1@600": [200] * 144}
        with mock.patch.object(color, "color_format", side_effect=fmt_of), \
                mock.patch.object(color, "item_frame", side_effect=lambda d, plan, it: Path(
                    f"V{it['track']}@{it['start']}")), \
                mock.patch.object(color, "signature", side_effect=lambda p: sigs[str(p)]):
            u = color.units(self.w.plan, self.w.root, {})
        self.assertEqual(u["A"]["items"], ["V1@0", "V1@240"])
        self.assertEqual(u["B"]["items"], ["V1@600"])

    def test_framing_context_with_a_changed_item_is_not_used(self):
        self.w.framing_context({"A": ["V1@0", "V1@240", "V1@600"]})
        self.w.items[2]["end"] = 830     # trimmed since framing ran
        self.w.write_plan()
        sigs = {"V1@0": [0] * 144, "V1@240": [0] * 144, "V1@600": [200] * 144}
        with mock.patch.object(color, "color_format", side_effect=fmt_of), \
                mock.patch.object(color, "item_frame", side_effect=lambda d, plan, it: Path(
                    f"V{it['track']}@{it['start']}")), \
                mock.patch.object(color, "signature", side_effect=lambda p: sigs[str(p)]):
            u = color.units(self.w.plan, self.w.root, {})
        self.assertEqual(u["B"]["items"], ["V1@600"])


class FaceBoxTest(unittest.TestCase):
    def test_probe_box_is_kept_top_left_and_clamped(self):
        det = {"face": [0.4, -0.02, 0.6, 0.35], "eyes": [0.5, 0.1]}
        self.assertEqual(color.face_box(det), [0.4, 0.0, 0.6, 0.35])

    def test_no_face_is_none(self):
        self.assertIsNone(color.face_box({"face": None, "eyes": None}))
        self.assertIsNone(color.face_box({}))

    def test_box_from_eyes_and_face_height(self):
        box = color.face_box({"eyes": [0.5, 0.3], "face_h": 0.2}, aspect=16 / 9)
        left, top, right, bottom = box
        self.assertAlmostEqual(bottom - top, 0.2)
        self.assertLess(top, 0.3)
        self.assertGreater(bottom, 0.3)
        self.assertAlmostEqual((left + right) / 2, 0.5)
        self.assertAlmostEqual((right - left) * 16 / 9, 0.2 * color.FACE_W_PER_H)


# ---------------------------------------------------------------- prepare

class PrepareTest(TestCase):
    def setUp(self):
        super().setUp()
        self.w.framing_context({"A": ["V1@0", "V1@240"], "B": ["V1@600"]})
        self.log = []

    def context(self):
        return json.loads((self.w.edit / "color" / "context.json").read_text())

    def decisions(self):
        return color_decisions.load(self.w.edit / "color" / "decisions.json")

    def test_prepare_writes_context_and_template(self):
        self.w.transcript(["00:11.00-00:14.00 A It was late at night when I started.",
                           "00:30.00-00:32.00 B Back at the desk."])
        faces = {"A": {"face": [0.4, 0.2, 0.6, 0.5], "eyes": [0.5, 0.3]}}
        code, out, exports = run_prepare(self.w, FakeSession(self.w, self.log), faces)
        self.assertEqual(code, 0, out)

        ctx = self.context()
        self.assertEqual(set(ctx["units"]), {"A", "B", "V2@100"})
        a = ctx["units"]["A"]
        self.assertEqual(a["still_item"], "V1@240")         # the longest item of the setup
        self.assertEqual(a["face"], [0.4, 0.2, 0.6, 0.5])
        self.assertTrue(Path(a["still"]).exists())
        self.assertEqual(Path(a["still"]), self.w.root / "generated" / "color" / "before" / "A.jpg")
        self.assertIsNone(ctx["units"]["B"]["face"])
        for key in ("V1@0", "V1@240", "V1@600", "V2@100", "V3@300"):
            it = ctx["items"][key]
            for field in ("clip", "path", "track", "start", "end", "timecode", "role", "format",
                          "hand_graded", "face"):
                self.assertIn(field, it, f"{key} {field}")
        self.assertEqual(ctx["items"]["V3@300"]["role"], "graphic")
        self.assertEqual(ctx["items"]["V2@100"]["role"], "broll")
        self.assertEqual(ctx["items"]["V1@240"]["face"], [0.4, 0.2, 0.6, 0.5])
        self.assertFalse(ctx["items"]["V1@0"]["hand_graded"])
        self.assertEqual(ctx["items"]["V1@0"]["format"], CAMERA)

        d = self.decisions()
        self.assertTrue(d["units"]["A"]["night"])
        self.assertEqual(d["units"]["A"]["hints"], ["00:11.00-00:14.00 A It was late at night when I started."])
        self.assertFalse(d["units"]["B"]["night"])
        self.assertEqual(d["units"]["V2@100"]["role"], "broll")
        self.assertEqual(sorted(e["key"] for e in exports), ["V1@240", "V1@600", "V2@100", "V3@300"])
        broll = ctx["units"]["V2@100"]
        self.assertEqual(Path(broll["still"]), self.w.root / "generated" / "color" / "before" / "V2_100.jpg")
        self.assertEqual(Path(broll["png"]), self.w.edit / "color" / "stills" / "before" / "V2_100.png")
        self.assertIn("face Y' 213", out)
        self.assertIn("clip 4.1%", out)

    def test_prepare_restores_page_and_playhead(self):
        code, out, _ = run_prepare(self.w, FakeSession(self.w, self.log))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.log[-2:], [("timecode", "01:00:05:00"), ("page", "edit")])
        names = [e[0] for e in self.log]
        self.assertEqual(self.log[names.index("page")], ("page", "color"))
        self.assertLess(names.index("page"), names.index("fingerprint"))

    def test_prepare_restores_page_playhead_and_open_timeline_on_error(self):
        s = FakeSession(self.w, self.log)
        other = FakeTimeline([], self.log)
        other.GetName = lambda: "T_v00_old"
        s.project.GetCurrentTimeline = lambda: other

        def failing(*a, **k):
            raise color.GradeError("still was not written")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(color, "_session", return_value=s), \
                mock.patch.object(color, "color_format", side_effect=fmt_of), \
                mock.patch.object(color, "fingerprint", side_effect=lambda item, tmp, r: item.fp), \
                mock.patch.object(color, "export_item_still", side_effect=failing), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = color.main(["prepare", "--workdir", str(self.w.root)])
        self.assertEqual(code, 2)
        self.assertIn("still was not written", err.getvalue())
        self.assertEqual(self.log[-3:], [("timecode", "01:00:05:00"), ("set_timeline", "T_v00_old"),
                                         ("page", "edit")])

    def test_a_failed_restore_still_restores_the_page(self):
        s = FakeSession(self.w, self.log)

        def broken(tc):
            raise RuntimeError("playhead stuck")
        s.tl.SetCurrentTimecode = broken
        code, out, _ = run_prepare(self.w, s)
        self.assertEqual(code, 0, out)
        self.assertIn("could not restore the playhead", out)
        self.assertEqual(self.log[-1], ("page", "edit"))

    def test_prepare_opens_the_tracked_timeline_and_restores_the_open_one(self):
        s = FakeSession(self.w, self.log)
        other = FakeTimeline([], self.log)
        other.GetName = lambda: "T_v00_old"
        s.project.GetCurrentTimeline = lambda: other
        code, out, _ = run_prepare(self.w, s)
        self.assertEqual(code, 0, out)
        sets = [e for e in self.log if e[0] == "set_timeline"]
        self.assertEqual(sets, [("set_timeline", "T_v01"), ("set_timeline", "T_v00_old")])

    def test_prepare_rerun_keeps_decisions(self):
        code, out, _ = run_prepare(self.w, FakeSession(self.w, self.log))
        self.assertEqual(code, 0, out)
        d = self.decisions()
        d["units"]["B"].update(night=True, reason="evening scene on the couch")
        d["reclassify"] = {"V2@100": "graphic"}
        d["issues"] = [{"text": "refilm", "where": "S02_B.MOV at 00:25.00"}]
        color_decisions.save(self.w.edit / "color" / "decisions.json", d)

        code, out, _ = run_prepare(self.w, FakeSession(self.w, []))
        self.assertEqual(code, 0, out)
        d2 = self.decisions()
        self.assertTrue(d2["units"]["B"]["night"])
        self.assertEqual(d2["units"]["B"]["reason"], "evening scene on the couch")
        self.assertEqual(d2["reclassify"], {"V2@100": "graphic"})
        self.assertEqual(d2["issues"], d["issues"])
        self.assertNotIn("V2@100", d2["units"])       # the reclassify took effect
        self.assertFalse((self.w.root / "generated" / "color" / "before" / "V2_100.jpg").exists())
        self.assertEqual(self.context()["items"]["V2@100"]["role"], "graphic")

    def test_prepare_records_hand_edits_first(self):
        code, out, _ = run_prepare(self.w, FakeSession(self.w, self.log, changes=["moved a clip", "trim"]))
        self.assertEqual(code, 0, out)
        names = [e[0] for e in self.log]
        self.assertEqual(names[:2], ["check", "sync"])
        self.assertLess(names.index("sync"), names.index("load_plan"))
        self.assertIn("recorded 2 hand edits", out)

    def test_no_hand_edits_no_sync(self):
        code, out, _ = run_prepare(self.w, FakeSession(self.w, self.log))
        self.assertEqual(code, 0, out)
        self.assertNotIn("sync", [e[0] for e in self.log])

    def test_pending_step_is_refused(self):
        s = FakeSession(self.w, self.log)
        s.state["pending"] = {"step": "framing", "timeline": "T_v02_framing"}
        code, out, exports = run_prepare(self.w, s)
        self.assertEqual(code, 2)
        self.assertIn("framing", out)
        self.assertEqual(exports, [])

    def test_graphic_item_gets_a_before_still(self):
        # V4 covers the screen recording on V3 at its middle frame.
        self.w.items.append(_item(self.w.c, 340, 360, track=4, media="video", clip="S05_broll.MOV"))
        self.w.write_plan()
        code, out, exports = run_prepare(self.w, FakeSession(self.w, self.log))
        self.assertEqual(code, 0, out)
        g = [e for e in exports if e["key"] == "V3@300"]
        self.assertEqual(len(g), 1)
        self.assertTrue(g[0]["solo"])
        self.assertEqual(g[0]["out"], self.w.edit / "color" / "stills" / "before" / "graphic-V3_300.png")
        it = self.context()["items"]["V3@300"]
        jpg = self.w.root / "generated" / "color" / "before" / "graphic-V3_300.jpg"
        self.assertEqual(Path(it["before_still"]), jpg)
        self.assertTrue(jpg.exists())
        self.assertEqual(Path(it["before_png"]), g[0]["out"])
        self.assertTrue(it["solo"])
        self.assertEqual(it["before"], MEASURED)
        self.assertNotIn("before_still", self.context()["items"]["V1@0"])

    def test_covered_item_still_is_soloed(self):
        # V3 covers V1@600-840 for its whole length.
        self.w.items.append(_item(self.w.c, 600, 840, track=3, media="video", clip="S04_broll.MOV"))
        self.w.write_plan()
        code, out, exports = run_prepare(self.w, FakeSession(self.w, self.log))
        self.assertEqual(code, 0, out)
        solo = {e["key"]: e["solo"] for e in exports}
        self.assertTrue(solo["V1@600"])
        self.assertFalse(solo["V1@240"])
        self.assertTrue(self.context()["units"]["B"]["solo"])

    def test_hand_graded_item_is_marked(self):
        fps = {"V1@0": "fp-user-grade", "V1@240": "fp-ours"}
        (self.w.edit / "color").mkdir(parents=True, exist_ok=True)
        (self.w.edit / "color" / "applied.json").write_text(json.dumps({"items": {"V1@240": "fp-ours"}}))
        s = FakeSession(self.w, self.log, fps=fps)
        for it in s.tl_items:   # the graded ones have our three nodes / a user's node
            if it.fp != UNTOUCHED:
                it.graph = FakeGraph(nodes=3, label="RVS Balance")
        code, out, _ = run_prepare(self.w, s)
        self.assertEqual(code, 0, out)
        items = self.context()["items"]
        self.assertTrue(items["V1@0"]["hand_graded"])
        self.assertFalse(items["V1@240"]["hand_graded"])
        self.assertFalse(items["V1@600"]["hand_graded"])
        self.assertIn("1 hand-graded", out)


class MainErrorTest(unittest.TestCase):
    def test_os_and_value_errors_exit_2_with_a_message(self):
        for exc in (OSError("disk full"), ValueError("bad json")):
            err = io.StringIO()
            with mock.patch.object(color, "_session", side_effect=exc), \
                    contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = color.main(["prepare", "--workdir", "."])
            self.assertEqual(code, 2)
            self.assertIn(f"error: {exc}", err.getvalue())


class UntouchedTest(unittest.TestCase):
    def test_most_common_fingerprint_of_plain_one_node_items(self):
        graphs = [FakeGraph(), FakeGraph(), FakeGraph(), FakeGraph(nodes=3), FakeGraph(lut="x.cube")]
        fps = ["u", "u", "tweaked", "graded", "lut"]
        self.assertEqual(color.untouched_fingerprints(list(zip(graphs, fps))), {"u"})

    def test_no_plain_items_gives_empty_set(self):
        self.assertEqual(color.untouched_fingerprints([(FakeGraph(nodes=2), "a")]), set())


if __name__ == "__main__":
    unittest.main()
