"""Balance node solving: a measure -> correct feedback loop on node 1, plus plain-words checks.

`cdl` dicts hold slope/offset/power (3-lists) and sat. Measurements are stats.measure_still
output. `targets` is the look's "targets" section (assets/house_look.json).
"""
from typing import Callable

from stats import luma

STEP_MIN, STEP_MAX = 0.75, 1.33     # per-step factor per channel (exposure x white balance)
SLOPE_MIN, SLOPE_MAX = 0.4, 1.6     # total slope on node 1
WB_STEP = 0.06                      # per-step white-balance change per channel
SOURCE_CLIP_TEST_SLOPE = 0.6        # slope at which the caller re-measures for source clipping


def identity_cdl() -> dict:
    return {"slope": [1.0, 1.0, 1.0], "offset": [0.0, 0.0, 0.0], "power": [1.0, 1.0, 1.0],
            "sat": 1.0}


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _range(lo_hi) -> str:
    return f"{lo_hi[0]:g}-{lo_hi[1]:g}"


def _exposure(m: dict, kind: str, targets: dict) -> tuple[str, float, list]:
    """(what is measured, its Y', target [lo, hi]) the solve aims at."""
    if kind == "on_camera" and m.get("face"):
        return "face", m["face"]["luma"], targets["on_camera"]["face_y"]
    return "frame", m["frame"]["luma"], targets[kind]["frame_y"]


def _exposure_error(m: dict, kind: str, targets: dict) -> float:
    _, y, (lo, hi) = _exposure(m, kind, targets)
    return abs(y - (lo + hi) / 2)


def _cast(m: dict, targets: dict) -> bool:
    n = m.get("neutral")
    return bool(n) and n["chroma"] > targets["neutral_chroma_max"]


def next_cdl(cdl: dict, m: dict, kind: str, k: float, targets: dict) -> dict:
    """One feedback step: exposure on all slopes, then a partial white-balance move."""
    _, y, (lo, hi) = _exposure(m, kind, targets)
    target = (lo + hi) / 2
    factor = _clamp((target / y) ** k, STEP_MIN, STEP_MAX) if y > 0 else STEP_MAX
    factors = [factor] * 3
    if _cast(m, targets):
        rgb = m["neutral"]["rgb"]
        grey = luma(rgb)
        for i, c in enumerate(rgb):
            half = 1 + ((grey / c if c > 0 else 1) - 1) / 2
            factors[i] *= _clamp(half, 1 - WB_STEP, 1 + WB_STEP)
    factors = [_clamp(f, STEP_MIN, STEP_MAX) for f in factors]
    out = {key: list(cdl[key]) for key in ("offset", "power")}
    out["slope"] = [round(_clamp(s * f, SLOPE_MIN, SLOPE_MAX), 4)
                    for s, f in zip(cdl["slope"], factors)]
    out["sat"] = cdl["sat"]
    return out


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

    def skin(face: dict) -> None:
        hue = face["hue"]
        lo, hi = targets["skin_hue"]
        if hue > targets["yellow_hue"]:
            flags.append(f"skin looks yellow (hue {hue:.0f}°)")
        elif not lo <= hue <= hi:
            flags.append(f"skin hue off (hue {hue:.0f}°, target {_range(targets['skin_hue'])}°)")

    if kind == "on_camera":
        cam = targets["on_camera"]
        if face:
            level("face", face["luma"], cam["face_y"])
            skin(face)
        else:
            flags.append("face not found; balanced on the whole frame")
        level("frame", frame["luma"], cam["frame_y"])
        bg = m.get("background")
        if bg:
            limit = cam["background_y_max"]
            if face:
                limit = min(limit, face["luma"] + cam["background_max_over_face"])
            if bg["luma"] > limit:
                flags.append(f"background too bright (Y' {bg['luma']:.0f}, limit {limit:.0f})")
    else:
        level("frame", frame["luma"], targets[kind]["frame_y"])
        if kind == "night" and m.get("face"):   # a night talking head: skin must not go yellow
            skin(m["face"])

    if _cast(m, targets):
        flags.append(f"white balance off (neutral chroma {m['neutral']['chroma']:.1f}, "
                     f"limit {targets['neutral_chroma_max']:g})")
    if frame["clip_pct"] > targets["clip_pct_max"]:
        flags.append(f"highlights clipped on {frame['clip_pct']:.1f}% of the frame")
    return flags


def solve(measure: Callable[[dict], dict], set_cdl: Callable[[dict], None], kind: str,
          k: float, targets: dict, max_iter: int = 3) -> tuple[dict, dict, list[str]]:
    """Set -> measure -> check -> correct, from identity. Returns (best cdl, its measurement, flags).

    Best = fewest failed checks, then smallest exposure error. Stops early once exposure is in
    range and there is no colour cast left, as nothing further would change.
    """
    cdl = identity_cdl()
    best = None
    for _ in range(max_iter):
        set_cdl(cdl)
        m = measure(cdl)
        flags = checks(m, kind, targets)
        score = (len(flags), _exposure_error(m, kind, targets))
        if best is None or score < best[0]:
            best = (score, cdl, m, flags)
        _, y, (lo, hi) = _exposure(m, kind, targets)
        if lo <= y <= hi and not _cast(m, targets):
            break
        cdl = next_cdl(cdl, m, kind, k, targets)
    _, cdl, m, flags = best
    return cdl, m, flags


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


def source_clipped(before: dict, after_at_min_slope: dict, clip_pct_max: float = 1.0) -> bool:
    """Clipping baked into the source: clipped before grading and still clipped when the
    caller pulls node 1 down to SOURCE_CLIP_TEST_SLOPE."""
    return (before["frame"]["clip_pct"] > clip_pct_max
            and after_at_min_slope["frame"]["clip_pct"] > clip_pct_max)
