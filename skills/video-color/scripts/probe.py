"""Probe a clip's colour format (and the input transform it needs) and classify timeline
items by role."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FRAMING = Path(os.environ.get("RVS_FRAMING", HERE.parent.parent / "video-framing")) / "scripts"
sys.path.insert(0, str(FRAMING))

from timeline import item_key  # noqa: E402

CAMERA_TAGS = ("com.apple.quicktime.make", "make", "com.android.manufacturer")

# What the first node ("CST >") must be told about a file: the colour space and gamma names
# of Resolve's Color Space Transform effect, and whether to apply the inverse OOTF (on for
# display-referred video such as HLG, PQ and Rec.709, off for camera log). To support another
# camera, add a row here (and, if its files can be recognised, a pattern in TAG_HINTS). The
# names come from the effect's own option list; see references/resolve-notes.md for which
# rows were checked in Resolve with real footage.
INPUT_FORMATS = {
    "hlg":      {"label": "Rec.2100 HLG (iPhone HDR, Dolby Vision 8.4)",
                 "space": "REC2020_COLORSPACE", "gamma": "GAMMA_REC2100_HLG_EOTF", "inverse_ootf": True},
    "pq":       {"label": "Rec.2100 PQ (HDR10)",
                 "space": "REC2020_COLORSPACE", "gamma": "GAMMA_REC2100_PQ_EOTF", "inverse_ootf": True},
    "rec709":   {"label": "Rec.709 Gamma 2.4 (SDR)",
                 "space": "REC709_COLORSPACE", "gamma": "TWOPOINTFOUR_GAMMA", "inverse_ootf": True},
    "applelog": {"label": "Apple Log (Rec.2020)",
                 "space": "REC2020_COLORSPACE", "gamma": "APPLE_LOG_GAMMA", "inverse_ootf": False},
    "slog3-sgamut3cine": {"label": "Sony S-Log3 / S-Gamut3.Cine",
                          "space": "SGAMUT3CINE_COLORSPACE", "gamma": "SONY_SLOG3_GAMMA", "inverse_ootf": False},
    "slog3-sgamut3": {"label": "Sony S-Log3 / S-Gamut3",
                      "space": "SGAMUT3_COLORSPACE", "gamma": "SONY_SLOG3_GAMMA", "inverse_ootf": False},
    "vlog":     {"label": "Panasonic V-Log / V-Gamut",
                 "space": "VLOG_COLORSPACE", "gamma": "PANASONIC_VLOG_GAMMA", "inverse_ootf": False},
    "clog3":    {"label": "Canon Log 3 / Cinema Gamut",
                 "space": "CANONLOG2_COLORSPACE", "gamma": "CANONLOG3_GAMMA", "inverse_ootf": False},
    "clog2":    {"label": "Canon Log 2 / Cinema Gamut",
                 "space": "CANONLOG2_COLORSPACE", "gamma": "CANONLOG2_GAMMA", "inverse_ootf": False},
    "dlog":     {"label": "DJI D-Log / D-Gamut",
                 "space": "DGAMUT_COLORSPACE", "gamma": "DJI_DLOG_GAMMA", "inverse_ootf": False},
    "flog2":    {"label": "Fujifilm F-Log2 / F-Gamut C",
                 "space": "FGAMUT_C_COLORSPACE", "gamma": "FLOG2_OETF_GAMMA", "inverse_ootf": False},
    "flog":     {"label": "Fujifilm F-Log / F-Gamut (Rec.2020)",
                 "space": "REC2020_COLORSPACE", "gamma": "FLOG_OETF_GAMMA", "inverse_ootf": False},
    "nlog":     {"label": "Nikon N-Log (Rec.2020)",
                 "space": "REC2020_COLORSPACE", "gamma": "NLOG_OETF_GAMMA", "inverse_ootf": False},
    "logc3":    {"label": "ARRI LogC3 / Wide Gamut 3",
                 "space": "ALEXA3_COLORSPACE", "gamma": "LOGC_EI800_GAMMA", "inverse_ootf": False},
    "logc4":    {"label": "ARRI LogC4 / Wide Gamut 4",
                 "space": "ARRI_LOGC4_COLORSPACE", "gamma": "LOGC4_EI800_GAMMA", "inverse_ootf": False},
    "bmdfilm5": {"label": "Blackmagic Film Gen 5",
                 "space": "BMDVIDEOV5_COLORSPACE", "gamma": "BMDFILMV5_GAMMA", "inverse_ootf": False},
    "redlog3g10": {"label": "RED Log3G10 / REDWideGamutRGB",
                   "space": "RWG_COLORSPACE", "gamma": "RED_LOG3G10_GAMMA", "inverse_ootf": False},
    "goprolog": {"label": "GoPro Log (Rec.2020)",
                 "space": "REC2020_COLORSPACE", "gamma": "GOPRO_LOG2_GAMMA", "inverse_ootf": False},
}
FALLBACK_INPUT = "rec709"

# ffprobe color_transfer -> format, when the file says it outright.
TRANSFERS = {"arib-std-b67": "hlg", "smpte2084": "pq", "bt709": "rec709", "smpte170m": "rec709",
             "bt470bg": "rec709", "iec61966-2-1": "rec709", "bt2020-10": "rec709"}
# Words in any metadata tag (file or stream) that name a camera log format. Checked in order.
TAG_HINTS = (
    (r"\bapple\s*log\b", "applelog"),
    (r"\bs-?log\s*3\b.*cine|cine.*\bs-?log\s*3\b", "slog3-sgamut3cine"),
    (r"\bs-?log\s*3\b", "slog3-sgamut3"),
    (r"\bv-log\b|\bv-?gamut\b", "vlog"),
    (r"\bc-?log\s*3\b|\bcanon\s*log\s*3\b", "clog3"),
    (r"\bc-?log\s*2\b|\bcanon\s*log\s*2\b", "clog2"),
    (r"\bd-?log\b", "dlog"),
    (r"\bf-?log\s*2\b", "flog2"),
    (r"\bf-?log\b", "flog"),
    (r"\bn-?log\b", "nlog"),
    (r"\blog\s*c\s*4\b", "logc4"),
    (r"\blog\s*c\s*3?\b", "logc3"),
    (r"\blog3g10\b", "redlog3g10"),
)
UNTAGGED = ("unknown", "unspecified", "reserved", "")

_cache: dict[tuple[str, float], dict] = {}


def _bit_depth(stream: dict) -> int:
    raw = stream.get("bits_per_raw_sample")
    if raw and str(raw).isdigit():
        return int(raw)
    m = re.search(r"p(\d+)(?:le|be)?$", stream.get("pix_fmt", ""))
    return int(m.group(1)) if m else 8


def parse_ffprobe(data: dict) -> dict:
    """Reduce `ffprobe -show_streams -show_format -of json` output to a colour format."""
    streams = [s for s in data.get("streams", []) if s.get("codec_type") == "video"]
    stream = streams[0] if streams else {}
    transfer = stream.get("color_transfer") or "unknown"
    tags = {k.lower(): v for k, v in (data.get("format", {}).get("tags") or {}).items()}
    tags.update({k.lower(): v for k, v in (stream.get("tags") or {}).items()})
    fmt = {
        "transfer": transfer,
        "primaries": stream.get("color_primaries") or "unknown",
        "matrix": stream.get("color_space") or "unknown",
        "bit_depth": _bit_depth(stream),
        "hdr": transfer in ("arib-std-b67", "smpte2084"),
        "camera": any(t in tags for t in CAMERA_TAGS),
    }
    make = " ".join(str(tags[t]) for t in CAMERA_TAGS if t in tags)
    fmt["input"], fmt["input_note"] = detect_input(fmt, make, " ".join(str(v) for v in tags.values()))
    return fmt


def detect_input(fmt: dict, make: str = "", tag_text: str = "") -> tuple[str, str | None]:
    """(INPUT_FORMATS key, note) for a probed file. The note is None when the file states its
    format; otherwise it says how the format was guessed (the caller raises an issue)."""
    transfer, primaries = fmt.get("transfer") or "unknown", fmt.get("primaries") or "unknown"
    if transfer in ("arib-std-b67", "smpte2084"):
        return TRANSFERS[transfer], None
    for pattern, name in TAG_HINTS:
        if re.search(pattern, tag_text, re.IGNORECASE):
            return name, f"taken as {INPUT_FORMATS[name]['label']} from a metadata tag"
    if transfer in UNTAGGED and primaries == "bt2020" and fmt.get("bit_depth", 8) >= 10:
        if "apple" in make.lower():
            return "applelog", ("taken as Apple Log: an Apple camera file in Rec.2020 with no "
                                "transfer tag")
        return FALLBACK_INPUT, ("colour format not recognised (Rec.2020 with no transfer tag); "
                                "treated as Rec.709")
    if transfer in TRANSFERS:
        return TRANSFERS[transfer], None
    if transfer in UNTAGGED and primaries in ("bt709", "smpte170m", "bt470bg") + UNTAGGED:
        return FALLBACK_INPUT, None      # untagged camera files and screen recordings are SDR
    return FALLBACK_INPUT, f"colour format not recognised (transfer {transfer}, primaries {primaries}); treated as Rec.709"


def color_format(path: str) -> dict:
    """Colour format of a file, cached per process by path and mtime."""
    key = (path, Path(path).stat().st_mtime)
    if key not in _cache:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path],
            capture_output=True, text=True, check=True).stdout
        _cache[key] = parse_ffprobe(json.loads(out))
    return _cache[key]


def role(item: dict, fmt: dict, on_camera_keys: set, workdir: Path) -> str:
    """`graphic`, `on_camera` or `broll` for a timeline item.

    Anything a skill made under generated/ is a graphic. An on-camera item (framing's rule) is
    on camera even without camera tags (an export from another app can drop them; the caller
    warns). Any other file without camera tags, such as a screen recording, is a graphic."""
    path = Path(item["path"]).resolve()
    if path.is_relative_to((Path(workdir) / "generated").resolve()):
        return "graphic"
    if item_key(item) in on_camera_keys:
        return "on_camera"
    return "broll" if fmt["camera"] else "graphic"
