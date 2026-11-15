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
import drx  # noqa: E402
from probe import INPUT_FORMATS  # noqa: E402

T0 = 86400
CAMERA = {"transfer": "arib-std-b67", "primaries": "bt2020", "matrix": "bt2020nc", "bit_depth": 10,
          "hdr": True, "camera": True, "input": "hlg", "input_note": None}
SCREEN = {"transfer": "unknown", "primaries": "unknown", "matrix": "unknown", "bit_depth": 8,
          "hdr": False, "camera": False, "input": "rec709", "input_note": None}
SDR_CAMERA = {"transfer": "bt709", "primaries": "bt709", "matrix": "bt709", "bit_depth": 8,
              "hdr": False, "camera": True, "input": "rec709", "input_note": None}
UNTOUCHED = "fp-untouched"
NODE_LABELS = ("CST >", "Balance", "Contrast", "Saturation", "Look", "< CST")
OLD_LABELS = ("RVS Balance", "RVS Look", "RVS Vignette")
MEASURED = {"frame": {"luma": 140.0, "clip_pct": 4.1}, "face": {"luma": 213.0, "hue": 130.0, "clip_pct": 0.0},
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
    def __init__(self, nodes=1, lut="", label="", labels=None):
        self.labels = list(labels) if labels else [label] * nodes
        self.lut = lut

    def GetNumNodes(self):
        return len(self.labels)

    def GetLUT(self, n):
        return self.lut

    def GetNodeLabel(self, n):
        return self.labels[n - 1]


def ours_graph(lut=""):
    return FakeGraph(labels=NODE_LABELS, lut=lut)


def shape_of(graph):
    return [[label, graph.lut] for label in graph.labels]


class FakeMedia:
    """A media pool item, shared by every timeline item of its source file."""

    def __init__(self, path, space="Project", log=None):
        self.path, self.space, self.log = path, space, log if log is not None else []

    def GetClipProperty(self, k):
        assert k == "Input Color Space"
        return self.space

    def SetClipProperty(self, k, v):
        assert k == "Input Color Space"
        self.log.append(("input_space", Path(self.path).name, v))
        self.space = v
        return True


class FakeTLItem:
    def __init__(self, d, fp=UNTOUCHED, graph=None, media=None):
        self.d, self.fp, self.graph = d, fp, graph or FakeGraph()
        self.key = f"V{d['track']}@{d['start']}"
        self.media = media or FakeMedia(d["path"])
        self.graded = None      # "solved" or "copy" once this skill wrote a grade
        self.grade = None       # {"offset", "sat", "input", "lut"} of a solved grade

    def GetMediaPoolItem(self):
        return self.media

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
    def __init__(self, items, log, name="T_v01"):
        self.items, self.log, self.tc, self.name = items, log, "01:00:05:00", name

    def GetName(self):
        return self.name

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
        self.settings = {"colorScienceMode": "davinciYRGB", "colorSpaceTimeline": "DaVinci WG/Intermediate"}

    def GetSetting(self, key):
        return self.settings.get(key)

    def SetSetting(self, key, value):
        self.log.append(("setting", key, value))
        self.settings[key] = value
        return True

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
        self.media = {d["path"]: FakeMedia(d["path"], "Project", log) for d in w.items}
        self.tl_items = [FakeTLItem(d, fp=(fps or {}).get(f"V{d['track']}@{d['start']}", UNTOUCHED),
                                    media=self.media[d["path"]])
                         for d in w.items]
        self.tl = FakeTimeline(self.tl_items, log)
        self.project = FakeProject(self.tl, log)
        self.resolve = FakeResolve(log)
        self.issues = []
        self.fork = None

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

    def begin_step(self, step):
        self.log.append(("begin_step", step))
        items = [FakeTLItem(i.d, fp=i.fp, graph=i.graph, media=i.media) for i in self.tl_items]
        self.fork = FakeTimeline(items, self.log, name="T_v02_color")
        self.project.tl = self.fork
        return self.fork

    def finish_step(self, summary):
        self.log.append(("finish_step", summary))
        return {"version": 2, "timeline": "T_v02_color"}

    def abandon_step(self):
        self.log.append(("abandon_step",))
        self.project.tl = self.tl
        return {"step": "color"}

    def resolve_issue(self, issue_id, note=""):
        self.log.append(("resolve", issue_id, note))
        for i in self.state["issues"]:
            if i["id"] == issue_id:
                i.update(status="resolved", resolution=note)

    def add_issue(self, step, text, where=None):
        self.log.append(("issue", step, text, where))
        self.issues.append({"step": step, "text": text, "where": where})
        return {"id": f"I{len(self.issues)}"}


def run_prepare(w: Workdir, session: FakeSession, faces=None, fmt=None):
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
            mock.patch.object(color, "color_format", side_effect=fmt or fmt_of), \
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

    def applied(self, items, graph=None):
        (self.w.edit / "color").mkdir(parents=True, exist_ok=True)
        data = {"items": items}
        if graph is not None:
            data["shapes"] = {k: shape_of(graph) for k in items}
        (self.w.edit / "color" / "applied.json").write_text(json.dumps(data))

    def test_hand_graded_item_is_marked(self):
        # The user's own chain carries the same node labels as ours: only the record tells them apart.
        fps = {"V1@0": "fp-user-grade", "V1@240": "fp-ours"}
        self.applied({"V1@240": "fp-ours"}, ours_graph())
        s = FakeSession(self.w, self.log, fps=fps)
        for it in s.tl_items:
            if it.fp != UNTOUCHED:
                it.graph = ours_graph()
        code, out, exports = run_prepare(self.w, s)
        self.assertEqual(code, 0, out)
        items = self.context()["items"]
        self.assertTrue(items["V1@0"]["hand_graded"])
        self.assertFalse(items["V1@240"]["hand_graded"])
        self.assertFalse(items["V1@600"]["hand_graded"])
        self.assertIn("1 hand-graded", out)
        # a before-still of the hand-graded item, so apply can prove it was not touched
        hand = [e for e in exports if e["out"].name == "hand-V1_0.png"]
        self.assertEqual(len(hand), 1)
        self.assertEqual(Path(items["V1@0"]["before_png"]), hand[0]["out"])
        self.assertTrue((self.w.root / "generated" / "color" / "before" / "hand-V1_0.jpg").exists())
        self.assertNotIn("before_png", items["V1@240"])

    def test_the_unit_still_shows_a_clip_this_skill_grades(self):
        # V1@240 is the longest of setup A, but hand-graded: the still is taken on V1@0.
        s = FakeSession(self.w, self.log, fps={"V1@240": "fp-user-grade"})
        for it in s.tl_items:
            if it.key == "V1@240":
                it.graph = ours_graph()
        code, out, _ = run_prepare(self.w, s)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.context()["units"]["A"]["still_item"], "V1@0")

    def test_first_design_grades_recorded_under_a_managed_project_stay_ours(self):
        # applied.json of the first design: fingerprints taken in a colour-managed project no
        # longer match, but the three RVS nodes on a recorded item are still this skill's.
        self.applied({"V1@0": "fp-managed", "V1@240": "fp-managed-2"})
        s = FakeSession(self.w, self.log, fps={"V1@0": "fp-now", "V1@240": "fp-now-2", "V1@600": "fp-x"})
        for it in s.tl_items:
            if it.key in ("V1@0", "V1@240", "V1@600"):
                it.graph = FakeGraph(labels=OLD_LABELS)
        code, out, _ = run_prepare(self.w, s)
        self.assertEqual(code, 0, out)
        items = self.context()["items"]
        self.assertFalse(items["V1@0"]["hand_graded"])
        self.assertFalse(items["V1@240"]["hand_graded"])
        self.assertTrue(items["V1@600"]["hand_graded"])       # same labels, but never recorded

    def test_hand_grade_the_fingerprint_cannot_see_is_caught_by_the_layout(self):
        # V1@0: a node added (e.g. a window) leaves the exported LUT unchanged.
        # V1@240: our fingerprint, but the user renamed a node.
        self.applied({"V1@240": "fp-ours"}, ours_graph())
        s = FakeSession(self.w, self.log, fps={"V1@240": "fp-ours"})
        graphs = {"V1@0": FakeGraph(nodes=2),
                  "V1@240": FakeGraph(labels=("CST >", "Balance", "Contrast", "My sat", "Look", "< CST"))}
        for it in s.tl_items:
            it.graph = graphs.get(it.key, it.graph)
        code, out, _ = run_prepare(self.w, s)
        self.assertEqual(code, 0, out)
        items = self.context()["items"]
        self.assertTrue(items["V1@0"]["hand_graded"])
        self.assertTrue(items["V1@240"]["hand_graded"])
        self.assertFalse(items["V1@600"]["hand_graded"])

    def test_one_plain_item_is_not_a_majority(self):
        # Only V1@600 is plain: its fingerprint cannot be trusted as "untouched".
        s = FakeSession(self.w, self.log, fps={"V1@0": "a", "V1@240": "b", "V2@100": "c"})
        for it in s.tl_items:
            if it.key in ("V1@0", "V1@240", "V2@100"):
                it.graph = FakeGraph(nodes=2)
        code, out, _ = run_prepare(self.w, s)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.context()["items"]["V1@600"]["hand_graded"])

    def test_graphics_are_not_fingerprinted(self):
        code, out, _ = run_prepare(self.w, FakeSession(self.w, self.log))
        self.assertEqual(code, 0, out)
        self.assertNotIn(300, [e[1] for e in self.log if e[0] == "fingerprint"])
        g = self.context()["items"]["V3@300"]
        self.assertIsNone(g["fingerprint"])
        self.assertFalse(g["hand_graded"])

    def test_on_camera_item_without_camera_tags_is_graded_with_a_warning(self):
        def fmt(path):
            return SCREEN if path.endswith("S02_B.MOV") or "/generated/" in path else CAMERA
        code, out, _ = run_prepare(self.w, FakeSession(self.w, self.log), fmt=fmt)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.context()["items"]["V1@600"]["role"], "on_camera")
        self.assertEqual(self.context()["items"]["V3@300"]["role"], "graphic")
        self.assertIn("warning: S02_B.MOV at 00:25.00 has no camera metadata; graded as on-camera", out)

    def test_prepare_does_not_care_how_the_project_is_colour_managed(self):
        s = FakeSession(self.w, self.log)
        s.project.settings["colorScienceMode"] = "davinciYRGBColorManagedv2"
        code, out, exports = run_prepare(self.w, s)
        self.assertEqual(code, 0, out)
        self.assertNotIn("setting", [e[0] for e in self.log])     # prepare changes nothing

    def test_a_guessed_input_format_is_warned_about(self):
        guess = dict(CAMERA, transfer="unknown", hdr=False, input="applelog",
                     input_note="taken as Apple Log: an Apple camera file in Rec.2020 with no transfer tag")

        def fmt(path):
            return guess if path.endswith("S02_B.MOV") else fmt_of(path)
        code, out, _ = run_prepare(self.w, FakeSession(self.w, self.log), fmt=fmt)
        self.assertEqual(code, 0, out)
        self.assertIn("warning: S02_B.MOV at 00:25.00: taken as Apple Log", out)
        self.assertEqual(self.context()["items"]["V1@600"]["format"]["input"], "applelog")


# ---------------------------------------------------------------- apply and check

DAY_LUT, NIGHT_LUT = "Vendor/Day.cube", "Vendor/Night.cube"
KEYFRAMES = {(1, 240): {"transform.zoom": [[0, "1", "linear"], [48, "1.1", "linear"]]}}
LOOK = json.loads((ROOT / "skills" / "video-color" / "assets" / "look.json").read_text())
GAIN = LOOK["exposure_gain"]


class Apply:
    """Fakes for every outside call of apply/check. A solved clip's measurements follow the
    Balance offset and the saturation found in the grade file it was given (the files are the
    real ones apply generates). `base`: face Y' per item key at the template grade."""

    def __init__(self, session, base=None, chroma=None, changed=(), lose_keyframes=False,
                 grade_error_on=None, bad_copy=False):
        self.s, self.log = session, session.log
        self.base, self.chroma = base or {}, chroma or {}
        self.changed, self.gates = set(changed), set()
        self.lose, self.grade_error_on, self.bad_copy = lose_keyframes, grade_error_on, bad_copy
        self.exported = {}
        self.lut_root = session.w.root / "LUT"
        (self.lut_root / "Vendor").mkdir(parents=True, exist_ok=True)
        for rel in (DAY_LUT, NIGHT_LUT):
            (self.lut_root / rel).write_text("LUT")

    def apply_grade(self, item, path, lut=None, labels=NODE_LABELS):
        if item.key == self.grade_error_on:
            raise color.GradeError("ApplyGradeFromDRX refused the grade")
        text = Path(path).read_text()
        if text.startswith("HAND "):               # a grade exported from a hand-graded item
            self.log.append(("copy", item.key, text.split()[1]))
            item.graded, item.grade = "copy", None
            item.fp = "fp-broken-copy" if self.bad_copy else text.split()[2]
            item.graph = FakeGraph(labels=NODE_LABELS + ("",), lut="his.cube")
            assert labels is None
            return
        nodes = {n["label"]: n for n in drx.nodes(drx.read_body(text))}
        assert tuple(nodes) == NODE_LABELS or set(nodes) == set(NODE_LABELS)
        first = nodes["CST >"]["ofx"]
        fmt = next(k for k, v in INPUT_FORMATS.items()
                   if (v["space"], v["gamma"]) == (first["inputColorSpace"], first["inputGamma"]))
        offset = [nodes["Balance"]["values"].get(pid, 0.0) for pid in drx.OFFSET]
        item.graded = "solved"
        item.grade = {"offset": offset, "sat": nodes["Saturation"]["values"][drx.SATURATION],
                      "input": fmt, "lut": lut}
        item.fp = f"fp-graded-{item.key}"
        item.graph = ours_graph(lut or "")
        self.log.append(("grade", item.key, Path(path).name, lut, fmt))

    def export_grade(self, resolve, project, timeline, item, out_dir, name):
        self.log.append(("export_grade", item.key, timeline.GetName()))
        out = Path(out_dir) / f"{name}_1.1.1.drx"
        out.write_text(f"HAND {item.key} {item.fp}")
        return out

    def export(self, resolve, project, timeline, item, out, solo):
        self.log.append(("export", item.key, timeline.GetName()))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"png")
        self.exported[str(out)] = item
        return out

    def measure(self, png, face, neutral_max_chroma=None):
        self.gates.add(neutral_max_chroma)
        item = self.exported[str(png)]
        g = item.grade or {"offset": [0.0, 0.0, 0.0], "sat": LOOK["saturation"]}
        y = self.base.get(item.key, 120.0) + GAIN * sum(g["offset"]) / 3
        chroma = self.chroma.get(item.key, 17.0) * g["sat"] / LOOK["saturation"]
        return {"frame": {"luma": y, "clip_pct": 0.0, "hue": 115.0},
                "face": {"luma": y, "hue": 115.0, "chroma": chroma, "clip_pct": 0.0} if face else None,
                "background": None, "neutral": None}

    def same_picture(self, a, b):
        return self.exported[str(b)].key not in self.changed

    def fingerprint(self, item, tmp, resolve):
        self.log.append(("fingerprint", item.key))
        return item.fp

    def keyframes(self, timeline, resolve):
        self.log.append(("keyframes", timeline.GetName()))
        if self.lose and timeline.GetName() == "T_v02_color":
            return {}
        return dict(KEYFRAMES)

    def run(self, w, *args, cmd="apply"):
        def review_copy(png, jpg):
            jpg.parent.mkdir(parents=True, exist_ok=True)
            jpg.write_bytes(b"jpg")
            return jpg

        def contact_sheet(rows, out):
            self.log.append(("sheet", len(rows)))
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"jpg")
            return out

        def probe(binary, images):
            return [{"face": [0.4, 0.2, 0.6, 0.5]} for _ in images]

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict("os.environ", {"RVS_CONFIG_DIR": str(w.root / "config")}), \
                mock.patch.object(color, "_session", return_value=self.s), \
                mock.patch.object(color, "LUT_ROOT", self.lut_root), \
                mock.patch.object(color, "apply_grade", side_effect=self.apply_grade), \
                mock.patch.object(color, "export_grade", side_effect=self.export_grade), \
                mock.patch.object(color, "export_item_still", side_effect=self.export), \
                mock.patch.object(color, "measure_still", side_effect=self.measure), \
                mock.patch.object(color, "same_picture", side_effect=self.same_picture), \
                mock.patch.object(color, "fingerprint", side_effect=self.fingerprint), \
                mock.patch.object(color.rvs, "timeline_keyframes", side_effect=self.keyframes), \
                mock.patch.object(color, "review_copy", side_effect=review_copy), \
                mock.patch.object(color, "contact_sheet", side_effect=contact_sheet), \
                mock.patch.object(color, "helper_path", return_value=Path("/bin/face_probe")), \
                mock.patch.object(color, "probe_frames", side_effect=probe), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = color.main([cmd, "--workdir", str(w.root), *args])
        return code, out.getvalue() + err.getvalue()


LUTS = ("--lut", DAY_LUT, "--night-lut", NIGHT_LUT)


class ApplyTest(TestCase):
    def setUp(self):
        super().setUp()
        self.w.framing_context({"A": ["V1@0", "V1@240"], "B": ["V1@600"]})
        self.prepare()
        self.log = []

    def prepare(self, session=None, fmt=None):
        code, out, _ = run_prepare(self.w, session or FakeSession(self.w, []), fmt=fmt)
        self.assertEqual(code, 0, out)

    def session(self, **kw):
        return FakeSession(self.w, self.log, **kw)

    def hand_session(self, *keys):
        """A session where `keys` carry the user's own chain (our labels, his fingerprint)."""
        s = self.session(fps={k: f"fp-his-{k}" for k in keys})
        for it in s.tl_items:
            if it.key in keys:
                it.graph = FakeGraph(labels=NODE_LABELS + ("",), lut="his.cube")
        return s

    def decide(self, **fields):
        p = self.w.edit / "color" / "decisions.json"
        d = color_decisions.load(p)
        for name, v in fields.items():
            if name in d["units"]:
                d["units"][name]["night"] = v
            else:
                d[name] = v
        color_decisions.save(p, d)

    def names(self):
        return [e[0] for e in self.log]

    def events(self, name):
        return [e for e in self.log if e[0] == name]

    def issues(self, s):
        return [(i["text"], i["where"]) for i in s.issues]

    def applied(self):
        return json.loads((self.w.edit / "color" / "applied.json").read_text())

    def report(self):
        return (self.w.root / "generated" / "color" / "REPORT.md").read_text()

    # -- the normal run

    def test_apply_order_and_summary(self):
        s = self.session()
        code, out = Apply(s).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        n = self.names()
        self.assertLess(n.index("keyframes"), n.index("begin_step"))
        self.assertEqual(self.log[n.index("begin_step")], ("begin_step", "color"))
        self.assertLess(n.index("begin_step"), n.index("grade"))
        self.assertLess(n.index("grade"), n.index("finish_step"))
        self.assertNotIn("abandon_step", n)
        self.assertNotIn("setting", n)              # the project was already set up
        graded = sorted({e[1] for e in self.events("grade")})
        self.assertEqual(graded, ["V1@0", "V1@240", "V1@600", "V2@100"])
        for e in self.events("grade"):
            self.assertEqual(e[3], DAY_LUT)
            self.assertEqual(e[4], "hlg")
            self.assertTrue(e[2].endswith("-hlg.drx"))
        self.assertTrue(all(e[2] == "T_v02_color" for e in self.events("export")))
        for it in s.tl_items:                       # the source timeline is never graded
            self.assertIsNone(it.graded)
        fork = {i.key: i for i in s.fork.items}
        self.assertEqual(fork["V1@0"].grade, fork["V1@240"].grade)   # one grade per setup
        self.assertEqual(fork["V1@0"].grade["offset"], [0.0, 0.0, 0.0])   # it fits: the template grade
        self.assertIsNone(fork["V3@300"].graded)
        summary = self.events("finish_step")[0][1]
        self.assertEqual(summary, "2 setups, 1 b-roll graded (0 night), 0 clips copied from hand grades, "
                                  "0 hand-graded left alone, chain log-chain v2, look LUT Vendor/Day.cube")
        applied = self.applied()
        self.assertEqual(applied["look"], {"name": "log-chain", "version": 2})
        self.assertEqual(applied["luts"], {"day": DAY_LUT, "night": NIGHT_LUT})
        self.assertEqual(applied["items"], {k: f"fp-graded-{k}" for k in graded})
        self.assertEqual(applied["shapes"]["V1@0"], [[label, DAY_LUT] for label in NODE_LABELS])
        gdir = self.w.root / "generated" / "color"
        self.assertTrue((gdir / "sheet.jpg").exists())
        report = self.report()
        self.assertIn("## A", report)
        self.assertIn("Balance offset +0.000 +0.000 +0.000, saturation 1.34", report)
        self.assertIn("input Rec.2100 HLG", report)
        self.assertIn("look LUT Vendor/Day.cube", report)
        self.assertTrue((gdir / "after" / "A.jpg").exists())
        self.assertTrue((self.w.edit / "color" / "drx" / "A-hlg.drx").exists())
        self.assertEqual(s.issues, [])
        self.assertIn("T_v02_color", out)

    def test_lut_is_recorded_for_the_video_and_as_the_default(self):
        code, out = Apply(self.session()).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        cfg = json.loads((self.w.edit / "config.json").read_text())
        self.assertEqual((cfg["color_look_lut"], cfg["color_look_lut_night"]), (DAY_LUT, NIGHT_LUT))
        user = json.loads((self.w.root / "config" / "color.json").read_text())
        self.assertEqual(user["color_look_lut"], DAY_LUT)
        self.log.clear()                            # the next run needs no flags
        code, out = Apply(self.session()).run(self.w)
        self.assertEqual(code, 0, out)
        self.assertEqual({e[3] for e in self.events("grade")}, {DAY_LUT})

    def test_without_a_lut_the_look_node_stays_empty_and_the_run_says_so(self):
        s = self.session()
        code, out = Apply(s).run(self.w)
        self.assertEqual(code, 0, out)
        self.assertIn("no look LUT configured: the Look node stays empty", out)
        self.assertEqual({e[3] for e in self.events("grade")}, {None})
        self.assertIn("look LUT none", self.events("finish_step")[0][1])
        self.assertIn("none (the Look node is empty)", self.report())

    def test_a_lut_that_is_not_in_resolves_folder_fails_before_the_fork(self):
        code, out = Apply(self.session()).run(self.w, "--lut", "Vendor/Missing.cube")
        self.assertEqual(code, 2)
        self.assertIn("not in Resolve's LUT folder", out)
        self.assertNotIn("begin_step", self.names())

    # -- solving

    def test_a_dark_setup_is_lifted_and_shares_one_grade(self):
        lo, hi = LOOK["targets"]["on_camera"]["face_y"]
        s = self.session()
        code, out = Apply(s, base={"V1@240": lo - 30.0, "V1@0": lo - 30.0}).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        fork = {i.key: i for i in s.fork.items}
        self.assertGreater(fork["V1@240"].grade["offset"][0], 0)
        self.assertEqual(fork["V1@0"].grade, fork["V1@240"].grade)
        self.assertEqual(fork["V1@600"].grade["offset"], [0.0, 0.0, 0.0])
        self.assertFalse([t for t, _ in self.issues(s) if t.startswith("face")], self.issues(s))
        self.assertRegex(self.report(), r"Balance offset \+0\.\d+ \+0\.\d+ \+0\.\d+")

    def test_apply_unconverged_unit_raises_its_flags(self):
        s = self.session()
        code, out = Apply(s, base={"V1@600": -200.0}).run(self.w, *LUTS)   # out of the solver's reach
        self.assertEqual(code, 0, out)
        flags = [(t, w) for t, w in self.issues(s) if "too dark" in t]
        self.assertTrue(flags, self.issues(s))
        self.assertIn("S02_B.MOV", flags[0][1])

    def test_a_clip_that_drifts_from_its_setup_is_flagged(self):
        s = self.session()
        code, out = Apply(s, base={"V1@0": 120.0 + LOOK["targets"]["drift"]["face_y"] + 5}).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        drift = [(t, w) for t, w in self.issues(s) if "drifts" in t]
        self.assertEqual(len(drift), 1, self.issues(s))
        self.assertIn("S01_A.MOV at 00:00.00", drift[0][1])

    def test_apply_night_unit_uses_the_night_lut_and_darker_target(self):
        self.decide(A=True)
        s = self.session()
        code, out = Apply(s).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        luts = {e[1]: e[3] for e in self.events("grade")}
        self.assertEqual((luts["V1@0"], luts["V1@240"], luts["V1@600"]), (NIGHT_LUT, NIGHT_LUT, DAY_LUT))
        self.assertIn("(1 night)", self.events("finish_step")[0][1])
        fork = {i.key: i for i in s.fork.items}
        night_y = 120 + GAIN * fork["V1@240"].grade["offset"][0]
        lo, hi = LOOK["targets"]["night"]["frame_y"]
        self.assertTrue(lo <= night_y <= hi, night_y)
        self.assertEqual(s.issues, [])

    def test_stills_measure_neutrals_with_the_look_gate(self):
        a = Apply(self.session())
        code, out = a.run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        self.assertEqual(a.gates, {3 * LOOK["targets"]["neutral_chroma_max"]})

    # -- input formats

    def test_each_clip_gets_the_transform_of_its_own_file(self):
        def fmt(path):
            return SDR_CAMERA if path.endswith("S03_broll.MOV") else fmt_of(path)
        self.prepare(fmt=fmt)
        code, out = Apply(self.session()).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        inputs = {e[1]: e[4] for e in self.events("grade")}
        self.assertEqual(inputs, {"V1@0": "hlg", "V1@240": "hlg", "V1@600": "hlg", "V2@100": "rec709"})
        self.assertIn("input Rec.709 Gamma 2.4 (SDR)", self.report())

    def test_one_setup_with_two_file_formats_shares_the_grade_not_the_transform(self):
        def fmt(path):      # V1@0 and V1@240 are the same file here, so give setup B's file to A
            return SDR_CAMERA if path.endswith("S02_B.MOV") else fmt_of(path)
        self.w.framing_context({"A": ["V1@0", "V1@240", "V1@600"]})
        self.prepare(fmt=fmt)
        lo = LOOK["targets"]["on_camera"]["face_y"][0]
        s = self.session()
        code, out = Apply(s, base={"V1@240": lo - 30.0}).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        fork = {i.key: i for i in s.fork.items}
        self.assertEqual((fork["V1@240"].grade["input"], fork["V1@600"].grade["input"]), ("hlg", "rec709"))
        self.assertEqual(fork["V1@240"].grade["offset"], fork["V1@600"].grade["offset"])
        self.assertGreater(fork["V1@600"].grade["offset"][0], 0)

    def test_the_agent_can_name_an_input_format(self):
        self.decide(input={"V1@600": "slog3-sgamut3cine"})
        code, out = Apply(self.session()).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        self.assertEqual({e[1]: e[4] for e in self.events("grade")}["V1@600"], "slog3-sgamut3cine")
        self.assertIn("Sony S-Log3 / S-Gamut3.Cine", self.report())

    def test_an_unknown_input_name_fails_before_the_fork(self):
        self.decide(input={"V1@600": "kodak-magic"})
        code, out = Apply(self.session()).run(self.w, *LUTS)
        self.assertEqual(code, 2)
        self.assertIn("input.V1@600", out)
        self.assertIn("slog3-sgamut3cine", out)       # the known names are listed
        self.assertNotIn("begin_step", self.names())

    def test_a_guessed_or_unknown_format_becomes_an_issue_naming_the_clip(self):
        note = "colour format not recognised (transfer linear, primaries bt709); treated as Rec.709"

        def fmt(path):
            return dict(SDR_CAMERA, transfer="linear", input_note=note) if path.endswith("S02_B.MOV") \
                else fmt_of(path)
        self.prepare(fmt=fmt)
        s = self.session()
        code, out = Apply(s).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        self.assertIn((f"{note}; check the clip, or name its format under \"input\" in decisions.json",
                       "S02_B.MOV at 00:25.00"), self.issues(s))
        self.log.clear()                 # once the agent names the format, the issue is not raised
        self.decide(input={"V1@600": "rec709"})
        s = self.session()
        code, out = Apply(s).run(self.w)
        self.assertEqual(code, 0, out)
        self.assertFalse([t for t, _ in self.issues(s) if "not recognised" in t])

    def test_on_camera_item_without_camera_tags_gets_an_issue(self):
        ctx_path = self.w.edit / "color" / "context.json"
        ctx = json.loads(ctx_path.read_text())
        ctx["items"]["V1@600"]["format"] = SCREEN   # as prepare records it (role stays on_camera)
        ctx_path.write_text(json.dumps(ctx))
        s = self.session()
        code, out = Apply(s).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        self.assertIn(("no camera metadata; graded as on-camera footage", "S02_B.MOV at 00:25.00"),
                      self.issues(s))
        self.assertIn("V1@600", [e[1] for e in self.events("grade")])

    # -- hand grades

    def test_a_hand_grade_spreads_within_its_own_setup(self):
        s = self.hand_session("V1@0")
        self.prepare(self.hand_session("V1@0"))
        self.log.clear()
        code, out = Apply(s).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.events("export_grade"), [("export_grade", "V1@0", "T_v02_color")])
        self.assertEqual(self.events("copy"), [("copy", "V1@240", "V1@0")])
        self.assertEqual(sorted({e[1] for e in self.events("grade")}), ["V1@600", "V2@100"])
        fork = {i.key: i for i in s.fork.items}
        self.assertIsNone(fork["V1@0"].graded)                    # his clip is never written
        self.assertEqual(fork["V1@240"].fp, "fp-his-V1@0")        # an exact copy
        applied = self.applied()
        self.assertEqual(set(applied["items"]), {"V1@240", "V1@600", "V2@100"})   # the copy is ours
        self.assertEqual(applied["items"]["V1@240"], "fp-his-V1@0")
        self.assertEqual(applied["shapes"]["V1@240"], [[label, "his.cube"] for label in NODE_LABELS + ("",)])
        summary = self.events("finish_step")[0][1]
        self.assertIn("1 setups, 1 b-roll graded (0 night), 1 clips copied from hand grades, "
                      "1 hand-graded left alone", summary)
        report = self.report()
        self.assertIn("## A (on_camera, copied from a hand grade)", report)
        self.assertIn("Exact copy of the hand grade of S01_A.MOV at 00:00.00", report)
        self.assertIn("S01_A.MOV at 00:00.00; picture identical before and after", report)
        self.assertEqual(s.issues, [])                            # nothing for a person to do
        self.assertEqual(self.events("sheet"), [("sheet", 5)])    # 3 units, the hand clip, the screen

    def test_the_copy_is_ours_on_the_next_run_and_his_clip_still_is_not(self):
        self.prepare(self.hand_session("V1@0"))
        code, out = Apply(self.hand_session("V1@0")).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        self.log.clear()
        s = self.hand_session("V1@0")
        for it in s.tl_items:       # the timeline as the first run left it
            if it.key == "V1@240":
                it.fp, it.graph = "fp-his-V1@0", FakeGraph(labels=NODE_LABELS + ("",), lut="his.cube")
        code, out = Apply(s).run(self.w)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.events("copy"), [("copy", "V1@240", "V1@0")])
        self.assertIn("1 hand-graded left alone", self.events("finish_step")[0][1])

    def test_a_hand_graded_clip_alone_in_its_unit_is_left_alone(self):
        self.prepare(self.hand_session("V1@600", "V2@100"))
        s = self.hand_session("V1@600", "V2@100")
        code, out = Apply(s).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.events("copy"), [])
        self.assertEqual(self.events("export_grade"), [])
        self.assertEqual(sorted({e[1] for e in self.events("grade")}), ["V1@0", "V1@240"])
        self.assertIn("2 hand-graded left alone", self.events("finish_step")[0][1])
        self.assertNotIn("V1@600", self.applied()["items"])

    def test_a_copy_that_does_not_match_its_source_abandons_the_step(self):
        self.prepare(self.hand_session("V1@0"))
        s = self.hand_session("V1@0")
        code, out = Apply(s, bad_copy=True).run(self.w, *LUTS)
        self.assertEqual(code, 2)
        self.assertIn("does not match its source", out)
        self.assertIn("abandon_step", self.names())
        self.assertFalse((self.w.edit / "color" / "applied.json").exists())

    def test_a_hand_graded_clip_that_looks_different_afterwards_abandons_the_step(self):
        self.prepare(self.hand_session("V1@0"))
        s = self.hand_session("V1@0")
        code, out = Apply(s, changed={"V1@0"}).run(self.w, *LUTS)
        self.assertEqual(code, 2)
        self.assertIn("hand-graded clips look different after grading", out)
        self.assertIn("S01_A.MOV at 00:00.00", out)
        self.assertIn("abandon_step", self.names())
        self.assertNotIn("finish_step", self.names())

    def test_a_hand_grade_is_not_copied_onto_another_file_format(self):
        def fmt(path):
            return SDR_CAMERA if path.endswith("S02_B.MOV") else fmt_of(path)
        self.w.framing_context({"A": ["V1@0", "V1@240", "V1@600"]})
        self.prepare(self.hand_session("V1@0"), fmt=fmt)
        s = self.hand_session("V1@0")
        code, out = Apply(s).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.events("copy"), [("copy", "V1@240", "V1@0")])
        self.assertEqual({e[1]: e[4] for e in self.events("grade")}["V1@600"], "rec709")

    def test_first_design_grades_are_replaced(self):
        # v1 of this skill recorded these under a colour-managed project; fingerprints moved since.
        keys = ["V1@0", "V1@240", "V1@600", "V2@100"]
        (self.w.edit / "color" / "applied.json").write_text(json.dumps(
            {"look": {"name": "house-warm", "version": 1}, "strength": 1.0,
             "items": {k: f"fp-managed-{k}" for k in keys}}))

        def old_session():
            s = self.session(fps={k: f"fp-now-{k}" for k in keys})
            for it in s.tl_items:
                if it.key in keys:
                    it.graph = FakeGraph(labels=OLD_LABELS, lut="resolve-video-skills/old.cube")
            return s
        self.prepare(old_session())
        self.log.clear()
        s = old_session()
        code, out = Apply(s).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted({e[1] for e in self.events("grade")}), keys)
        self.assertIn("0 hand-graded left alone", self.events("finish_step")[0][1])

    def test_apply_rerun_regrades_only_own_items(self):
        code, out = Apply(self.session()).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        fps = dict(self.applied()["items"])
        fps["V1@240"] = "fp-user-tweak"            # the user changed one of our grades

        def again():
            s = FakeSession(self.w, self.log, fps=fps)
            for it in s.tl_items:
                if it.key in fps:
                    it.graph = ours_graph(DAY_LUT)
            return s
        self.prepare(again())
        self.log.clear()
        code, out = Apply(again()).run(self.w)
        self.assertEqual(code, 0, out)
        # V1@240 is his now, so the rest of its setup follows it; the others are solved again
        self.assertEqual(self.events("copy"), [("copy", "V1@0", "V1@240")])
        self.assertEqual(sorted({e[1] for e in self.events("grade")}), ["V1@600", "V2@100"])
        self.assertIn("1 hand-graded left alone", self.events("finish_step")[0][1])
        self.assertEqual(set(self.applied()["items"]), {"V1@0", "V1@600", "V2@100"})

    # -- screens and project settings

    def test_graphics_are_never_written_and_are_proved_unchanged(self):
        s = self.session()
        code, out = Apply(s).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        self.assertNotIn("V3@300", [e[1] for e in self.events("grade") + self.events("fingerprint")])
        self.assertIn("title.mov at 00:12.50", self.report())
        self.assertIn("picture identical", self.report())
        self.assertTrue((self.w.root / "generated" / "color" / "after" / "graphic-V3_300.jpg").exists())
        self.assertEqual(self.events("sheet"), [("sheet", 4)])     # 3 units + the screen

    def test_apply_flags_changed_screen(self):
        s = self.session()
        code, out = Apply(s, changed={"V3@300"}).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        screen = [(t, w) for t, w in self.issues(s) if "screen" in t]
        self.assertEqual(screen, [("screen looks different after grading; check it", "title.mov at 00:12.50")])

    def test_a_colour_managed_project_is_switched_and_reported(self):
        self.prepare(self.hand_session("V2@100"))
        s = self.hand_session("V2@100")
        s.project.settings.update(colorScienceMode="davinciYRGBColorManagedv2",
                                  colorSpaceTimeline="Rec.709 Gamma 2.4")
        # everything looks different once the project stops converting the clips itself
        code, out = Apply(s, changed={"V2@100", "V3@300"}).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.events("setting"), [("setting", "colorScienceMode", "davinciYRGB"),
                                                  ("setting", "colorSpaceTimeline", "DaVinci WG/Intermediate")])
        n = self.names()
        self.assertLess(n.index("begin_step"), n.index("setting"))
        self.assertLess(n.index("setting"), n.index("grade"))
        self.assertIn("project switched: colorScienceMode davinciYRGBColorManagedv2→davinciYRGB",
                      self.events("finish_step")[0][1])
        texts = dict((t.split(";")[0].split(" (")[0], w) for t, w in self.issues(s))
        self.assertEqual(texts["project colour settings changed for the whole project"], "T_v02_color")
        self.assertIn(("hand-graded clip looks different under the changed project colour settings; check it",
                       "S03_broll.MOV at 00:04.17"), self.issues(s))
        self.assertIn(("screen looks different under the changed project colour settings; check it",
                       "title.mov at 00:12.50"), self.issues(s))
        self.assertIn("colorScienceMode: davinciYRGBColorManagedv2 → davinciYRGB", self.report())

    def test_project_changes_are_named_when_the_step_is_abandoned(self):
        s = self.session()
        s.project.settings["colorScienceMode"] = "davinciYRGBColorManagedv2"
        code, out = Apply(s, grade_error_on="V1@600").run(self.w, *LUTS)
        self.assertEqual(code, 2)
        self.assertIn("Project-wide changes already made (kept): project setting colorScienceMode", out)

    # -- failures

    def test_apply_abandons_when_keyframes_lost(self):
        s = self.session()
        code, out = Apply(s, lose_keyframes=True).run(self.w, *LUTS)
        self.assertEqual(code, 2)
        self.assertIn("abandon_step", self.names())
        self.assertNotIn("finish_step", self.names())
        self.assertIn("S01_A.MOV", out)
        self.assertIn("keyframes", out)
        self.assertEqual(s.issues, [])
        self.assertFalse((self.w.edit / "color" / "applied.json").exists())

    def test_apply_refuses_when_keyframes_cannot_be_read(self):
        s = self.session()
        a = Apply(s)
        a.keyframes = lambda tl, r: None
        code, out = a.run(self.w, *LUTS)
        self.assertEqual(code, 2)
        self.assertNotIn("begin_step", self.names())
        self.assertIn("keyframes", out)

    def test_apply_abandons_on_grade_error(self):
        s = self.session()
        code, out = Apply(s, grade_error_on="V1@600").run(self.w, *LUTS)
        self.assertEqual(code, 2)
        self.assertIn("ApplyGradeFromDRX refused", out)
        self.assertIn("abandon_step", self.names())
        self.assertNotIn("finish_step", self.names())
        self.assertEqual(s.issues, [])
        self.assertFalse((self.w.edit / "color" / "applied.json").exists())

    def test_apply_raises_decision_issues(self):
        self.decide(issues=[{"text": "wall looks green, check the white balance", "where": "S02_B.MOV at 00:25.00"}])
        s = self.session()
        code, out = Apply(s).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        self.assertIn(("wall looks green, check the white balance", "S02_B.MOV at 00:25.00"), self.issues(s))

    def test_flags_of_an_earlier_run_are_closed_when_not_raised_again(self):
        self.decide(issues=[{"text": "check the night call", "where": "S02_B.MOV at 00:25.00"}])
        s = self.session()
        s.state["issues"] = [
            {"id": "I1", "step": "color", "status": "open", "text": "frame too bright (Y' 201, target 125-160)",
             "where": "S01_A.MOV at 00:00.00"},                       # about a grade this run replaces
            {"id": "I2", "step": "color", "status": "open", "text": "check the night call",
             "where": "S02_B.MOV at 00:25.00"},                       # raised again: stays
            {"id": "I3", "step": "framing", "status": "open", "text": "eye line high"},
            {"id": "I4", "step": "color", "status": "resolved", "text": "old", "where": "x"}]
        code, out = Apply(s).run(self.w, *LUTS)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.events("resolve"), [("resolve", "I1", "superseded: regraded in T_v02_color")])
        self.assertIn("1 colour issues of earlier runs closed as superseded: I1", out)
        n = self.names()
        self.assertLess(n.index("finish_step"), n.index("resolve"))

    def test_apply_refuses_a_stale_context(self):
        self.w.items[2]["end"] = 830
        self.w.write_plan()
        s = self.session()
        code, out = Apply(s).run(self.w, *LUTS)
        self.assertEqual(code, 2)
        self.assertIn("prepare", out)
        self.assertNotIn("begin_step", self.names())

    def test_check_measures_and_changes_nothing(self):
        s = self.session()
        lo = LOOK["targets"]["on_camera"]["face_y"][0]
        code, out = Apply(s, base={"V1@600": lo - 20.0}).run(self.w, cmd="check")
        self.assertEqual(code, 0, out)
        n = self.names()
        for name in ("begin_step", "grade", "copy", "export_grade", "finish_step", "issue", "setting", "sync"):
            self.assertNotIn(name, n)
        self.assertTrue(all(e[2] == "T_v01" for e in self.events("export")))
        self.assertIn("face too dark", out)
        self.assertIn("B", out)


class MainErrorTest(unittest.TestCase):
    def test_os_and_value_errors_exit_2_with_a_message(self):
        for exc in (OSError("disk full"), ValueError("bad json")):
            err = io.StringIO()
            with mock.patch.object(color, "_session", side_effect=exc), \
                    contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = color.main(["prepare", "--workdir", "."])
            self.assertEqual(code, 2)
            self.assertIn(f"error: {exc}", err.getvalue())


if __name__ == "__main__":
    unittest.main()
