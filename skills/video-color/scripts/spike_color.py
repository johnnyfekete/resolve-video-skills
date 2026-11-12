#!/usr/bin/env python3
"""Spike: verifies the Resolve grading calls video-color relies on.

Runs only in a scratch project named `rvs-color-spike` whose timeline `spike`
holds, on V1: an HDR (HLG) talking head, a second HLG talking head and an SDR
screen recording. Never run it in a real edit. Usage:

    python3 spike_color.py <check> [--out DIR]

Checks: template, cdl, tonemap, inputspace, stills, fingerprint, keyframes, fork.
Each prints PASS/FAIL lines; results are written up in references/resolve-notes.md.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
BRIDGE = Path(os.environ.get("RVS_BRIDGE", HERE.parent.parent / "resolve-bridge")) / "scripts"
sys.path.insert(0, str(BRIDGE))
import rvs  # noqa: E402

TEMPLATE = HERE.parent / "assets" / "nodes_template.drx"
LABELS = ("RVS Balance", "RVS Look", "RVS Vignette")


def say(ok: bool, what: str, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {what}{('  ' + detail) if detail else ''}", flush=True)


def connect():
    r = rvs.connect()
    r = r[0] if isinstance(r, tuple) else r
    p = r.GetProjectManager().GetCurrentProject()
    if p.GetName() != "rvs-color-spike":
        sys.exit("refusing: the current project is not rvs-color-spike")
    return r, p, p.GetCurrentTimeline()


def tc(tl, frame: int) -> str:
    fps = round(float(tl.GetSetting("timelineFrameRate")))
    s, f = divmod(frame, fps)
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}:{f:02d}"


def still(r, p, tl, item, out: Path) -> Path:
    r.OpenPage("color")
    tl.SetCurrentTimecode(tc(tl, (item.GetStart() + item.GetEnd()) // 2))
    p.ExportCurrentFrameAsStill(str(out))
    return out


def ystats(png: Path) -> tuple[float, float]:
    """Mean Y' (0-255) and % of pixels with any channel >= 250."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(png), "-vf", "scale=192:108,format=rgb24",
                          "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    px = [raw[i:i + 3] for i in range(0, len(raw), 3)]
    y = sum(0.2126 * a + 0.7152 * b + 0.0722 * c for a, b, c in px) / len(px)
    clip = 100 * sum(1 for a, b, c in px if max(a, b, c) >= 250) / len(px)
    return round(y, 1), round(clip, 2)


def check_template(r, p, tl, out):
    it = tl.GetItemListInTrack("video", 1)[1]
    g = it.GetNodeGraph()
    ok = g.ApplyGradeFromDRX(str(TEMPLATE), 0)
    g = it.GetNodeGraph()  # the graph object is stale after ApplyGradeFromDRX
    labels = tuple(g.GetNodeLabel(i) for i in range(1, g.GetNumNodes() + 1))
    say(bool(ok) and labels == LABELS, "ApplyGradeFromDRX template", f"nodes={g.GetNumNodes()} labels={labels}")


def check_cdl(r, p, tl, out):
    it = tl.GetItemListInTrack("video", 1)[1]
    before = ystats(still(r, p, tl, it, out / "cdl_before.png"))
    ok = it.SetCDL({"NodeIndex": "2", "Slope": "0.8 0.8 0.8", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "1"})
    after = ystats(still(r, p, tl, it, out / "cdl_after.png"))
    say(bool(ok) and after[0] < before[0] - 5, "SetCDL node 2 darkens", f"{before} -> {after}")
    it.SetCDL({"NodeIndex": "2", "Slope": "1 1 1", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "1"})


def check_tonemap(r, p, tl, out):
    it = tl.GetItemListInTrack("video", 1)[0]
    old = p.GetSetting("colorSpaceOutputToneMapping")
    p.SetSetting("colorSpaceOutputToneMapping", "None")
    before = ystats(still(r, p, tl, it, out / "tm_none.png"))
    ok = p.SetSetting("colorSpaceOutputToneMapping", "DaVinci")
    p.SetSetting("colorSpaceOutputToneLuminanceMax", "100")
    after = ystats(still(r, p, tl, it, out / "tm_davinci.png"))
    say(bool(ok) and after[1] < before[1], "tone mapping DaVinci reduces clipping",
        f"None {before} -> DaVinci {after} (was {old!r}, now {p.GetSetting('colorSpaceOutputToneMapping')!r})")


def check_inputspace(r, p, tl, out):
    it = tl.GetItemListInTrack("video", 1)[2]
    mpi = it.GetMediaPoolItem()
    before = ystats(still(r, p, tl, it, out / "in_before.png"))
    old = mpi.GetClipProperty("Input Color Space")
    ok = mpi.SetClipProperty("Input Color Space", "Rec.709 Gamma 2.4")
    after = ystats(still(r, p, tl, it, out / "in_after.png"))
    say(bool(ok), "SetClipProperty Input Color Space", f"{old!r} -> {mpi.GetClipProperty('Input Color Space')!r}; Y'/clip {before} -> {after}")


def check_stills(r, p, tl, out):
    it = tl.GetItemListInTrack("video", 1)[0]
    t = time.time()
    for n in range(3):
        still(r, p, tl, it, out / f"t{n}.png")
    say(True, "still export time", f"{(time.time() - t) / 3:.2f} s per still")
    n = tl.GetTrackCount("video")
    if n >= 2:
        tl.SetTrackEnable("video", 2, False)
        solo = ystats(still(r, p, tl, it, out / "solo.png"))
        tl.SetTrackEnable("video", 2, True)
        top = ystats(still(r, p, tl, it, out / "top.png"))
        say(solo != top, "disabling V2 shows V1's own picture", f"solo {solo} vs with V2 {top}")


def lut_hash(r, item, tmp: Path) -> str:
    f = tmp / f"{item.GetUniqueId()}.cube"
    item.ExportLUT(r.EXPORT_LUT_17PTCUBE, str(f))
    return hashlib.sha1(f.read_bytes()).hexdigest()[:12]


def check_fingerprint(r, p, tl, out):
    items = tl.GetItemListInTrack("video", 1)
    hs = [lut_hash(r, it, out) for it in items]
    print("hashes per V1 item:", list(zip([i.GetName() for i in items], hs)))
    it = items[-1]
    h0 = lut_hash(r, it, out)
    it.SetCDL({"NodeIndex": "1", "Slope": "1.01 1 1", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "1"})
    h1 = lut_hash(r, it, out)
    it.SetCDL({"NodeIndex": "1", "Slope": "1 1 1", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "1"})
    h2 = lut_hash(r, it, out)
    say(h0 != h1, "ExportLUT hash changes with a grade change", f"{h0} -> {h1} -> back {h2}")


def check_keyframes(r, p, tl, out):
    kf = rvs.timeline_keyframes(tl, r)
    say(bool(kf), "keyframes present before grading", str(kf)[:200])
    for it in tl.GetItemListInTrack("video", 1):
        it.GetNodeGraph().ApplyGradeFromDRX(str(TEMPLATE), 0)
        it.SetCDL({"NodeIndex": "1", "Slope": "0.9 0.9 0.9", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "1"})
    kf2 = rvs.timeline_keyframes(tl, r)
    say(kf == kf2, "keyframes survive template + SetCDL", str(kf2)[:200])


def check_fork(r, p, tl, out):
    it = tl.GetItemListInTrack("video", 1)[0]
    h_orig = lut_hash(r, it, out)
    dup = tl.DuplicateTimeline("spike_fork")
    p.SetCurrentTimeline(dup)
    d = dup.GetItemListInTrack("video", 1)[0]
    d.SetCDL({"NodeIndex": "1", "Slope": "0.7 0.7 0.7", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "1"})
    p.SetCurrentTimeline(tl)
    say(lut_hash(r, it, out) == h_orig, "grading a duplicate leaves the original untouched")


CHECKS = {n[6:]: f for n, f in globals().items() if n.startswith("check_")}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("check", choices=sorted(CHECKS))
    ap.add_argument("--out", default=tempfile.mkdtemp(prefix="rvs-color-spike-"))
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    r, p, tl = connect()
    CHECKS[a.check](r, p, tl, out)
    print("files in", out)


if __name__ == "__main__":
    main()
