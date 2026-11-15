#!/usr/bin/env python3
"""video-color: the same node chain on every clip, one balance per camera setup, as a new
Resolve version.

  python3 color.py prepare --workdir <folder>   # classify, probe, before-stills, decisions template
  python3 color.py apply --workdir <folder> [--lut REL] [--night-lut REL]   # grade a new version
  python3 color.py check --workdir <folder>     # measure the current timeline, change nothing

prepare changes nothing in Resolve: it opens the tracked timeline and the color page to export
stills, then puts the open timeline, the page and the playhead back.
Before-stills: .edit/color/stills/before/<name>.png and generated/color/before/<name>.jpg, where
<name> is the unit id or item key with "@" as "_" (graphics: "graphic-<key>", hand-graded
items: "hand-<key>").

Between prepare and apply the agent fills in .edit/color/decisions.json (night, reason,
reclassify, input, issues). Outputs: .edit/color/ (context.json, decisions.json, stills/before/)
and generated/color/before/.

apply forks the current version (step "color"), makes sure the project is not colour managed,
and puts the node chain on every unit: the first node converts the clip from the format its
file was probed as into the log working space, Balance and Saturation are solved per unit from
measured stills, the Look node gets the configured LUT, the last node converts to Rec.709. A
unit that holds a hand-graded item gets an exact copy of that grade on its other items.
Hand-graded items and graphics are never written; stills before and after prove it. Outputs:
.edit/color/applied.json, .edit/color/drx/, generated/color/ (after/, sheet.jpg, REPORT.md).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from probe import INPUT_FORMATS, color_format, role  # noqa: E402  (also puts video-framing on sys.path)

BRIDGE = Path(os.environ.get("RVS_BRIDGE", HERE.parent.parent / "resolve-bridge")) / "scripts"
sys.path.insert(0, str(BRIDGE))
try:
    import rvs  # noqa: E402
except ImportError:
    sys.exit(f"resolve-bridge not found at {BRIDGE}. Install it next to this skill or set RVS_BRIDGE.")

import balance  # noqa: E402
import color_decisions as cdec  # noqa: E402
import look as looks  # noqa: E402
from framing import item_frame, tc  # noqa: E402
from grade_resolve import (LUT_ROOT, GradeError, apply_grade, ensure_unmanaged, export_grade,  # noqa: E402
                           export_item_still, fingerprint, grade_text, hand_graded, node_shape,
                           untouched_fingerprints)
from measure import helper_path, probe_frames  # noqa: E402
from setups import group_setups, signature  # noqa: E402
from sheet import contact_sheet  # noqa: E402
from stats import measure_still, pixels  # noqa: E402
from timeline import hidden, item_key, on_camera  # noqa: E402

STEP = "color"
REVIEW_WIDTH = 960
FACE_W_PER_H = 0.8    # a face box is about 0.8 times as wide as it is tall (in pixels)
EYES_DOWN = 0.4       # the eyes sit about 40% down a brows-to-chin face box
TEMPLATE = HERE.parent / "assets" / "nodes_template.drx"
SAME_PICTURE_MAX = 3      # largest 8-bit difference between two stills of an unchanged clip
NO_CAMERA = "no camera metadata; graded as on-camera footage"
NEUTRAL_GATE = 3          # neutral candidates: chroma up to 3x the look's neutral_chroma_max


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


def hand_graded_keys(r_items: dict, keys: list[str], tmp: Path, resolve, ours: dict[str, dict]
                     ) -> tuple[dict[str, str], dict, set[str], set[str]]:
    """(fingerprint per key, node shape per key, untouched fingerprints, hand-graded keys) for
    the graded roles' items `keys`. Graphics are never graded, so callers leave them out."""
    fps_of = {k: fingerprint(r_items[k], tmp, resolve) for k in keys}
    shapes = {k: node_shape(r_items[k].GetNodeGraph()) for k in keys}
    untouched = untouched_fingerprints([(shapes[k], fps_of[k]) for k in keys])
    hand = {k for k in keys if hand_graded(k, fps_of[k], shapes[k], ours, untouched)}
    return fps_of, shapes, untouched, hand


def no_camera_tags(it: dict, role_: str, reclassified: bool) -> bool:
    """An on-camera item whose file has no camera tags (probed, not reclassified by the agent)."""
    fmt = it.get("format")
    return role_ == "on_camera" and not reclassified and bool(fmt) and not fmt.get("camera")


def load_ours(path: Path) -> dict[str, dict]:
    """item_key -> {"fp": fingerprint, "shape": node labels and LUTs or None} of the grades this
    skill applied (`applied.json`, written by apply). Files of the first design hold no shapes."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    items = data.get("items", data) if isinstance(data, dict) else {}
    shapes = data.get("shapes", {}) if isinstance(data, dict) else {}
    if not isinstance(items, dict) or not isinstance(shapes, dict):
        return {}
    out = {}
    for k, fp in items.items():
        if isinstance(fp, str):
            shape = shapes.get(k)
            out[k] = {"fp": fp, "shape": tuple(tuple(n) for n in shape) if isinstance(shape, list) else None}
    return out


def item_input(key: str, items_ctx: dict, overrides: dict) -> str:
    """The input format name of an item: the agent's `input` decision, else what was probed."""
    return overrides.get(key) or (items_ctx[key].get("format") or {}).get("input") or "rec709"


def check_inputs(dec: dict, items_ctx: dict) -> None:
    for key, name in dec.get("input", {}).items():
        if name not in INPUT_FORMATS:
            raise ColorError(f"decisions.json input.{key}: {name!r} is not an input format. Known: "
                             + ", ".join(INPUT_FORMATS))


def _night_hints(unit_items: list[dict], fps: float, lines: list[str]) -> list[str]:
    out = []
    for it in unit_items:
        for line in cdec.night_hints(it["start"] / fps, it["end"] / fps, lines):
            if line not in out:
                out.append(line)
    return out


def _still_name(uid: str, graphic: bool = False, hand: bool = False) -> str:
    """File stem of a before-still: the unit id or item key with "@" as "_" ("A", "V2_100");
    graphics get a "graphic-" prefix ("graphic-V3_300"), hand-graded items "hand-"."""
    return ("graphic-" if graphic else "hand-" if hand else "") + uid.replace("@", "_")


def _covered_at(video: list[dict], it: dict, frame: int) -> bool:
    """True when an enabled item on a higher track shows at `frame` instead of `it`."""
    return any(v["track"] > it["track"] and v["start"] <= frame < v["end"] for v in video)


def _needs_solo(it: dict, is_hidden: bool, video: list[dict]) -> bool:
    """A still of `it` needs the tracks above it off: hidden, or covered at its middle frame."""
    return is_hidden or _covered_at(video, it, (it["start"] + it["end"]) // 2)


def same_picture(a: Path, b: Path) -> bool:
    """Two stills show the same picture (an unchanged clip exports the same pixels)."""
    pa, pb = pixels(a, None, (192, 108)), pixels(b, None, (192, 108))
    return max(abs(x - y) for p, q in zip(pa, pb) for x, y in zip(p, q)) <= SAME_PICTURE_MAX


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

    reclassify = (old or {}).get("reclassify", {})
    classified = classify(plan, workdir, reclassify)
    noted = set()
    for k, (it, r, fmt) in classified.items():
        if no_camera_tags({"format": fmt}, r, k in reclassify):
            print(f"warning: {_where(it, fps)} has no camera metadata; graded as on-camera footage. "
                  "If it is a screen recording or a render, reclassify it as graphic.", file=sys.stderr)
        if r != "graphic" and fmt and fmt.get("input_note") and it["path"] not in noted:
            noted.add(it["path"])
            print(f"warning: {_where(it, fps)}: {fmt['input_note']}. If that is wrong, name its "
                  "format under \"input\" in decisions.json.", file=sys.stderr)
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
    with _Restore(s, timeline):
        fps_of, _, untouched, hand = hand_graded_keys(
            r_items, [k for k, (_, r, _) in classified.items() if r != "graphic"], tmp, s.resolve,
            load_ours(cdir / "applied.json"))
        for uid, u in us.items():
            # the unit's still shows a clip this skill grades, when it has one
            members = [by_key[k] for k in u["items"] if k not in hand] or [by_key[k] for k in u["items"]]
            ref = max(members, key=lambda i: i["end"] - i["start"])   # first of the longest
            key = item_key(ref)
            solo = _needs_solo(ref, key in hidden_keys, video)
            png = export_item_still(s.resolve, s.project, timeline, r_items[key],
                                    stills_dir / f"{_still_name(uid)}.png", solo=solo)
            ctx_units[uid] = {"role": u["role"], "items": u["items"], "still_item": key,
                              "solo": solo, "png": str(png), "hints": u["hints"]}
        # Graphics (screens) are never graded; their before-stills let apply check that the
        # project-wide changes left them alone.
        for k, (it, r, _) in classified.items():
            if r == "graphic":
                solo = _needs_solo(it, k in hidden_keys, video)
                png = export_item_still(s.resolve, s.project, timeline, r_items[k],
                                        stills_dir / f"{_still_name(k, True)}.png", solo=solo)
                graphic_stills[k] = {"before_png": str(png), "solo": solo}
        # Hand-graded items are never written; their before-stills let apply prove it.
        for k in sorted(hand):
            solo = _needs_solo(by_key[k], k in hidden_keys, video)
            png = export_item_still(s.resolve, s.project, timeline, r_items[k],
                                    stills_dir / f"{_still_name(k, hand=True)}.png", solo=solo)
            graphic_stills[k] = {"before_png": str(png), "solo": solo}
    for uid, cu in ctx_units.items():
        cu["still"] = str(review_copy(Path(cu["png"]), before_dir / f"{_still_name(uid)}.jpg"))
    for k, g in graphic_stills.items():
        g["before_still"] = str(review_copy(Path(g["before_png"]), before_dir / (Path(g["before_png"]).stem + ".jpg")))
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
                    "fingerprint": fps_of.get(k), "hand_graded": k in hand, "face": still_face.get(k)}
        items[k].update(graphic_stills.get(k, {}))
    context = {"timeline": {**plan["timeline"], "version": s.state["current"]["version"]},
               "untouched": sorted(untouched), "units": ctx_units, "items": items}
    (cdir / "context.json").write_text(json.dumps(context, indent=1, ensure_ascii=False))

    data = cdec.merge(old, us) if old else cdec.template(us)
    cdec.save(dpath, data)

    graphics = sum(1 for _, r, _ in classified.values() if r == "graphic")
    print(f"{len(us)} units, {graphics} graphics (not graded), "
          f"{len(hand)} hand-graded items (left alone).")
    for uid, u in us.items():
        print("  " + _line(uid, u, measured[uid]))
    print(f"context:   {cdir / 'context.json'}")
    print(f"stills:    {before_dir}")
    print(f"decisions: {dpath}")
    print("Look at each still. In decisions.json set night (true only for scenes meant to feel like "
          "evening or night) and reason per unit, reclassify screens as graphic, name a wrong "
          "input format under input, add issues {text, where}. Then run apply.")
    return 0


# ---------------------------------------------------------------- apply and check

def _load_inputs(cdir: Path, plan: dict) -> tuple[dict, dict]:
    """(context, decisions) written by prepare. Refused when the timeline, the units or a
    reclassify changed since prepare: the stills and units would not match."""
    cpath, dpath = cdir / "context.json", cdir / "decisions.json"
    if not cpath.exists() or not dpath.exists():
        raise ColorError("no colour context yet. Run: color.py prepare")
    try:
        dec = cdec.load(dpath)
    except ValueError as e:
        raise ColorError(f"{dpath}: {e}")
    ctx = json.loads(cpath.read_text())
    cur = {item_key(i): i for i in _video_items(plan)}
    items = ctx.get("items", {})
    why = None
    if set(cur) != set(items) or any(cur[k].get(f) != items[k].get(f) for k in cur
                                     for f in ("clip", "path", "track", "start", "end")):
        why = "the timeline changed"
    elif ({u: sorted(v["items"]) for u, v in dec["units"].items()}
          != {u: sorted(v["items"]) for u, v in ctx.get("units", {}).items()}):
        why = "the units in decisions.json differ from the context"
    elif any(items[k]["role"] != r for k, r in dec["reclassify"].items() if k in items):
        why = "reclassify in decisions.json changed"
    if why:
        raise ColorError(f"{why} since prepare. Run: color.py prepare (decisions are kept), then apply.")
    check_inputs(dec, items)
    return ctx, dec


class _Stills:
    """Exports and measures stills of one timeline's items; faces are re-probed on each still."""

    def __init__(self, s, timeline, r_items: dict, cdir: Path, sub: str, aspect: float, targets: dict):
        self.s, self.tl, self.r_items, self.cdir, self.aspect = s, timeline, r_items, cdir, aspect
        self.gate = NEUTRAL_GATE * float(targets["neutral_chroma_max"])
        self.dir = cdir / "stills" / sub
        shutil.rmtree(self.dir, ignore_errors=True)
        self.helper = None

    def take(self, key: str, name: str, solo: bool, face: bool) -> tuple[Path, dict]:
        out = self.dir / f"{name}.png"
        out.parent.mkdir(parents=True, exist_ok=True)
        png = export_item_still(self.s.resolve, self.s.project, self.tl, self.r_items[key], out, solo=solo)
        box = None
        if face:
            if self.helper is None:
                self.helper = helper_path(self.cdir)
            det = probe_frames(self.helper, [png])[0]
            box = face_box(det or {}, self.aspect)
        return png, measure_still(png, box, self.gate)


def _measure_unit(st: _Stills, uid: str, ref: str, keys: list[str], solo: dict, face: bool,
                  kind: str, targets: dict, against: dict | None = None
                  ) -> tuple[Path, dict, list[str], dict]:
    """(reference still, its measurement, flags, {item key: drift flags}) for a unit as it is.
    With `against` (the measurement of the hand-graded clip a unit was copied from) nothing is
    checked against the targets: the hand grade is the look, and every item is compared to it."""
    png, m = st.take(ref, _still_name(uid), solo[ref], face)
    flags = balance.checks(m, kind, targets) if against is None else []
    drift = {}
    if against is not None:
        d = balance.drift(against, m, targets)
        if d:
            drift[ref] = d
    for key in keys:
        if key != ref:
            _, mk = st.take(key, f"items/{_still_name(key)}", solo[key], face)
            d = balance.drift(against or m, mk, targets)
            if d:
                drift[key] = d
    return png, m, flags, drift


def _unit_setup(cu: dict, keys: list[str], by_key: dict, items_ctx: dict, video: list[dict]):
    """(reference item, {key: solo}) of a unit: the before-still's item, else its longest item."""
    ref = cu["still_item"] if cu["still_item"] in keys else \
        max(keys, key=lambda k: by_key[k]["end"] - by_key[k]["start"])
    solo = {k: _needs_solo(by_key[k], bool(items_ctx[k].get("hidden")), video) for k in keys}
    return ref, solo


def _kind(role: str, night: bool) -> str:
    return "night" if night else role


class _Grader:
    """Grades the units of the forked timeline (the color page is open)."""

    def __init__(self, s, fork, st: _Stills, plan: dict, ctx: dict, dec: dict, look: dict,
                 luts: dict, cdir: Path):
        self.s, self.fork, self.st, self.ctx, self.dec, self.look, self.luts = s, fork, st, ctx, dec, look, luts
        self.items_ctx = ctx["items"]
        self.video = _video_items(plan)
        self.by_key = {item_key(i): i for i in self.video}
        self.template = TEMPLATE.read_text()
        self.drx_dir = cdir / "drx"
        shutil.rmtree(self.drx_dir, ignore_errors=True)
        self.drx_dir.mkdir(parents=True, exist_ok=True)
        self.tmp = cdir / "tmp"

    def input_of(self, key: str) -> str:
        return item_input(key, self.items_ctx, self.dec["input"])

    def _file(self, uid: str, fmt: str, grade: dict) -> Path:
        path = self.drx_dir / f"{_still_name(uid)}-{fmt}.drx"
        path.write_text(grade_text(self.template, INPUT_FORMATS[fmt], grade))
        return path

    def solve(self, uid: str, cu: dict, keys: list[str], night: bool) -> dict:
        """The template chain on every item, Balance and Saturation solved on the reference."""
        r_items, face, kind = self.st.r_items, cu["role"] == "on_camera", _kind(cu["role"], night)
        lut = self.luts["night" if night else "day"]
        ref, solo = _unit_setup(cu, keys, self.by_key, self.items_ctx, self.video)

        def measure(grade):
            apply_grade(r_items[ref], self._file(uid, self.input_of(ref), grade), lut)
            return self.st.take(ref, _still_name(uid), solo[ref], face)[1]
        grade, _, _ = balance.solve(measure, kind, self.look)
        files = {fmt: self._file(uid, fmt, grade) for fmt in {self.input_of(k) for k in keys}}
        for key in keys:
            apply_grade(r_items[key], files[self.input_of(key)], lut)
        png, m, flags, drift = _measure_unit(self.st, uid, ref, keys, solo, face, kind,
                                             self.look["targets"])
        return {"uid": uid, "mode": "solved", "role": cu["role"], "kind": kind, "night": night,
                "ref": ref, "keys": keys, "grade": grade, "lut": lut,
                "inputs": sorted(files), "before": cu.get("before"), "after": m, "flags": flags,
                "drift": drift, "png": png}

    def copy(self, uid: str, cu: dict, keys: list[str], source: str, night: bool) -> dict:
        """An exact copy of the hand grade of `source` on the unit's other items."""
        r_items, face = self.st.r_items, cu["role"] == "on_camera"
        path = export_grade(self.s.resolve, self.s.project, self.fork, r_items[source], self.drx_dir,
                            _still_name(source, hand=True))
        want = fingerprint(r_items[source], self.tmp, self.s.resolve)
        for key in keys:
            apply_grade(r_items[key], path, labels=None)
            if fingerprint(r_items[key], self.tmp, self.s.resolve) != want:
                raise GradeError(f"the copy of the hand grade on {self.by_key[key].get('clip')} does "
                                 "not match its source")
        ref, solo = _unit_setup(cu, keys, self.by_key, self.items_ctx, self.video)
        src_solo = _needs_solo(self.by_key[source], bool(self.items_ctx[source].get("hidden")), self.video)
        _, src_m = self.st.take(source, f"items/{_still_name(source, hand=True)}", src_solo, face)
        png, m, flags, drift = _measure_unit(self.st, uid, ref, keys, solo, face,
                                             _kind(cu["role"], night), self.look["targets"], against=src_m)
        return {"uid": uid, "mode": "copy", "source": source, "role": cu["role"],
                "kind": _kind(cu["role"], night), "night": night, "ref": ref, "keys": keys,
                "before": cu.get("before"), "after": m, "source_after": src_m, "flags": flags,
                "drift": drift, "png": png}


def _grade_fork(s, fork, plan: dict, ctx: dict, dec: dict, look: dict, luts: dict,
                cdir: Path, changes: list[str]) -> dict:
    """The grading part of apply on the forked timeline (the color page is open)."""
    targets = look["targets"]
    items_ctx = ctx["items"]
    by_key = {item_key(i): i for i in _video_items(plan)}
    aspect = float(plan["timeline"]["width"]) / float(plan["timeline"]["height"])
    r_items = _resolve_items(fork)
    missing = [key for key in items_ctx if key not in r_items]
    if missing:
        fps = float(plan["timeline"]["fps"])
        raise ColorError("the forked timeline does not match the recorded plan (missing "
                         + ", ".join(_where(by_key[key], fps) for key in missing) + ")")
    tmp = cdir / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    _, _, _, hand_set = hand_graded_keys(
        r_items, [key for key, it in items_ctx.items() if it["role"] != "graphic"], tmp, s.resolve,
        load_ours(cdir / "applied.json"))
    hand = [key for key in items_ctx if key in hand_set]

    settings = ensure_unmanaged(s.project)
    changes += [f"project setting {k}: {old or 'not set'} → {new}" for k, old, new in settings]

    st = _Stills(s, fork, r_items, cdir, "after", aspect, targets)
    grader = _Grader(s, fork, st, plan, ctx, dec, look, luts, cdir)
    units_out = []
    for uid, cu in ctx["units"].items():
        keys = [key for key in cu["items"] if key not in hand_set]
        if not keys:
            continue
        night = dec["units"][uid]["night"]
        reason = dec["units"][uid].get("reason", "")
        sources = [key for key in cu["items"] if key in hand_set]
        if sources:   # a hand grade spreads within its own camera setup
            source = max(sources, key=lambda k: by_key[k]["end"] - by_key[k]["start"])
            alike = [k for k in keys if grader.input_of(k) == grader.input_of(source)]
            if alike:
                u = grader.copy(uid, cu, alike, source, night)
                u.update(reason=reason, other_sources=[k for k in sources if k != source])
                units_out.append(u)
            keys = [k for k in keys if k not in alike]   # another file format: its own transform
        if keys:
            u = grader.solve(uid, cu, keys, night)
            u.update(reason=reason)
            units_out.append(u)

    # Graphics and hand-graded items are never written: their stills must not have moved.
    kept = {}
    for key, it in items_ctx.items():
        graphic = it["role"] == "graphic"
        if not (graphic or key in hand_set) or not it.get("before_png"):
            continue
        png, m = st.take(key, _still_name(key, graphic, not graphic), bool(it.get("solo")), False)
        kept[key] = {"png": png, "graphic": graphic, "before": it.get("before"), "after": m,
                     "changed": not same_picture(Path(it["before_png"]), png)}
    moved = [key for key, k in kept.items() if k["changed"] and not k["graphic"]]
    if moved and not settings:
        fps = float(plan["timeline"]["fps"])
        raise ColorError("hand-graded clips look different after grading, which must never happen: "
                         + ", ".join(_where(by_key[k], fps) for k in moved) + ". If you changed "
                         "their grade since prepare, run prepare again.")

    graded = [key for u in units_out for key in u["keys"]]
    applied = {key: fingerprint(r_items[key], tmp, s.resolve) for key in graded}
    shapes = {key: node_shape(r_items[key].GetNodeGraph()) for key in graded}
    no_camera = [key for key in graded
                 if no_camera_tags(items_ctx[key], items_ctx[key]["role"], key in dec["reclassify"])]
    guessed, seen = [], set()
    for key in graded:   # a guessed input format, once per source file
        fmt = items_ctx[key].get("format") or {}
        if fmt.get("input_note") and key not in dec["input"] and items_ctx[key]["path"] not in seen:
            seen.add(items_ctx[key]["path"])
            guessed.append((key, fmt["input_note"]))
    return {"hand": hand, "settings": settings, "kept": kept, "units": units_out, "applied": applied,
            "shapes": shapes, "luts": luts, "no_camera": no_camera, "guessed": guessed}


def _keyframe_changes(before: dict, after: dict, by_key: dict, fps: float) -> list[str]:
    """Items whose Inspector keyframes differ (keys are (track, start), as in plans)."""
    out = []
    for pos in sorted(set(before) | set(after)):
        if before.get(pos) != after.get(pos):
            key = f"V{pos[0]}@{pos[1]}"
            out.append(_where(by_key[key], fps) if key in by_key else key)
    return out


def _nums(m: dict | None) -> str:
    if not m:
        return "-"
    f, face = m["frame"], m.get("face")
    if face:
        skin = f"face Y' {face['luma']:.0f}, hue {face['hue']:.0f}°"
        if "chroma" in face:
            skin += f", colour {face['chroma']:.0f}"
    else:
        skin = "no face"
    return ", ".join([skin, f"frame Y' {f['luma']:.0f}", f"clip {f['clip_pct']:.1f}%"])


def _grade_line(u: dict) -> str:
    g = u["grade"]
    return (f"Balance offset {' '.join(f'{v:+.3f}' for v in g['offset'])}, saturation {g['sat']:.2f}; "
            f"input {', '.join(INPUT_FORMATS[n]['label'] for n in u['inputs'])}; "
            f"look LUT {u['lut'] or 'none'}")


def write_report(path: Path, res: dict, ctx: dict, look: dict, entry_name: str, fps: float,
                 plan: dict, sheet: Path | None) -> Path:
    by_key = {item_key(i): i for i in _video_items(plan)}

    def where(key):
        return _where(by_key[key], fps)
    luts = res["luts"]
    lines = [f"# Colour report: {entry_name}", "",
             f"Chain {look['name']} v{look['version']}: CST > · Balance · Contrast · Saturation · Look · < CST. "
             f"Look LUT: {luts['day'] or 'none (the Look node is empty)'}; night: {luts['night'] or 'none'}.", ""]
    if sheet:
        lines += [f"Review sheet: {sheet}", ""]
    for u in res["units"]:
        lines += [f"## {u['uid']} ({u['role']}{', night' if u['night'] else ''}"
                  f"{', copied from a hand grade' if u['mode'] == 'copy' else ''})", ""]
        if u["mode"] == "copy":
            lines += [f"- Exact copy of the hand grade of {where(u['source'])}",
                      f"- Items: {', '.join(where(k) for k in u['keys'])}; measured on {where(u['ref'])}",
                      f"- Before: {_nums(u['before'])}",
                      f"- After: {_nums(u['after'])}",
                      f"- The hand-graded clip: {_nums(u['source_after'])}"]
            lines += [f"- Another hand grade in this setup was not used: {where(k)}"
                      for k in u.get("other_sources", [])]
        else:
            lines += [f"- Decision: {'night' if u['night'] else 'day'}"
                      + (f" ({u['reason']})" if u.get("reason") else ""),
                      f"- Items: {', '.join(where(k) for k in u['keys'])}; measured on {where(u['ref'])}",
                      f"- Before: {_nums(u['before'])}",
                      f"- After: {_nums(u['after'])}",
                      f"- {_grade_line(u)}"]
        lines += [f"- Flag: {f}" for f in u["flags"]] or ["- Flags: none"]
        for key, fl in u["drift"].items():
            lines += [f"- Drift on {where(key)}: {f}" for f in fl]
        lines.append("")
    lines += ["## Hand-graded items left alone", ""]
    for k in res["hand"]:
        kept = res["kept"].get(k)
        state = "" if not kept else ("; CHANGED" if kept["changed"] else "; picture identical before and after")
        lines.append(f"- {where(k)}{state}")
    if not res["hand"]:
        lines.append("- none")
    lines += ["", "## Screens (not graded)", ""]
    screens = {k: v for k, v in res["kept"].items() if v["graphic"]}
    for key, sc in screens.items():
        lines.append(f"- {where(key)}: before {_nums(sc['before'])}; after {_nums(sc['after'])}"
                     + ("; CHANGED" if sc["changed"] else "; picture identical"))
    if not screens:
        lines.append("- none")
    lines += ["", "## Project-wide changes", ""]
    lines += [f"- {k}: {old or 'not set'} → {new}" for k, old, new in res["settings"]] or ["- none"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    return path


def _outputs(res: dict, ctx: dict, gdir: Path) -> Path | None:
    """After-stills (JPEG review copies) and the before | after sheet. A failed sheet is a warning."""
    after_dir = gdir / "after"
    shutil.rmtree(after_dir, ignore_errors=True)
    rows = []
    for u in res["units"]:
        name = _still_name(u["uid"]) + ("-solved" if u["mode"] == "solved" and
                                        any(o["uid"] == u["uid"] and o is not u for o in res["units"]) else "")
        jpg = review_copy(Path(u["png"]), after_dir / f"{name}.jpg")
        label = f"{u['uid']} {u['role']}{' night' if u['night'] else ''}" \
            + (" copy of hand grade" if u["mode"] == "copy" else "")
        rows.append((Path(ctx["units"][u["uid"]]["still"]), jpg, label))
    for key, k in res["kept"].items():
        jpg = review_copy(Path(k["png"]), after_dir / f"{_still_name(key, k['graphic'], not k['graphic'])}.jpg")
        label = ("screen " if k["graphic"] else "hand-graded ") + key + (" CHANGED" if k["changed"] else " unchanged")
        rows.append((Path(ctx["items"][key]["before_still"]), jpg, label))
    if not rows:
        return None
    try:
        return contact_sheet(rows, gdir / "sheet.jpg")
    except (RuntimeError, OSError) as e:
        print(f"warning: review sheet not written: {e}", file=sys.stderr)
        return None


def _summary(res: dict, look: dict) -> str:
    solved = [u for u in res["units"] if u["mode"] == "solved"]
    copies = [u for u in res["units"] if u["mode"] == "copy"]
    setups = sum(u["role"] == "on_camera" for u in solved)
    broll = sum(u["role"] == "broll" for u in solved)
    night = sum(u["night"] for u in solved)
    out = (f"{setups} setups, {broll} b-roll graded ({night} night), "
           f"{sum(len(u['keys']) for u in copies)} clips copied from hand grades, "
           f"{len(res['hand'])} hand-graded left alone, chain {look['name']} v{look['version']}, "
           f"look LUT {res['luts']['day'] or 'none'}")
    if res["settings"]:
        out += "; project switched: " + ", ".join(f"{k} {old or 'not set'}→{new}" for k, old, new in res["settings"])
    return out


def _issues(s, res: dict, ctx: dict, dec: dict, plan: dict, entry: dict) -> list:
    fps = float(plan["timeline"]["fps"])
    by_key = {item_key(i): i for i in _video_items(plan)}

    def where(key):
        return _where(by_key[key], fps)
    todo = []
    if res["settings"]:
        what = ", ".join(f"{k} {old or 'not set'} → {new}" for k, old, new in res["settings"])
        todo.append((f"project colour settings changed for the whole project ({what}); every clip "
                     "is now converted by its own first node, so older versions and clips graded "
                     "another way look different", entry["timeline"]))
    for key, k in res["kept"].items():
        if k["changed"]:
            what = "screen" if k["graphic"] else "hand-graded clip"
            todo.append((f"{what} looks different under the changed project colour settings; check it"
                         if res["settings"] else f"{what} looks different after grading; check it", where(key)))
    for u in res["units"]:
        todo += [(f, where(u["ref"])) for f in u["flags"]]
        if u["mode"] == "copy":
            todo += [("copy of the hand grade: " + "; ".join(fl), where(key)) for key, fl in u["drift"].items()]
            todo += [("this setup has more than one hand grade; the others in the setup were copied "
                      f"from {where(u['source'])}, not from this one", where(k))
                     for k in u.get("other_sources", [])]
        else:
            todo += [("; ".join(fl), where(key)) for key, fl in u["drift"].items()]
    todo += [(f"{note}; check the clip, or name its format under \"input\" in decisions.json", where(k))
             for k, note in res["guessed"]]
    todo += [(NO_CAMERA, where(k)) for k in res["no_camera"]]
    todo += [(i["text"], i["where"]) for i in dec["issues"]]
    _supersede(s, todo, entry["timeline"])
    return [i for i in (s.add_issue(STEP, text, w) for text, w in todo) if i]


def _supersede(s, todo: list, timeline: str) -> list[str]:
    """Close the open colour issues of earlier runs that this run does not raise again: they
    describe grades this run replaced. Returns their ids."""
    raised = {(text, where or None) for text, where in todo}
    closed = []
    for issue in list((s.state or {}).get("issues", [])):
        if (issue.get("step") == STEP and issue.get("status") == "open"
                and (issue.get("text"), issue.get("where")) not in raised):
            s.resolve_issue(issue["id"], f"superseded: regraded in {timeline}")
            closed.append(issue["id"])
    if closed:
        print(f"{len(closed)} colour issues of earlier runs closed as superseded: " + ", ".join(closed))
    return closed


def apply(opt) -> int:
    workdir = Path(opt.workdir).resolve()
    s = _session(workdir)
    _status(s)
    plan = s.load_plan()
    cdir, gdir = _paths(workdir)
    ctx, dec = _load_inputs(cdir, plan)
    look = looks.load_look()
    looks.set_luts(workdir, LUT_ROOT, opt.lut, opt.night_lut)
    luts, notes = looks.luts(workdir, LUT_ROOT)
    for note in notes:
        print(note)
    fps = float(plan["timeline"]["fps"])
    by_key = {item_key(i): i for i in _video_items(plan)}

    kf_before = rvs.timeline_keyframes(s.current_timeline(), s.resolve)
    if kf_before is None:
        raise ColorError("could not read the Inspector keyframes (FCPXML export failed). Grading "
                         "without that check could lose them; nothing was changed.")
    fork = s.begin_step(STEP)
    applied_path = cdir / "applied.json"
    pending = applied_path.with_name(applied_path.name + ".pending")
    changes: list[str] = []
    finished = False
    try:
        with _Restore(s, fork):
            res = _grade_fork(s, fork, plan, ctx, dec, look, luts, cdir, changes)
        kf_after = rvs.timeline_keyframes(fork, s.resolve)
        if kf_after is None:
            raise ColorError("could not read the Inspector keyframes of the graded timeline")
        lost = _keyframe_changes(kf_before, kf_after, by_key, fps)
        if lost:
            raise ColorError("grading changed Inspector keyframes on " + ", ".join(lost)
                             + ". Keyframes must survive; the step is not recorded.")
        sheet_path = _outputs(res, ctx, gdir)
        write_report(gdir / "REPORT.md", res, ctx, look, fork.GetName(), fps, plan, sheet_path)
        pending.write_text(json.dumps({"look": {"name": look["name"], "version": look["version"]},
                                       "luts": luts, "items": res["applied"], "shapes": res["shapes"]},
                                      indent=1))
        summary = _summary(res, look)
        entry = s.finish_step(summary)
        finished = True
        os.replace(pending, applied_path)
    except BaseException as e:
        if finished:   # saved and recorded: never abandon it
            raise ColorError(f"the color step was saved and recorded, but {applied_path.name} could not "
                             f"be written ({e}). Its record is in {pending}: rename it to "
                             f"{applied_path.name}. Checklist issues were not added; see REPORT.md.") from e
        pending.unlink(missing_ok=True)
        s.abandon_step()
        print("color apply failed: the step was abandoned. The forked timeline stays in Resolve for "
              "inspection; the previous version is still current."
              + (" Project-wide changes already made (kept): " + "; ".join(changes) if changes else ""),
              file=sys.stderr)
        raise
    added = _issues(s, res, ctx, dec, plan, entry)
    print(f"v{entry['version']:02d} saved: {entry['timeline']}")
    print(f"  {summary}")
    for u in res["units"]:
        print(f"  {u['uid']:<8} {'copy' if u['mode'] == 'copy' else u['kind']:<9} {_nums(u['after'])}"
              + (f"  flags: {'; '.join(u['flags'])}" if u["flags"] else ""))
    if sheet_path:
        print(f"sheet:  {sheet_path}")
    print(f"report: {gdir / 'REPORT.md'}")
    if added:
        print(f"{len(added)} issues added to the checklist: " + ", ".join(i["id"] for i in added))
    return 0


def check(opt) -> int:
    """Measure every unit on the current timeline as it is and print the flags. Changes nothing."""
    workdir = Path(opt.workdir).resolve()
    s = _session(workdir)
    cur = s.state["current"]
    if cur.get("timeline") is None:
        raise ColorError("No timeline tracked yet. Run: rvs.py adopt --timeline '<name>'")
    print(f"current: v{cur['version']:02d} {cur['timeline']}")
    plan = s.load_plan()
    cdir, _ = _paths(workdir)
    ctx, dec = _load_inputs(cdir, plan)
    look = looks.load_look()
    targets = look["targets"]
    fps = float(plan["timeline"]["fps"])
    aspect = float(plan["timeline"]["width"]) / float(plan["timeline"]["height"])
    by_key = {item_key(i): i for i in _video_items(plan)}
    video = _video_items(plan)
    timeline = s.current_timeline()
    r_items = _resolve_items(timeline)
    missing = [k for k in ctx["items"] if k not in r_items]
    if missing:
        raise ColorError("the Resolve timeline does not match the recorded plan (missing "
                         + ", ".join(_where(by_key[k], fps) for k in missing) + "). Run rvs.py status.")
    n_flags = 0
    with _Restore(s, timeline):
        st = _Stills(s, timeline, r_items, cdir, "check", aspect, targets)
        for uid, cu in ctx["units"].items():
            night = dec["units"][uid]["night"]
            kind = _kind(cu["role"], night)
            ref, solo = _unit_setup(cu, cu["items"], by_key, ctx["items"], video)
            _, m, flags, drift = _measure_unit(st, uid, ref, cu["items"], solo, cu["role"] == "on_camera",
                                               kind, targets)
            print(f"{uid:<8} {kind:<9} {_nums(m)}: " + ("; ".join(flags) if flags else "ok"))
            for key, fl in drift.items():
                print(f"  {_where(by_key[key], fps)}: {'; '.join(fl)}")
            n_flags += len(flags) + sum(len(fl) for fl in drift.values())
    print(f"{n_flags} flags (nothing changed)")
    return 0


# ---------------------------------------------------------------- CLI

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("prepare", "apply", "check"):
        p = sub.add_parser(name)
        p.add_argument("--workdir", default=os.environ.get("RVS_WORKDIR", "."))
        if name == "apply":
            p.add_argument("--lut", help="look LUT for this video, as a path inside Resolve's LUT folder "
                                         "(must be made for DaVinci Wide Gamut / Intermediate; also "
                                         "becomes your default)")
            p.add_argument("--night-lut", help="look LUT for night scenes, same rules")
    opt = ap.parse_args(argv)
    try:
        return {"prepare": prepare, "apply": apply, "check": check}[opt.cmd](opt)
    except (ColorError, GradeError, rvs.RvsError, RuntimeError, subprocess.CalledProcessError,
            OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
