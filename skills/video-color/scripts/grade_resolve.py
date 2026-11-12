"""Thin layer over the Resolve grading calls video-color uses (see references/resolve-notes.md)."""
import hashlib
import shutil
import sys
from collections import Counter
from pathlib import Path

NODE_LABELS = ("RVS Balance", "RVS Look", "RVS Vignette")
LUT_ROOT = Path("/Library/Application Support/Blackmagic Design/DaVinci Resolve/LUT")
LUT_SUBDIR = "resolve-video-skills"
IDENTITY = {"slope": [1, 1, 1], "offset": [0, 0, 0], "power": [1, 1, 1], "sat": 1}


class GradeError(RuntimeError):
    pass


def _join(values) -> str:
    return " ".join(str(v) for v in values)


def _cdl_call(node: int, cdl: dict) -> dict:
    return {"NodeIndex": str(node), "Slope": _join(cdl["slope"]), "Offset": _join(cdl["offset"]),
            "Power": _join(cdl["power"]), "Saturation": str(cdl["sat"])}


def _set_cdl(item, node: int, cdl: dict) -> None:
    if not item.SetCDL(_cdl_call(node, cdl)):
        raise GradeError(f"SetCDL refused node {node}")


def ensure_tone_mapping(project) -> tuple[str, str] | None:
    """Make sure the output DRT is not off (HDR would hard-clip). Returns (old, new) on change."""
    old = project.GetSetting("outputDRT") or ""
    if old not in ("None", ""):
        return None
    if not project.SetSetting("outputDRT", "DaVinci"):
        raise GradeError("could not set outputDRT to DaVinci")
    return old, "DaVinci"


def install_lut(project, lut_path: Path, lut_root: Path = LUT_ROOT) -> str:
    """Copy a .cube into Resolve's LUT folder as `<stem>-<sha1[:8]>.cube` and return the path
    relative to the LUT folder. The name follows the content, so an installed LUT is never
    overwritten: grades of other videos or projects that use an older version keep it."""
    data = Path(lut_path).read_bytes()
    name = f"{Path(lut_path).stem}-{hashlib.sha1(data).hexdigest()[:8]}.cube"
    dest_dir = lut_root / LUT_SUBDIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / name
    if not dest.exists():
        tmp = dest.with_name(dest.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(dest)
    project.RefreshLUTList()
    return f"{LUT_SUBDIR}/{name}"


def input_space_wrong(current: str | None, wanted: str, project_space: str | None) -> bool:
    """True when a clip's "Input Color Space" does not read it as `wanted`. "Project" (an
    untouched clip) means the project's colorSpaceInput."""
    effective = project_space if current == "Project" else current
    return effective != wanted


def fix_input_space(media_item, wanted: str, project_space: str | None) -> tuple[str, str] | None:
    """Set a clip's input colour space when it is not already read as `wanted`. Returns
    (old, new) on a change; None (nothing written) when it already matches, including an
    untouched clip ("Project") in a project whose input space is `wanted`."""
    old = media_item.GetClipProperty("Input Color Space")
    if not input_space_wrong(old, wanted, project_space):
        return None
    if not media_item.SetClipProperty("Input Color Space", wanted):
        raise GradeError(f"could not set Input Color Space to {wanted!r}")
    return old, wanted


def grade_item(item, template: Path, look_cdl: dict, lut_rel: str | None = None) -> None:
    if not item.GetNodeGraph().ApplyGradeFromDRX(str(template), 0):
        raise GradeError(f"ApplyGradeFromDRX refused {template}")
    graph = item.GetNodeGraph()  # stale after applying
    count = graph.GetNumNodes()
    labels = tuple(graph.GetNodeLabel(i) for i in range(1, count + 1))
    if count != len(NODE_LABELS) or labels != NODE_LABELS:
        raise GradeError(f"template gave nodes {labels}, expected {NODE_LABELS}")
    _set_cdl(item, 1, IDENTITY)
    _set_cdl(item, 2, look_cdl)
    if lut_rel and not graph.SetLUT(2, lut_rel):
        raise GradeError(f"SetLUT refused {lut_rel!r}")


def set_balance(item, cdl: dict) -> None:
    _set_cdl(item, 1, cdl)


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


def export_item_still(resolve, project, timeline, item, out: Path, solo: bool) -> Path:
    track = item.GetTrackTypeAndIndex()[1]
    disabled = []
    out.unlink(missing_ok=True)  # a stale file must not pass the written-check
    try:
        if solo:
            for n in range(track + 1, timeline.GetTrackCount("video") + 1):
                if timeline.GetIsTrackEnabled("video", n):  # leave the user's disabled tracks alone
                    if not timeline.SetTrackEnable("video", n, False):
                        raise GradeError(f"could not turn off video track {n} to solo a still")
                    disabled.append(n)
        if not resolve.OpenPage("color"):
            raise GradeError("could not open the color page")
        tc = _timecode(timeline, (item.GetStart() + item.GetEnd()) // 2)
        if not timeline.SetCurrentTimecode(tc):
            raise GradeError(f"could not move the playhead to {tc}")
        project.ExportCurrentFrameAsStill(str(out))
    finally:
        for n in disabled:
            _enable_track(timeline, n)
    if not out.exists():
        raise GradeError(f"still was not written: {out}")
    return out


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


def _ours_layout(shape: Shape | None) -> bool:
    return shape is not None and tuple(label for label, _ in shape) == NODE_LABELS


def untouched_fingerprints(items: list[tuple[Shape | None, str]]) -> set[str]:
    """The fingerprint of an ungraded item: the most common one among plain items (a single
    node, no label, no LUT), when at least two plain items share it and no other fingerprint is
    as common. Every ungraded clip exports the same LUT (spike), so that majority is the
    default grade; a user's tweak on one plain item stays a minority. Empty otherwise, and then
    no item counts as untouched (the safe side: unknown grades are left alone)."""
    plain = Counter(fp for shape, fp in items if _plain(shape))
    top = plain.most_common(2)
    if not top or top[0][1] < 2 or (len(top) > 1 and top[1][1] == top[0][1]):
        return set()
    return {top[0][0]}


def hand_graded(key: str, fp: str, shape: Shape | None, ours: dict[str, str],
                untouched: set[str]) -> bool:
    """Anything that is neither untouched nor exactly what this skill wrote.

    Untouched: a plain node graph with the untouched fingerprint. Ours: exactly the three
    RVS-labelled nodes with the fingerprint recorded for this item. The fingerprint (an
    exported LUT) cannot see windows or blur, so the node layout is checked as well.
    `key` is the plan key ("V<track>@<start>", start relative to the timeline start)."""
    if _plain(shape) and fp in untouched:
        return False
    if _ours_layout(shape) and ours.get(key) == fp:
        return False
    return True
