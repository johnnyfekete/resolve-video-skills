#!/usr/bin/env python3
"""video-color: a warm house grade, one balance per camera setup, as a new Resolve version.

  python3 color.py prepare --workdir <folder>   # classify, probe, before-stills, decisions template

prepare changes nothing in Resolve: it opens the tracked timeline and the color page to export
stills, then puts the open timeline, the page and the playhead back.
Before-stills: .edit/color/stills/before/<name>.png and generated/color/before/<name>.jpg, where
<name> is the unit id or item key with "@" as "_" (graphics: "graphic-<key>").

Between prepare and apply the agent fills in .edit/color/decisions.json (night, reason,
reclassify, issues). Outputs: .edit/color/ (context.json, decisions.json, stills/before/) and
generated/color/before/.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from probe import color_format, role  # noqa: E402  (also puts video-framing on sys.path)

BRIDGE = Path(os.environ.get("RVS_BRIDGE", HERE.parent.parent / "resolve-bridge")) / "scripts"
sys.path.insert(0, str(BRIDGE))
try:
    import rvs  # noqa: E402
except ImportError:
    sys.exit(f"resolve-bridge not found at {BRIDGE}. Install it next to this skill or set RVS_BRIDGE.")

import color_decisions as cdec  # noqa: E402
from framing import item_frame, tc  # noqa: E402
from grade_resolve import GradeError, export_item_still, fingerprint, hand_graded  # noqa: E402
from measure import helper_path, probe_frames  # noqa: E402
from setups import group_setups, signature  # noqa: E402
from stats import measure_still  # noqa: E402
from timeline import hidden, item_key, on_camera  # noqa: E402

STEP = "color"
REVIEW_WIDTH = 960
FACE_W_PER_H = 0.8    # a face box is about 0.8 times as wide as it is tall (in pixels)
EYES_DOWN = 0.4       # the eyes sit about 40% down a brows-to-chin face box


class ColorError(Exception):
    """Expected failure with a message for the user; exit code 2."""


def _paths(workdir) -> tuple[Path, Path]:
    w = Path(workdir).resolve()
    return w / rvs.STATE_DIR / "color", w / "generated" / "color"


def say(*args) -> None:
    print(*args, flush=True)


# ---------------------------------------------------------------- classification (pure given probes)

def _video_items(plan: dict) -> list[dict]:
    """Enabled video items on a track, in timeline order. Disabled items are never graded."""
    return sorted((i for i in plan.get("items", []) if i.get("media") in ("video", "both")
                   and i.get("track") is not None and i.get("enabled", True) is not False),
                  key=lambda i: (i["start"], i["track"]))


def _where(it: dict, fps: float) -> str:
    return f"{it.get('clip') or it.get('path')} at {tc(it['start'] / fps)}"


def classify(plan: dict, workdir: Path, reclassify: dict) -> dict[str, tuple[dict, str, dict | None]]:
    """item_key -> (item, role, format) for every enabled video item. A `reclassify` entry wins
    over the probed role; an item without a source path is a graphic."""
    fps = float(plan["timeline"]["fps"])
    cam_keys = {item_key(i) for i in on_camera(plan)}
    out = {}
    for it in _video_items(plan):
        k = item_key(it)
        fmt = None
        if it.get("path"):
            if not Path(it["path"]).is_file():
                raise ColorError(f"source file not found for {_where(it, fps)}: {it['path']}")
            fmt = color_format(it["path"])
        r = role(it, fmt, cam_keys, workdir) if fmt is not None else "graphic"
        out[k] = (it, reclassify.get(k, r), fmt)
    return out


def _framing_setups(workdir: Path, cam: list[dict]) -> dict[str, list[str]] | None:
    """framing's setups restricted to `cam`, when framing's context lists every one of them
    unchanged (same clip, path and length); None otherwise."""
    p = Path(workdir) / rvs.STATE_DIR / "framing" / "context.json"
    try:
        ctx = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    items = ctx.get("items") or {}
    for it in cam:
        f = items.get(item_key(it))
        if not f or any(f.get(n) != it.get(n) for n in ("clip", "path", "track", "start", "end")):
            return None
    keys = {item_key(i) for i in cam}
    out = {}
    for sid, s in (ctx.get("setups") or {}).items():
        members = [k for k in s.get("items", []) if k in keys]
        if members:
            out[sid] = members
    if {k for m in out.values() for k in m} != keys:
        return None
    return out


def units(plan: dict, workdir: Path, reclassify: dict,
          classified: dict | None = None) -> dict[str, dict]:
    """uid -> {"items": [item keys], "role": "on_camera" | "broll"}.

    On-camera items group by camera setup (uid = setup id): framing's setups when its context
    matches the plan, else regrouped from source frames with framing's `group_setups`. Each b-roll
    item is its own unit (uid = item key). Graphics are not units.
    """
    classified = classified if classified is not None else classify(plan, workdir, reclassify)
    cam = [it for it, r, _ in classified.values() if r == "on_camera"]
    out: dict[str, dict] = {}
    if cam:
        setups = _framing_setups(workdir, cam)
        if setups is None:
            cdir, _ = _paths(workdir)
            setups = group_setups(cam, {item_key(i): signature(item_frame(cdir, plan, i)) for i in cam})
        for sid, keys in setups.items():
            out[sid] = {"items": keys, "role": "on_camera"}
    for k, (_, r, _) in classified.items():
        if r == "broll":
            out[k] = {"items": [k], "role": "broll"}
    return out


def face_box(det: dict, aspect: float = 16 / 9) -> list[float] | None:
    """A face as a normalised [left, top, right, bottom] box, top-left origin, clamped to 0..1.

    `det` is a face_probe detection (its "face" box is already top-left) or a summary with
    "eyes" and "face_h" only, from which a box is built (`aspect` = width / height of the image).
    """
    box = det.get("face")
    if not box:
        eyes, h = det.get("eyes"), det.get("face_h")
        if not eyes or not h:
            return None
        w = h * FACE_W_PER_H / aspect
        box = [eyes[0] - w / 2, eyes[1] - EYES_DOWN * h, eyes[0] + w / 2, eyes[1] + (1 - EYES_DOWN) * h]
    box = [min(max(float(v), 0.0), 1.0) for v in box]
    return box if box[2] > box[0] and box[3] > box[1] else None


def untouched_fingerprints(graded: list[tuple[object, str]]) -> set[str]:
    """The fingerprint of an ungraded item: the most common one among items whose node graph is a
    single node with no LUT and no label. Every ungraded clip exports the same LUT (spike), so the
    majority of plain one-node items is that grade; a user's tweak on one of them stays a minority.
    `graded` is (node graph, fingerprint) per item. Empty when no item qualifies."""
    plain = Counter()
    for graph, fp in graded:
        try:
            if graph is not None and graph.GetNumNodes() == 1 and not graph.GetLUT(1) \
                    and not graph.GetNodeLabel(1):
                plain[fp] += 1
        except (AttributeError, TypeError):
            continue
    return {plain.most_common(1)[0][0]} if plain else set()


def load_ours(path: Path) -> dict[str, str]:
    """item_key -> fingerprint of the grades this skill applied (`applied.json`, written by apply)."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    items = data.get("items", data) if isinstance(data, dict) else {}
    return {k: v for k, v in items.items() if isinstance(v, str)} if isinstance(items, dict) else {}


def _night_hints(unit_items: list[dict], fps: float, lines: list[str]) -> list[str]:
    out = []
    for it in unit_items:
        for line in cdec.night_hints(it["start"] / fps, it["end"] / fps, lines):
            if line not in out:
                out.append(line)
    return out


def _still_name(uid: str, graphic: bool = False) -> str:
    """File stem of a before-still: the unit id or item key with "@" as "_" ("A", "V2_100");
    graphics get a "graphic-" prefix ("graphic-V3_300")."""
    return ("graphic-" if graphic else "") + uid.replace("@", "_")


def _covered_at(video: list[dict], it: dict, frame: int) -> bool:
    """True when an enabled item on a higher track shows at `frame` instead of `it`."""
    return any(v["track"] > it["track"] and v["start"] <= frame < v["end"] for v in video)


# ---------------------------------------------------------------- I/O helpers

def review_copy(png: Path, jpg: Path) -> Path:
    """A JPEG copy of a still, REVIEW_WIDTH px wide, for the agent to look at."""
    jpg.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(png), "-vf", f"scale={REVIEW_WIDTH}:-2",
                        "-q:v", "3", str(jpg)], capture_output=True, text=True)
    if r.returncode != 0 or not jpg.exists():
        raise ColorError(f"ffmpeg could not write {jpg}:\n{r.stderr.strip()}")
    return jpg


def _session(workdir):
    s = rvs.Session(workdir)
    s._require_state()
    return s


def _status(s) -> None:
    """Status line, refuse a pending step, record hand edits as their own version first."""
    cur = s.state["current"]
    if cur.get("timeline") is None:
        raise ColorError("No timeline tracked yet. Run: rvs.py adopt --timeline '<name>'")
    print(f"current: v{cur['version']:02d} {cur['timeline']}")
    if s.state.get("pending"):
        p = s.state["pending"]
        raise ColorError(f"step '{p['step']}' on '{p['timeline']}' is still in progress. "
                         "Finish or abandon it first (rvs.py finish / rvs.py abandon).")
    changes = s.check()
    if changes:
        s.sync(f"hand edits before {STEP}")
        print(f"recorded {len(changes)} hand edits in Resolve before {STEP}")


def _resolve_items(timeline) -> dict[str, object]:
    """item_key -> Resolve TimelineItem for the timeline's video items."""
    t0 = timeline.GetStartFrame()
    out = {}
    for t in range(1, (timeline.GetTrackCount("video") or 0) + 1):
        for it in timeline.GetItemListInTrack("video", t) or []:
            out[f"V{t}@{it.GetStart() - t0}"] = it
    return out


class _Restore:
    """Opens the color page and the tracked timeline; puts the page, the open timeline and the
    playhead back afterwards, also on error. Each restore is tried on its own."""

    def __init__(self, s, timeline):
        self.s, self.tl = s, timeline
        self.page = self.prev = self.tc = None

    def __enter__(self):
        self.page = self.s.resolve.GetCurrentPage()
        try:
            if not self.s.resolve.OpenPage("color"):   # grades and LUT exports live on the color page
                raise ColorError("could not open the color page")
            self.prev = self.s.project.GetCurrentTimeline()
            if self.prev is None or self.prev.GetName() != self.tl.GetName():
                if not self.s.project.SetCurrentTimeline(self.tl):
                    raise ColorError(f"could not open timeline '{self.tl.GetName()}'")
            self.tc = self.tl.GetCurrentTimecode()
        except BaseException:
            self.__exit__()
            raise
        return self

    def _try(self, what: str, fn) -> None:
        try:
            fn()
        except Exception as e:   # a failed restore must not hide the others or the real error
            print(f"warning: could not restore {what}: {e}", file=sys.stderr)

    def __exit__(self, *exc):
        if self.tc:
            self._try("the playhead", lambda: self.tl.SetCurrentTimecode(self.tc))
        if self.prev is not None and self.prev.GetName() != self.tl.GetName():
            self._try("the open timeline", lambda: self.s.project.SetCurrentTimeline(self.prev))
        if self.page:
            self._try("the page", lambda: self.s.resolve.OpenPage(self.page))
        return False


# ---------------------------------------------------------------- prepare

def _line(uid: str, u: dict, measured: dict) -> str:
    n = len(u["items"])
    parts = [f"{uid:<8}", f"{u['role']:<9}", f"{n} item{'s' if n != 1 else ''}"]
    face = measured.get("face")
    if face:
        parts.append(f"face Y' {face['luma']:.0f}")
    elif u["role"] == "on_camera":
        parts.append("no face")
    else:
        parts.append(f"frame Y' {measured['frame']['luma']:.0f}")
    parts.append(f"clip {measured['frame']['clip_pct']:.1f}%")
    if u.get("hints"):
        parts.append("night hint")
    return "  ".join(parts)


def prepare(opt) -> int:
    workdir = Path(opt.workdir).resolve()
    s = _session(workdir)
    _status(s)
    plan = s.load_plan()
    cdir, gdir = _paths(workdir)
    cdir.mkdir(parents=True, exist_ok=True)
    dpath = cdir / "decisions.json"
    try:
        old = cdec.load(dpath) if dpath.exists() else None
    except ValueError as e:
        raise ColorError(f"{dpath}: {e}")
    fps = float(plan["timeline"]["fps"])
    aspect = float(plan["timeline"]["width"]) / float(plan["timeline"]["height"])

    classified = classify(plan, workdir, (old or {}).get("reclassify", {}))
    us = units(plan, workdir, {}, classified=classified)
    by_key = {k: it for k, (it, _, _) in classified.items()}
    video = _video_items(plan)
    hidden_keys = hidden(plan, [it for it, _, _ in classified.values()])
    tpath = workdir / rvs.STATE_DIR / "framing" / "transcript.md"
    lines = tpath.read_text().splitlines() if tpath.exists() else []
    for u in us.values():
        u["hints"] = _night_hints([by_key[k] for k in u["items"]], fps, lines)
    say(f"{len(classified)} video items, {len(us)} units "
        f"({sum(u['role'] == 'on_camera' for u in us.values())} setups); exporting before-stills...")

    timeline = s.current_timeline()
    r_items = _resolve_items(timeline)
    missing = [k for k in classified if k not in r_items]
    if missing:
        raise ColorError("the Resolve timeline does not match the recorded plan (missing "
                         + ", ".join(_where(by_key[k], fps) for k in missing) + "). Run rvs.py status.")

    stills_dir, before_dir = cdir / "stills" / "before", gdir / "before"
    for d in (stills_dir, before_dir):   # units can vanish between runs: no stale stills
        shutil.rmtree(d, ignore_errors=True)
    stills_dir.mkdir(parents=True, exist_ok=True)
    tmp = cdir / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    ctx_units, measured, graphic_stills = {}, {}, {}
    def _needs_solo(key: str, it: dict) -> bool:
        return key in hidden_keys or _covered_at(video, it, (it["start"] + it["end"]) // 2)

    with _Restore(s, timeline):
        fps_of = {k: fingerprint(r_items[k], tmp, s.resolve) for k in classified}
        untouched = untouched_fingerprints([(r_items[k].GetNodeGraph(), fp) for k, fp in fps_of.items()])
        ours = load_ours(cdir / "applied.json")
        hand = {k for k, fp in fps_of.items() if hand_graded(k, fp, ours, untouched)}
        for uid, u in us.items():
            members = [by_key[k] for k in u["items"]]
            ref = max(members, key=lambda i: i["end"] - i["start"])   # first of the longest
            key = item_key(ref)
            solo = _needs_solo(key, ref)
            png = export_item_still(s.resolve, s.project, timeline, r_items[key],
                                    stills_dir / f"{_still_name(uid)}.png", solo=solo)
            ctx_units[uid] = {"role": u["role"], "items": u["items"], "still_item": key,
                              "solo": solo, "png": str(png), "hints": u["hints"]}
        # Graphics (screens) are never graded; their before-stills let apply check that the
        # project-wide changes left them alone.
        for k, (it, r, _) in classified.items():
            if r == "graphic":
                solo = _needs_solo(k, it)
                png = export_item_still(s.resolve, s.project, timeline, r_items[k],
                                        stills_dir / f"{_still_name(k, True)}.png", solo=solo)
                graphic_stills[k] = {"before_png": str(png), "solo": solo}
    for uid, cu in ctx_units.items():
        cu["still"] = str(review_copy(Path(cu["png"]), before_dir / f"{_still_name(uid)}.jpg"))
    for k, g in graphic_stills.items():
        g["before_still"] = str(review_copy(Path(g["before_png"]), before_dir / f"{_still_name(k, True)}.jpg"))
        g["before"] = measure_still(Path(g["before_png"]), None)
    cam_units = [uid for uid, cu in ctx_units.items() if cu["role"] == "on_camera"]
    faces = {}
    if cam_units:
        dets = probe_frames(helper_path(cdir), [Path(ctx_units[uid]["png"]) for uid in cam_units])
        faces = {uid: face_box(det or {}, aspect) for uid, det in zip(cam_units, dets)}
    for uid, cu in ctx_units.items():
        cu["face"] = faces.get(uid)
        measured[uid] = measure_still(Path(cu["png"]), cu["face"])
        cu["before"] = measured[uid]

    unit_of = {k: uid for uid, u in us.items() for k in u["items"]}
    still_face = {cu["still_item"]: cu["face"] for cu in ctx_units.values()}
    items = {}
    for k, (it, r, fmt) in classified.items():
        items[k] = {"clip": it.get("clip"), "path": it.get("path"), "track": it["track"],
                    "start": it["start"], "end": it["end"],
                    "timecode": f"{tc(it['start'] / fps)}-{tc(it['end'] / fps)}",
                    "role": r, "format": fmt, "unit": unit_of.get(k), "hidden": k in hidden_keys,
                    "fingerprint": fps_of[k], "hand_graded": k in hand, "face": still_face.get(k)}
        items[k].update(graphic_stills.get(k, {}))
    context = {"timeline": {**plan["timeline"], "version": s.state["current"]["version"]},
               "untouched": sorted(untouched), "units": ctx_units, "items": items}
    (cdir / "context.json").write_text(json.dumps(context, indent=1, ensure_ascii=False))

    data = cdec.merge(old, us) if old else cdec.template(us)
    cdec.save(dpath, data)

    graphics = sum(1 for _, r, _ in classified.values() if r == "graphic")
    print(f"{len(us)} units, {graphics} graphics (not graded), "
          f"{len(hand & set(unit_of))} hand-graded items (left alone).")
    for uid, u in us.items():
        print("  " + _line(uid, u, measured[uid]))
    print(f"context:   {cdir / 'context.json'}")
    print(f"stills:    {before_dir}")
    print(f"decisions: {dpath}")
    print("Look at each still. In decisions.json set night (true only for scenes meant to feel like "
          "evening or night) and reason per unit, reclassify screens as graphic, add issues "
          "{text, where}. Then run apply.")
    return 0


# ---------------------------------------------------------------- CLI

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--workdir", default=os.environ.get("RVS_WORKDIR", "."))
    opt = ap.parse_args(argv)
    try:
        return {"prepare": prepare}[opt.cmd](opt)
    except (ColorError, GradeError, rvs.RvsError, RuntimeError, subprocess.CalledProcessError,
            OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
