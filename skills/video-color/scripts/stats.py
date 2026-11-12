"""Pixel statistics for 8-bit full-range Rec.709 stills.

Boxes are normalised [left, top, right, bottom] with a top-left origin.
"""
import math
import subprocess
from pathlib import Path

Pixel = tuple[int, int, int]

# Candidate gate for neutral surfaces: three times the house look's white-balance limit
# (neutral_chroma_max 12), so a cream or bluish wall with a cast is still measured as a
# neutral and the cast can be seen. A gate at the limit itself could never report a miss.
NEUTRAL_MAX_CHROMA = 36.0
NEUTRAL_MIN_PIXELS = 20
CLIP_LEVEL = 250
FACE_EXPAND = 1.5


def luma(rgb) -> float:
    r, g, b = rgb
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def hue_chroma(rgb) -> tuple[float, float]:
    """Vectorscope angle in degrees (0-360) and radius of a colour."""
    y = luma(rgb)
    cb = (rgb[2] - y) / 1.8556
    cr = (rgb[0] - y) / 1.5748
    return math.degrees(math.atan2(cr, cb)) % 360.0, math.hypot(cb, cr)


def pixels(still: Path, box: list[float] | None = None,
           size: tuple[int, int] = (96, 54)) -> list[Pixel]:
    """Area-scaled RGB pixels of a still (or of a normalised box of it), row by row."""
    w, h = size
    vf = []
    if box is not None:
        left, top, right, bottom = box
        vf.append(f"crop=w=iw*{right - left:.6f}:h=ih*{bottom - top:.6f}"
                  f":x=iw*{left:.6f}:y=ih*{top:.6f}")
    vf.append(f"scale={w}:{h}:flags=area")
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(still), "-vf", ",".join(vf),
         "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True).stdout
    if len(raw) != w * h * 3:
        raise ValueError(f"expected {w * h * 3} bytes from {still}, got {len(raw)}")
    return [(raw[i], raw[i + 1], raw[i + 2]) for i in range(0, len(raw), 3)]


def _percentile(sorted_values: list[float], p: float) -> float:
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (len(sorted_values) - 1) * p / 100.0
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def _mean(px) -> tuple[float, float, float]:
    n = len(px)
    return (sum(p[0] for p in px) / n, sum(p[1] for p in px) / n, sum(p[2] for p in px) / n)


def region_stats(px: list[Pixel]) -> dict:
    ys = sorted(luma(p) for p in px)
    mean = _mean(px)
    hue, chroma = hue_chroma(mean)
    return {
        "luma": sum(ys) / len(ys),
        "rgb": mean,
        "hue": hue,
        "chroma": chroma,
        "clip_pct": 100.0 * sum(1 for p in px if max(p) >= CLIP_LEVEL) / len(px),
        "black": _percentile(ys, 2),
    }


def neutral_highlights(px: list[Pixel], exclude: list[Pixel] = (),
                       max_chroma: float = NEUTRAL_MAX_CHROMA) -> dict | None:
    """Mean colour of the brightest 10% of low-chroma pixels (chroma <= max_chroma); None if
    too few qualify. `max_chroma` must sit well above the white-balance target, or a cast can
    never show in the mean. `exclude` lists exact colours to ignore.
    """
    skip = set(exclude)
    low = [p for p in px if p not in skip and hue_chroma(p)[1] <= max_chroma]
    if len(low) < NEUTRAL_MIN_PIXELS:
        return None
    low.sort(key=luma, reverse=True)
    top = low[:max(1, len(low) // 10)]
    mean = _mean(top)
    return {"rgb": mean, "chroma": hue_chroma(mean)[1]}


def _outside(px: list[Pixel], size: tuple[int, int], face: list[float]) -> list[Pixel]:
    """Pixels whose centre lies outside the face box grown by 50%."""
    w, h = size
    left, top, right, bottom = face
    cx, cy = (left + right) / 2, (top + bottom) / 2
    hw, hh = (right - left) * FACE_EXPAND / 2, (bottom - top) * FACE_EXPAND / 2
    out = []
    for i, p in enumerate(px):
        x, y = ((i % w) + 0.5) / w, ((i // w) + 0.5) / h
        if not (abs(x - cx) <= hw and abs(y - cy) <= hh):
            out.append(p)
    return out


def measure_still(still: Path, face: list[float] | None,
                  neutral_max_chroma: float = NEUTRAL_MAX_CHROMA) -> dict:
    size = (96, 54)
    frame_px = pixels(still, None, size)
    non_face = _outside(frame_px, size, face) if face else frame_px
    cutoff = _percentile(sorted(luma(p) for p in frame_px), 75)
    bright = [p for p in non_face if luma(p) >= cutoff]
    return {
        "frame": region_stats(frame_px),
        "face": region_stats(pixels(still, face, size)) if face else None,
        "background": region_stats(bright) if bright else None,
        "neutral": neutral_highlights(non_face, max_chroma=neutral_max_chroma),
    }
