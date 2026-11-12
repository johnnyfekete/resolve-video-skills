#!/usr/bin/env python3
"""video-color: a warm house grade, one balance per camera setup, as a new Resolve version.

  python3 color.py prepare --workdir <folder>   # classify, probe, before-stills, decisions template
  python3 color.py apply --workdir <folder> [--look PATH] [--strength 1.0]   # grade a new version
  python3 color.py check --workdir <folder>     # measure the current timeline, change nothing

prepare changes nothing in Resolve: it opens the tracked timeline and the color page to export
stills, then puts the open timeline, the page and the playhead back.
Before-stills: .edit/color/stills/before/<name>.png and generated/color/before/<name>.jpg, where
<name> is the unit id or item key with "@" as "_" (graphics: "graphic-<key>").

Between prepare and apply the agent fills in .edit/color/decisions.json (night, reason,
reclassify, issues). Outputs: .edit/color/ (context.json, decisions.json, stills/before/) and
generated/color/before/.

apply forks the current version (step "color"), turns output tone mapping on if it is off,
corrects misread clip input spaces to their probed format (never for a source file a
hand-graded item uses), grades every unit (template nodes, the look
or night look on node 2, node 1 solved from measured stills, copied to the unit's other items),
checks Inspector keyframes survived, then records the step. Hand-graded items and graphics are
left alone. Outputs: .edit/color/applied.json, generated/color/ (after/, sheet.jpg, REPORT.md).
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
from probe import color_format, role  # noqa: E402  (also puts video-framing on sys.path)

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
from grade_resolve import (GradeError, ensure_tone_mapping, export_item_still, fingerprint,  # noqa: E402
                           fix_input_space, grade_item, hand_graded, input_space_wrong, install_lut,
                           node_shape, set_balance, untouched_fingerprints)
from measure import helper_path, probe_frames  # noqa: E402
from probe import resolve_input_space  # noqa: E402
from setups import group_setups, signature  # noqa: E402
from sheet import contact_sheet  # noqa: E402
from stats import luma, measure_still, pixels  # noqa: E402
from timeline import hidden, item_key, on_camera  # noqa: E402

STEP = "color"
REVIEW_WIDTH = 960
FACE_W_PER_H = 0.8    # a face box is about 0.8 times as wide as it is tall (in pixels)
EYES_DOWN = 0.4       # the eyes sit about 40% down a brows-to-chin face box
TEMPLATE = HERE.parent / "assets" / "nodes_template.drx"
SCREEN_SHIFT_MAX = 5.0   # frame mean Y' a screen may move under the project-wide changes
WARM_TOP = 0.05          # night: the brightest 5% of pixels must be warmer than the frame
NIGHT_COLD = "night: the screen/lamp is not the warm bright spot"
NO_CAMERA = "no camera metadata; graded as on-camera footage"
NEUTRAL_GATE = 3          # neutral candidates: chroma up to 3x the look's neutral_chroma_max
STRENGTH_WARN = 1.2       # above this the look's warmth may turn skin yellow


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


def hand_graded_keys(r_items: dict, keys: list[str], tmp: Path, resolve, ours: dict[str, str]
                     ) -> tuple[dict[str, str], set[str], set[str]]:
    """(fingerprint per key, untouched fingerprints, hand-graded keys) for the graded roles'
    items `keys`. Graphics are never graded, so callers leave them out."""
    fps_of = {k: fingerprint(r_items[k], tmp, resolve) for k in keys}
    shapes = {k: node_shape(r_items[k].GetNodeGraph()) for k in keys}
    untouched = untouched_fingerprints([(shapes[k], fps_of[k]) for k in keys])
    hand = {k for k in keys if hand_graded(k, fps_of[k], shapes[k], ours, untouched)}
    return fps_of, untouched, hand


def no_camera_tags(it: dict, role_: str, reclassified: bool) -> bool:
    """An on-camera item whose file has no camera tags (probed, not reclassified by the agent)."""
    fmt = it.get("format")
    return role_ == "on_camera" and not reclassified and bool(fmt) and not fmt.get("camera")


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


def _needs_solo(it: dict, is_hidden: bool, video: list[dict]) -> bool:
    """A still of `it` needs the tracks above it off: hidden, or covered at its middle frame."""
    return is_hidden or _covered_at(video, it, (it["start"] + it["end"]) // 2)


def warm_spot(png: Path) -> bool:
    """Night check: the brightest WARM_TOP of the still's pixels are warmer (higher mean R-B)
    than the whole frame, i.e. the screen or lamp is the warm light in a darker room."""
    px = pixels(png)
    top = sorted(px, key=luma, reverse=True)[:max(1, int(len(px) * WARM_TOP))]

    def warmth(ps):
        return sum(p[0] - p[2] for p in ps) / len(ps)
    return warmth(top) > warmth(px)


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


def _require_color_managed(project) -> None:
    """The node template, the LUT and the input spaces assume DaVinci YRGB Color Managed."""
    mode = project.GetSetting("colorScienceMode") or ""
    if not mode.startswith("davinciYRGBColorManaged"):
        raise ColorError(f"the project's colour science is {mode or 'not set'!r}; video-color needs "
                         "DaVinci YRGB Color Managed (Project Settings > Color Management > Color "
                         "science). Change it in Resolve and run again. Nothing was changed.")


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
    _require_color_managed(s.project)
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
    for k, (it, r, fmt) in classified.items():
        if no_camera_tags({"format": fmt}, r, k in reclassify):
            print(f"warning: {_where(it, fps)} has no camera metadata; graded as on-camera footage. "
                  "If it is a screen recording or a render, reclassify it as graphic.", file=sys.stderr)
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
        fps_of, untouched, hand = hand_graded_keys(
            r_items, [k for k, (_, r, _) in classified.items() if r != "graphic"], tmp, s.resolve,
            load_ours(cdir / "applied.json"))
        for uid, u in us.items():
            members = [by_key[k] for k in u["items"]]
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
          "evening or night) and reason per unit, reclassify screens as graphic, add issues "
          "{text, where}. Then run apply.")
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
                  kind: str, targets: dict) -> tuple[Path, dict, list[str], dict]:
    """(reference still, its measurement, flags, {item key: drift flags}) for a unit as it is."""
    png, m = st.take(ref, _still_name(uid), solo[ref], face)
    flags = balance.checks(m, kind, targets)
    if kind == "night" and not warm_spot(png):
        flags.append(NIGHT_COLD)
    drift = {}
    for key in keys:
        if key != ref:
            _, mk = st.take(key, f"items/{_still_name(key)}", solo[key], face)
            d = balance.drift(m, mk, targets)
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


def _grade_unit(st: _Stills, uid: str, cu: dict, keys: list[str], kind: str, look_cdl: dict,
                lut_rel: str | None, k: float, targets: dict, ref: str, solo: dict) -> dict:
    r_items, face = st.r_items, cu["role"] == "on_camera"
    for key in keys:
        grade_item(r_items[key], TEMPLATE, look_cdl, lut_rel)
    cdl, _, _ = balance.solve(lambda c: st.take(ref, _still_name(uid), solo[ref], face)[1],
                              lambda c: set_balance(r_items[ref], c), kind, k, targets)
    for key in keys:
        set_balance(r_items[key], cdl)
    png, m, flags, drift = _measure_unit(st, uid, ref, keys, solo, face, kind, targets)
    before, limit = cu.get("before"), targets["clip_pct_max"]
    if before and m["frame"]["clip_pct"] > limit and before["frame"]["clip_pct"] > limit:
        low = dict(cdl, slope=[balance.SOURCE_CLIP_TEST_SLOPE] * 3)
        set_balance(r_items[ref], low)
        _, at_low = st.take(ref, f"{_still_name(uid)}-cliptest", solo[ref], False)
        set_balance(r_items[ref], cdl)
        if balance.source_clipped(before, at_low, limit):
            flags = [f + "; already clipped in the source (not chased)"
                     if f.startswith("highlights clipped") else f for f in flags]
    return {"uid": uid, "role": cu["role"], "kind": kind, "ref": ref, "keys": keys, "cdl": cdl,
            "look_cdl": look_cdl, "before": before, "after": m, "flags": flags, "drift": drift,
            "png": png}


def _grade_fork(s, fork, plan: dict, ctx: dict, dec: dict, look: dict, cdls: dict,
                cdir: Path, changes: list[str]) -> dict:
    """Steps 4-5 of apply on the forked timeline (the color page is open)."""
    targets, k = look["targets"], float(look["exposure_k"])
    items_ctx = ctx["items"]
    by_key = {item_key(i): i for i in _video_items(plan)}
    video = _video_items(plan)
    aspect = float(plan["timeline"]["width"]) / float(plan["timeline"]["height"])
    r_items = _resolve_items(fork)
    missing = [key for key in items_ctx if key not in r_items]
    if missing:
        fps = float(plan["timeline"]["fps"])
        raise ColorError("the forked timeline does not match the recorded plan (missing "
                         + ", ".join(_where(by_key[key], fps) for key in missing) + ")")
    tmp = cdir / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    _, _, hand_set = hand_graded_keys(
        r_items, [key for key, it in items_ctx.items() if it["role"] != "graphic"], tmp, s.resolve,
        load_ours(cdir / "applied.json"))
    hand = [key for key in items_ctx if key in hand_set]

    tone = ensure_tone_mapping(s.project)
    if tone:
        changes.append(f"output tone mapping (outputDRT) {tone[0] or 'None'} → {tone[1]}")
    project_space = s.project.GetSetting("colorSpaceInput")
    # A source file used by a hand-graded item keeps its input space: the hand grade was made
    # on that reading of the file, and the setting is per source clip.
    hand_path = {}
    for key in hand:
        hand_path.setdefault(items_ctx[key]["path"], key)
    inputs, kept, seen = {}, {}, set()   # input space is per source clip: once per path
    for key, it in items_ctx.items():
        if not it.get("format") or it["path"] in seen:
            continue
        seen.add(it["path"])
        wanted = resolve_input_space(it["format"])
        media = r_items[key].GetMediaPoolItem()
        if it["path"] in hand_path:
            current = media.GetClipProperty("Input Color Space")
            if input_space_wrong(current, wanted, project_space):
                shown = f"{current} ({project_space})" if current == "Project" else current
                kept[it["path"]] = {"current": shown, "wanted": wanted, "key": hand_path[it["path"]]}
            continue
        ch = fix_input_space(media, wanted, project_space)
        if ch:
            inputs[it["path"]] = {"old": ch[0], "new": ch[1], "key": key}
            changes.append(f"input space of {it['clip']} {ch[0]} → {ch[1]}")
    lut_rel = install_lut(s.project, Path(look["lut_path"])) if look.get("lut_path") else None

    st = _Stills(s, fork, r_items, cdir, "after", aspect, targets)
    screens = {}
    for key, it in items_ctx.items():   # graphics are never graded; the project changes must not move them
        if it["role"] != "graphic" or not it.get("before"):
            continue
        png, m = st.take(key, _still_name(key, True), bool(it.get("solo")), False)
        b = it["before"]["frame"]
        dy, dclip = m["frame"]["luma"] - b["luma"], m["frame"]["clip_pct"] - b["clip_pct"]
        corrected = inputs.get(it["path"])   # changed on purpose: compared by eye on the sheet
        screens[key] = {"png": png, "before": it["before"], "after": m, "corrected": corrected,
                        "changed": not corrected and (abs(dy) > SCREEN_SHIFT_MAX
                                                      or dclip > targets["clip_pct_max"])}

    units_out = []
    for uid, cu in ctx["units"].items():
        keys = [key for key in cu["items"] if key not in hand]
        if not keys:
            continue
        night = dec["units"][uid]["night"]
        ref, solo = _unit_setup(cu, keys, by_key, items_ctx, video)
        u = _grade_unit(st, uid, cu, keys, _kind(cu["role"], night), cdls["night" if night else "look"],
                        lut_rel, k, targets, ref, solo)
        u.update(night=night, reason=dec["units"][uid].get("reason", ""))
        units_out.append(u)
    applied = {key: fingerprint(r_items[key], tmp, s.resolve) for u in units_out for key in u["keys"]}
    no_camera = [key for u in units_out for key in u["keys"]
                 if no_camera_tags(items_ctx[key], items_ctx[key]["role"], key in dec["reclassify"])]
    return {"hand": hand, "tone": tone, "inputs": inputs, "kept_inputs": kept, "screens": screens,
            "units": units_out, "applied": applied, "lut": lut_rel, "no_camera": no_camera}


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
    parts = [f"face Y' {face['luma']:.0f}, hue {face['hue']:.0f}°" if face else "no face",
             f"frame Y' {f['luma']:.0f}", f"clip {f['clip_pct']:.1f}%"]
    return ", ".join(parts)


def _cdl_text(c: dict) -> str:
    return " / ".join(f"{n} {' '.join(f'{v:.3f}' for v in c[n])}" for n in ("slope", "offset", "power")) \
        + f" / sat {c['sat']:.3f}"


def write_report(path: Path, res: dict, ctx: dict, look: dict, entry_name: str, fps: float,
                 plan: dict, sheet: Path | None) -> Path:
    by_key = {item_key(i): i for i in _video_items(plan)}

    def where(key):
        return _where(by_key[key], fps)
    lines = [f"# Colour report: {entry_name}", "",
             f"Look {look['name']} v{look['version']} at strength {res['strength']:g}; "
             f"LUT on node 2: {res['lut'] or 'none'}.", ""]
    if sheet:
        lines += [f"Review sheet: {sheet}", ""]
    for u in res["units"]:
        lines += [f"## {u['uid']} ({u['role']}{', night' if u['night'] else ''})", "",
                  f"- Decision: {'night' if u['night'] else 'day'}"
                  + (f" ({u['reason']})" if u.get("reason") else ""),
                  f"- Items: {', '.join(where(k) for k in u['keys'])}; measured on {where(u['ref'])}",
                  f"- Before: {_nums(u['before'])}",
                  f"- After: {_nums(u['after'])}",
                  f"- Node 1 (RVS Balance): {_cdl_text(u['cdl'])}",
                  f"- Node 2 (RVS Look): {_cdl_text(u['look_cdl'])}"]
        lines += [f"- Flag: {f}" for f in u["flags"]] or ["- Flags: none"]
        for key, fl in u["drift"].items():
            lines += [f"- Drift on {where(key)}: {f}" for f in fl]
        lines.append("")
    lines += ["## Hand-graded items left alone", ""]
    lines += [f"- {where(k)}" for k in res["hand"]] or ["- none"]
    lines += [f"- {where(kp['key'])}: input space left as {kp['current']} (its file is {kp['wanted']})"
              for kp in res["kept_inputs"].values()]
    lines += ["", "## Screens (not graded)", ""]
    for key, sc in res["screens"].items():
        note = ""
        if sc["corrected"]:
            note = (f"; input space corrected ({sc['corrected']['old']} → {sc['corrected']['new']}), "
                    "compare by eye on the sheet")
        elif sc["changed"]:
            note = "; CHANGED"
        lines.append(f"- {where(key)}: before {_nums(sc['before'])}; after {_nums(sc['after'])}{note}")
    if not res["screens"]:
        lines.append("- none")
    lines += ["", "## Project-wide changes", ""]
    if res["tone"]:
        lines.append(f"- Output tone mapping (outputDRT): {res['tone'][0] or 'None'} → {res['tone'][1]}")
    for ch in res["inputs"].values():
        lines.append(f"- Input space of {by_key[ch['key']]['clip']}: {ch['old']} → {ch['new']}")
    if not res["tone"] and not res["inputs"]:
        lines.append("- none")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    return path


def _outputs(res: dict, ctx: dict, gdir: Path) -> Path | None:
    """After-stills (JPEG review copies) and the before | after sheet. A failed sheet is a warning."""
    after_dir = gdir / "after"
    shutil.rmtree(after_dir, ignore_errors=True)
    rows = []
    for u in res["units"]:
        jpg = review_copy(Path(u["png"]), after_dir / f"{_still_name(u['uid'])}.jpg")
        label = f"{u['uid']} {u['role']}{' night' if u['night'] else ''}"
        rows.append((Path(ctx["units"][u["uid"]]["still"]), jpg, label))
    for key, sc in res["screens"].items():
        jpg = review_copy(Path(sc["png"]), after_dir / f"{_still_name(key, True)}.jpg")
        label = f"screen {key}" + (" input space corrected" if sc["corrected"] else "")
        rows.append((Path(ctx["items"][key]["before_still"]), jpg, label))
    if not rows:
        return None
    try:
        return contact_sheet(rows, gdir / "sheet.jpg")
    except (RuntimeError, OSError) as e:
        print(f"warning: review sheet not written: {e}", file=sys.stderr)
        return None


def _summary(res: dict, look: dict) -> str:
    units = res["units"]
    setups = sum(u["role"] == "on_camera" for u in units)
    broll = sum(u["role"] == "broll" for u in units)
    night = sum(u["night"] for u in units)
    tone = f"tone mapping {res['tone'][0] or 'None'}→{res['tone'][1]}" if res["tone"] else "tone mapping unchanged"
    return (f"{setups} setups, {broll} b-roll graded ({night} night), {len(res['hand'])} hand-graded "
            f"left alone, look {look['name']} v{look['version']} at strength {res['strength']:g}; {tone}")


def _issues(s, res: dict, ctx: dict, dec: dict, plan: dict, entry: dict) -> list:
    fps = float(plan["timeline"]["fps"])
    by_key = {item_key(i): i for i in _video_items(plan)}

    def where(key):
        return _where(by_key[key], fps)
    todo = []
    if res["tone"]:
        todo.append((f"output tone mapping turned on for the whole project (outputDRT "
                     f"{res['tone'][0] or 'None'} → {res['tone'][1]}); older versions change too", entry["timeline"]))
    for ch in res["inputs"].values():
        if ctx["items"][ch["key"]]["role"] == "graphic":
            text = f"input space corrected from {ch['old']} to {ch['new']}; check the screen recording"
        else:
            text = f"input space corrected from {ch['old']} to {ch['new']} (project-wide); check the clip"
        todo.append((text, where(ch["key"])))
    for key, sc in res["screens"].items():
        if sc["changed"]:
            b, a = sc["before"]["frame"], sc["after"]["frame"]
            todo.append((f"screen changed under the project-wide colour settings (frame Y' {b['luma']:.0f} → "
                         f"{a['luma']:.0f}, clipped {b['clip_pct']:.1f}% → {a['clip_pct']:.1f}%); check it",
                         where(key)))
    for u in res["units"]:
        todo += [(f, where(u["ref"])) for f in u["flags"]]
        todo += [(f, where(key)) for key, fl in u["drift"].items() for f in fl]
    todo += [("hand-graded clip left alone; check it matches the look", where(k)) for k in res["hand"]]
    todo += [(f"hand-graded clip: input space left as {kp['current']}; if it looks wrong, set it to "
              f"{kp['wanted']}", where(kp["key"])) for kp in res["kept_inputs"].values()]
    todo += [(NO_CAMERA, where(k)) for k in res["no_camera"]]
    todo += [(i["text"], i["where"]) for i in dec["issues"]]
    return [i for i in (s.add_issue(STEP, text, w) for text, w in todo) if i]


def apply(opt) -> int:
    workdir = Path(opt.workdir).resolve()
    if not 0 <= opt.strength <= 2:
        raise ColorError("--strength must be between 0 and 2 (1 = the look as stored)")
    if opt.strength > STRENGTH_WARN:
        print(f"warning: --strength {opt.strength:g} is above {STRENGTH_WARN:g} and may turn skin "
              "yellow; check the sheet", file=sys.stderr)
    s = _session(workdir)
    _status(s)
    _require_color_managed(s.project)
    plan = s.load_plan()
    cdir, gdir = _paths(workdir)
    ctx, dec = _load_inputs(cdir, plan)
    if opt.look:
        looks.set_look(workdir, Path(opt.look))
    else:
        looks.pin_look(workdir)   # the first apply fixes the look for this video
    look, _ = looks.load_look(workdir)
    cdls = {n: looks.scale_look(look[n], opt.strength) for n in ("look", "night")}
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
            res = _grade_fork(s, fork, plan, ctx, dec, look, cdls, cdir, changes)
        res["strength"] = opt.strength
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
                                       "strength": opt.strength, "items": res["applied"]}, indent=1))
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
        print(f"  {u['uid']:<8} {u['kind']:<9} {_nums(u['after'])}"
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
    look, _ = looks.load_look(workdir)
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
            p.add_argument("--look", help="a look .json to use (also becomes your default)")
            p.add_argument("--strength", type=float, default=1.0,
                           help="how strongly the look is applied, 0 to 2 (1 = as stored)")
    opt = ap.parse_args(argv)
    try:
        return {"prepare": prepare, "apply": apply, "check": check}[opt.cmd](opt)
    except (ColorError, GradeError, rvs.RvsError, RuntimeError, subprocess.CalledProcessError,
            OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
