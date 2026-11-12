"""Probe a clip's colour format and classify timeline items by role."""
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

HDR_TRANSFERS = {"arib-std-b67": "Rec.2100 HLG", "smpte2084": "Rec.2100 ST2084"}
SDR_SPACE = "Rec.709 Gamma 2.4"
CAMERA_TAGS = ("com.apple.quicktime.make", "make", "com.android.manufacturer")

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
    return {
        "transfer": transfer,
        "primaries": stream.get("color_primaries") or "unknown",
        "matrix": stream.get("color_space") or "unknown",
        "bit_depth": _bit_depth(stream),
        "hdr": transfer in HDR_TRANSFERS,
        "camera": any(t in tags for t in CAMERA_TAGS),
    }


def color_format(path: str) -> dict:
    """Colour format of a file, cached per process by path and mtime."""
    key = (path, Path(path).stat().st_mtime)
    if key not in _cache:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path],
            capture_output=True, text=True, check=True).stdout
        _cache[key] = parse_ffprobe(json.loads(out))
    return _cache[key]


def resolve_input_space(fmt: dict) -> str:
    """Resolve "Input Color Space" string for a clip; unknown transfers are SDR."""
    return HDR_TRANSFERS.get(fmt.get("transfer"), SDR_SPACE)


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
