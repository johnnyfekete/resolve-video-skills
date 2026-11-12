"""Thin layer over the Resolve grading calls video-color uses (see references/resolve-notes.md)."""
import hashlib
import shutil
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
    """Copy a .cube into Resolve's LUT folder and return the path relative to it."""
    dest_dir = lut_root / LUT_SUBDIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / lut_path.name
    if not (dest.exists() and dest.read_bytes() == lut_path.read_bytes()):
        shutil.copyfile(lut_path, dest)
    project.RefreshLUTList()
    return f"{LUT_SUBDIR}/{lut_path.name}"


def fix_input_space(media_item, wanted: str) -> tuple[str, str] | None:
    """Set a clip's input colour space. "Project" (untouched) counts as different."""
    old = media_item.GetClipProperty("Input Color Space")
    if old == wanted:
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


def export_item_still(resolve, project, timeline, item, out: Path, solo: bool) -> Path:
    track = item.GetTrackTypeAndIndex()[1]
    disabled = []
    out.unlink(missing_ok=True)  # a stale file must not pass the written-check
    try:
        if solo:
            for n in range(track + 1, timeline.GetTrackCount("video") + 1):
                if timeline.GetIsTrackEnabled("video", n):  # leave the user's disabled tracks alone
                    timeline.SetTrackEnable("video", n, False)
                    disabled.append(n)
        if not resolve.OpenPage("color"):
            raise GradeError("could not open the color page")
        tc = _timecode(timeline, (item.GetStart() + item.GetEnd()) // 2)
        if not timeline.SetCurrentTimecode(tc):
            raise GradeError(f"could not move the playhead to {tc}")
        project.ExportCurrentFrameAsStill(str(out))
    finally:
        for n in disabled:
            timeline.SetTrackEnable("video", n, True)
    if not out.exists():
        raise GradeError(f"still was not written: {out}")
    return out


def fingerprint(item, tmp: Path, resolve) -> str:
    f = tmp / "fingerprint.cube"
    f.unlink(missing_ok=True)
    if not item.ExportLUT(resolve.EXPORT_LUT_17PTCUBE, str(f)) or not f.exists():
        raise GradeError("ExportLUT did not write a file")
    return hashlib.sha1(f.read_bytes()).hexdigest()


def hand_graded(key: str, fp: str, ours: dict[str, str], untouched: set[str]) -> bool:
    """`key` is the plan key ("V<track>@<start>", start relative to the timeline start)."""
    return fp not in untouched and ours.get(key) != fp
