"""Thin layer over the Resolve grading calls video-color uses (see references/resolve-notes.md)."""
import hashlib
import sys
import time
from collections import Counter
from pathlib import Path

import drx

NODE_LABELS = ("CST >", "Balance", "Contrast", "Saturation", "Look", "< CST")
OLD_LABELS = ("RVS Balance", "RVS Look", "RVS Vignette")   # the layout of this skill's first design
LOOK_NODE = NODE_LABELS.index("Look") + 1
LUT_ROOT = Path("/Library/Application Support/Blackmagic Design/DaVinci Resolve/LUT")
SCIENCE = "davinciYRGB"
TIMELINE_SPACE = "DaVinci WG/Intermediate"
SETTLE = 0.3                      # seconds the viewer gets to catch up before a still
_seen: dict[str, tuple] = {}      # still digest -> (track, start) of the item it was exported for


class GradeError(RuntimeError):
    pass


def ensure_unmanaged(project) -> list[tuple[str, str, str]]:
    """The chain converts every clip itself, so the project must not: colour science DaVinci
    YRGB (not colour managed), timeline colour space DaVinci WG/Intermediate (what the colour
    space aware tools assume). Returns [(setting, old, new)] for what it changed."""
    changes = []
    for key, want in (("colorScienceMode", SCIENCE), ("colorSpaceTimeline", TIMELINE_SPACE)):
        old = project.GetSetting(key) or ""
        if old == want:
            continue
        if not project.SetSetting(key, want):
            raise GradeError(f"could not set the project's {key} to {want!r}")
        changes.append((key, old, want))
    return changes


def grade_text(template: str, fmt: dict, grade: dict) -> str:
    """The template grade file with the input transform of `fmt` (a probe.INPUT_FORMATS row)
    on the first node, `grade["offset"]` on Balance and `grade["sat"]` on Saturation."""
    body = drx.read_body(template)
    body = drx.set_ofx(body, NODE_LABELS[0], {"inputColorSpace": fmt["space"], "inputGamma": fmt["gamma"],
                                              "doInvOOTF": int(bool(fmt["inverse_ootf"]))})
    if any(grade["offset"]):
        body = drx.set_values(body, "Balance", dict(zip(drx.OFFSET, map(float, grade["offset"]))))
    body = drx.set_values(body, "Saturation", {drx.SATURATION: float(grade["sat"])})
    return drx.write_body(template, body)


def apply_grade(item, path: Path, lut: str | None = None, labels: tuple | None = NODE_LABELS) -> None:
    """Replace an item's grade with a grade file. `labels`, when given, are the node labels the
    file must produce; `lut` goes on the Look node (the file itself carries none)."""
    if not item.GetNodeGraph().ApplyGradeFromDRX(str(path), 0):
        raise GradeError(f"ApplyGradeFromDRX refused {path}")
    graph = item.GetNodeGraph()  # stale after applying
    if labels is not None:
        got = tuple(graph.GetNodeLabel(i) for i in range(1, graph.GetNumNodes() + 1))
        if got != tuple(labels):
            raise GradeError(f"{path} gave nodes {got}, expected {tuple(labels)}")
    if lut:
        if not graph.SetLUT(LOOK_NODE, lut) or graph.GetLUT(LOOK_NODE) != lut:
            raise GradeError(f"SetLUT refused {lut!r}")


def _timecode(timeline, frame: int) -> str:
    # assumes non-drop-frame timecode
    fps = round(float(timeline.GetSetting("timelineFrameRate")))
    s, f = divmod(frame, fps)
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}:{f:02d}"


def _enable_track(timeline, n: int) -> None:
    """Turn a track back on; a failure is a warning, so it cannot hide the real error."""
    try:
        ok = timeline.SetTrackEnable("video", n, True)
    except Exception:   # noqa: BLE001  (any scripting failure is reported the same way)
        ok = False
    if not ok:
        print(f"warning: could not turn video track {n} back on in timeline "
              f"'{_name(timeline)}'; turn it on in Resolve", file=sys.stderr)


def _name(timeline) -> str:
    try:
        return timeline.GetName()
    except Exception:   # noqa: BLE001
        return "?"


class _Shown:
    """Puts the playhead on the middle of an item on the colour page, with the tracks above
    it off when asked, and turns them back on afterwards."""

    def __init__(self, resolve, timeline, item, solo: bool):
        self.resolve, self.tl, self.item, self.solo = resolve, timeline, item, solo
        self.disabled = []

    def __enter__(self):
        try:
            if self.solo:
                track = self.item.GetTrackTypeAndIndex()[1]
                for n in range(track + 1, self.tl.GetTrackCount("video") + 1):
                    if self.tl.GetIsTrackEnabled("video", n):  # leave the user's disabled tracks alone
                        if not self.tl.SetTrackEnable("video", n, False):
                            raise GradeError(f"could not turn off video track {n} to solo a clip")
                        self.disabled.append(n)
            if not self.resolve.OpenPage("color"):
                raise GradeError("could not open the color page")
            tc = _timecode(self.tl, (self.item.GetStart() + self.item.GetEnd()) // 2)
            if not self.tl.SetCurrentTimecode(tc):
                raise GradeError(f"could not move the playhead to {tc}")
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        for n in self.disabled:
            _enable_track(self.tl, n)
        self.disabled = []
        return False


def _export_stable(project, out: Path, tries: int = 6) -> str:
    """Export the viewer's frame until two exports in a row are the same picture."""
    prev = None
    for _ in range(tries):
        out.unlink(missing_ok=True)  # a stale file must not pass the written-check
        project.ExportCurrentFrameAsStill(str(out))
        if not out.exists():
            raise GradeError(f"still was not written: {out}")
        digest = hashlib.sha1(out.read_bytes()).hexdigest()
        if digest == prev:
            break
        prev = digest
        time.sleep(SETTLE)
    return prev


def export_item_still(resolve, project, timeline, item, out: Path, solo: bool) -> Path:
    """A still of an item through the colour page. The viewer can lag behind the playhead, a
    track switch or a new grade, and then exports the picture it showed before; so this waits,
    exports until the picture stops changing, and tries again when the picture is one already
    exported for another clip."""
    ident = (item.GetTrackTypeAndIndex()[1], item.GetStart())
    with _Shown(resolve, timeline, item, solo):
        time.sleep(SETTLE)
        digest = _export_stable(project, out)
        for _ in range(2):
            if _seen.get(digest, ident) == ident:
                break
            time.sleep(4 * SETTLE)
            digest = _export_stable(project, out)
    _seen[digest] = ident
    return out


def export_grade(resolve, project, timeline, item, out_dir: Path, name: str) -> Path:
    """An item's grade as a .drx file: grab a gallery still of it, export the still (Resolve
    writes the grade next to the picture) and delete the still from the gallery again."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob(f"{name}_*"):
        old.unlink()
    album = project.GetGallery().GetCurrentStillAlbum()
    if album is None:
        raise GradeError("no still album in the gallery to export a grade through")
    with _Shown(resolve, timeline, item, True):   # the grabbed clip is the one showing
        time.sleep(2 * SETTLE)
        still = timeline.GrabStill()
        if not still:
            raise GradeError("GrabStill returned nothing")
        try:
            time.sleep(SETTLE)
            album.ExportStills([still], str(out_dir), name, "png")
        finally:
            album.DeleteStills([still])
    files = sorted(out_dir.glob(f"{name}_*.drx"))
    if not files:
        raise GradeError(f"the grade of {item.GetName()} was not exported")
    for picture in out_dir.glob(f"{name}_*.png"):
        picture.unlink()
    return files[0]


def fingerprint(item, tmp: Path, resolve) -> str:
    f = tmp / "fingerprint.cube"
    f.unlink(missing_ok=True)
    if not item.ExportLUT(resolve.EXPORT_LUT_17PTCUBE, str(f)) or not f.exists():
        raise GradeError("ExportLUT did not write a file")
    return hashlib.sha1(f.read_bytes()).hexdigest()


Shape = tuple[tuple[str, str], ...]


def node_shape(graph) -> Shape | None:
    """(label, LUT) per node of an item's node graph; None when it cannot be read."""
    try:
        n = graph.GetNumNodes()
        return tuple((graph.GetNodeLabel(i) or "", graph.GetLUT(i) or "") for i in range(1, n + 1))
    except (AttributeError, TypeError):
        return None


def _plain(shape: Shape | None) -> bool:
    return shape == (("", ""),)


def _old_layout(shape: Shape | None) -> bool:
    return shape is not None and tuple(label for label, _ in shape) == OLD_LABELS


def untouched_fingerprints(items: list[tuple[Shape | None, str]]) -> set[str]:
    """The fingerprint of an ungraded item: the most common one among plain items (a single
    node, no label, no LUT), when at least two plain items share it and no other fingerprint is
    as common. Every ungraded clip exports the same LUT, so that majority is the default
    grade; a user's tweak on one plain item stays a minority. Empty otherwise, and then no
    item counts as untouched (the safe side: unknown grades are left alone)."""
    plain = Counter(fp for shape, fp in items if _plain(shape))
    top = plain.most_common(2)
    if not top or top[0][1] < 2 or (len(top) > 1 and top[1][1] == top[0][1]):
        return set()
    return {top[0][0]}


def hand_graded(key: str, fp: str, shape: Shape | None, ours: dict[str, dict],
                untouched: set[str]) -> bool:
    """Anything that is neither untouched nor exactly what this skill wrote.

    Untouched: a plain node graph with the untouched fingerprint. Ours: recorded for this item
    (`ours[key]` = {"fp", "shape"}) with the same fingerprint and the same node labels and
    LUTs. The user's own chain uses the template's labels, so labels alone say nothing; and
    the fingerprint (an exported LUT) cannot see windows or blur, so the layout is compared too.
    A recorded item that still has the three `RVS` nodes of this skill's first design is ours
    whatever its fingerprint: that fingerprint was taken in a colour-managed project and no
    longer matches once the project is switched.
    `key` is the plan key ("V<track>@<start>", start relative to the timeline start)."""
    if _plain(shape) and fp in untouched:
        return False
    rec = ours.get(key)
    if rec is None:
        return True
    if _old_layout(shape):
        return False
    return not (rec.get("fp") == fp and rec.get("shape") in (None, shape))
