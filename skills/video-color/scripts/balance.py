"""Per-unit solving: a measure -> correct feedback loop on the Balance and Saturation nodes,
plus plain-words checks.

A `grade` is what a unit gets on top of the template: {"offset": [r, g, b], "sat": s}. The
offset is the Balance node's Offset, added in the log working space, so the same amount is the
same exposure change on every source; one value per channel also carries a small white-balance
correction.
`sat` is the Saturation node's value. Contrast and the look LUT are never solved.
Measurements are stats.measure_still output. `look` is assets/look.json.
"""
from typing import Callable

from stats import luma

STEP_MAX = 0.25                 # largest exposure move in one round (offset units)
WB_STEP = 0.03                  # largest white-balance move per channel in one round
SAT_STEP = (0.8, 1.25)          # largest saturation change in one round (factor)
INSET = 0.25                    # a miss is brought this far inside the target range


def base_grade(look: dict) -> dict:
    return {"offset": [0.0, 0.0, 0.0], "sat": float(look["saturation"])}


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _range(lo_hi) -> str:
    return f"{lo_hi[0]:g}-{lo_hi[1]:g}"


def _aim(v: float, lo_hi) -> float | None:
    """Where to bring a value that misses its range: a little inside the nearer edge. None
    when it is already inside, so a unit that fits keeps the template grade untouched."""
    lo, hi = lo_hi
    if lo <= v <= hi:
        return None
    return lo + INSET * (hi - lo) if v < lo else hi - INSET * (hi - lo)


def _exposure(m: dict, kind: str, targets: dict) -> tuple[str, float, list]:
    """(what is measured, its Y', target [lo, hi]) the solve aims at."""
    if kind == "on_camera" and m.get("face"):
        return "face", m["face"]["luma"], targets["on_camera"]["face_y"]
    return "frame", m["frame"]["luma"], targets[kind]["frame_y"]


def _outside(v: float, lo_hi) -> float:
    return max(lo_hi[0] - v, v - lo_hi[1], 0.0)


def _cast(m: dict, kind: str, targets: dict) -> bool:
    """A colour cast on near-white surfaces, for talking heads only: a room has walls to judge
    by, while b-roll of a wooden desk or a screen has no true neutral, and a night look is
    tinted on purpose."""
    n = m.get("neutral")
    return kind == "on_camera" and bool(n) and n["chroma"] > targets["neutral_chroma_max"]


def _skin(m: dict, kind: str, targets: dict) -> tuple[float, list] | None:
    face = m.get("face") if kind == "on_camera" else None
    if not face or "chroma" not in face:
        return None
    return face["chroma"], targets["on_camera"]["skin_chroma"]


def miss(m: dict, kind: str, targets: dict) -> float:
    """How far a measurement is from what the solver aims at: 0 when exposure, skin colour and
    white balance are all inside their ranges."""
    _, y, lo_hi = _exposure(m, kind, targets)
    skin = _skin(m, kind, targets)
    cast = m["neutral"]["chroma"] - targets["neutral_chroma_max"] if _cast(m, kind, targets) else 0.0
    return _outside(y, lo_hi) + (_outside(*skin) if skin else 0.0) + cast


def settled(m: dict, kind: str, targets: dict) -> bool:
    """Nothing left for the solver to move."""
    _, y, lo_hi = _exposure(m, kind, targets)
    skin = _skin(m, kind, targets)
    return (_aim(y, lo_hi) is None and not _cast(m, kind, targets)
            and (skin is None or _aim(*skin) is None))


def next_grade(grade: dict, m: dict, kind: str, look: dict) -> dict:
    """One feedback step: exposure on all three offsets, a partial white-balance move, and a
    saturation move when skin colour is outside its range."""
    targets, gain = look["targets"], float(look["exposure_gain"])
    offset, sat = list(grade["offset"]), grade["sat"]
    _, y, lo_hi = _exposure(m, kind, targets)
    aim = _aim(y, lo_hi)
    if aim is not None:
        step = _clamp((aim - y) / gain, -STEP_MAX, STEP_MAX)
        offset = [o + step for o in offset]
    if _cast(m, kind, targets):
        rgb = m["neutral"]["rgb"]
        grey = luma(rgb)
        offset = [o + _clamp((grey - c) / gain / 2, -WB_STEP, WB_STEP) for o, c in zip(offset, rgb)]
    limit, wb = float(look["offset_max"]), float(look["white_balance_max"])
    mean = sum(offset) / 3      # the channels may differ only a little: balance is a small tweak
    spread = max(abs(o - mean) for o in offset)
    if spread > wb:
        offset = [mean + (o - mean) * wb / spread for o in offset]
    skin = _skin(m, kind, targets)
    if skin and _aim(*skin) is not None and skin[0] > 0:
        sat = _clamp(sat * _clamp(_aim(*skin) / skin[0], *SAT_STEP), *look["saturation_range"])
    return {"offset": [round(_clamp(o, -limit, limit), 4) for o in offset], "sat": round(sat, 3)}


def checks(m: dict, kind: str, targets: dict) -> list[str]:
    """Plain-words failures of a measurement against the targets for its kind."""
    flags = []
    frame = m["frame"]
    face = m.get("face") if kind == "on_camera" else None

    def level(name: str, y: float, lo_hi) -> None:
        lo, hi = lo_hi
        if y < lo:
            flags.append(f"{name} too dark (Y' {y:.0f}, target {_range(lo_hi)})")
        elif y > hi:
            flags.append(f"{name} too bright (Y' {y:.0f}, target {_range(lo_hi)})")

    if kind == "on_camera":
        cam = targets["on_camera"]
        if face:
            level("face", face["luma"], cam["face_y"])
            hue = face["hue"]
            if hue > targets["yellow_hue"]:
                flags.append(f"skin looks yellow (hue {hue:.0f}°)")
            elif not targets["skin_hue"][0] <= hue <= targets["skin_hue"][1]:
                flags.append(f"skin hue off (hue {hue:.0f}°, target {_range(targets['skin_hue'])}°)")
            skin = _skin(m, kind, targets)
            if skin and skin[0] < skin[1][0]:
                flags.append(f"skin looks pale or grey (colour {skin[0]:.0f}, target {_range(skin[1])})")
            elif skin and skin[0] > skin[1][1]:
                flags.append(f"skin too saturated (colour {skin[0]:.0f}, target {_range(skin[1])})")
        else:
            flags.append("face not found; balanced on the whole frame")
        level("frame", frame["luma"], cam["frame_y"])
        bg = m.get("background")
        if bg and bg["luma"] > cam["background_y_max"]:
            flags.append(f"background close to white (Y' {bg['luma']:.0f}, limit "
                         f"{cam['background_y_max']:g})")
    else:
        level("frame", frame["luma"], targets[kind]["frame_y"])

    if _cast(m, kind, targets):
        flags.append(f"white balance off (neutral chroma {m['neutral']['chroma']:.1f}, "
                     f"limit {targets['neutral_chroma_max']:g})")
    if frame["clip_pct"] > targets["clip_pct_max"]:
        flags.append(f"highlights clipped on {frame['clip_pct']:.1f}% of the frame")
    return flags


def solve(measure: Callable[[dict], dict], kind: str, look: dict,
          max_iter: int = 4) -> tuple[dict, dict, list[str]]:
    """Apply -> measure -> check -> correct, from the template grade. `measure(grade)` puts
    the grade on the reference clip and returns its measurement. Returns (best grade, its
    measurement, flags).

    Best = fewest failed checks, then the smallest miss; the earlier round wins a tie, so a
    unit that already fits keeps the template grade. Stops once nothing is left to move.
    """
    targets = look["targets"]
    grade = base_grade(look)
    best = None
    for _ in range(max_iter):
        m = measure(grade)
        flags = checks(m, kind, targets)
        score = (len(flags), round(miss(m, kind, targets), 3))
        if best is None or score < best[0]:
            best = (score, grade, m, flags)
        if settled(m, kind, targets):
            break
        new = next_grade(grade, m, kind, look)
        if new == grade:
            break
        grade = new
    _, grade, m, flags = best
    return grade, m, flags


def drift(ref: dict, m: dict, targets: dict) -> list[str]:
    """Face Y' and skin hue drift from the setup's reference item. Empty if either has no face."""
    a, b = ref.get("face"), m.get("face")
    if not a or not b:
        return []
    limits = targets["drift"]
    flags = []
    dy = b["luma"] - a["luma"]
    if abs(dy) > limits["face_y"]:
        flags.append(f"face Y' {b['luma']:.0f} drifts {dy:+.0f} from the setup reference "
                     f"{a['luma']:.0f} (limit ±{limits['face_y']:g})")
    dh = (b["hue"] - a["hue"] + 180) % 360 - 180
    if abs(dh) > limits["skin_hue"]:
        flags.append(f"skin hue {b['hue']:.0f}° drifts {dh:+.0f}° from the setup reference "
                     f"{a['hue']:.0f}° (limit ±{limits['skin_hue']:g}°)")
    return flags
