"""The look: the bundled grade values and targets, and which look LUT a video uses.

The LUT is configuration, never part of this repo. A video's `.edit/config.json` holds
`color_look_lut` and `color_look_lut_night`; `~/.config/resolve-video-skills/color.json` (or
`$RVS_CONFIG_DIR/color.json`) holds the same two keys as the default for new videos. Both are
paths relative to Resolve's LUT folder.
"""
import json
import math
import os
from pathlib import Path

BUNDLED = Path(__file__).resolve().parent.parent / "assets" / "look.json"
LUT_KEYS = {"day": "color_look_lut", "night": "color_look_lut_night"}
LUT_SUFFIXES = (".cube", ".dat", ".3dl", ".ilut", ".olut")


def user_config_path() -> Path:
    base = os.environ.get("RVS_CONFIG_DIR")
    root = Path(base).expanduser() if base else Path.home() / ".config" / "resolve-video-skills"
    return root / "color.json"


def _config_path(workdir: Path) -> Path:
    return Path(workdir) / ".edit" / "config.json"


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


# What balance.py reads from "targets": dotted path -> "range" ([lo, hi] numbers, lo <= hi)
# or "number" (a finite number >= 0).
TARGET_FIELDS = {
    "on_camera.face_y": "range", "on_camera.frame_y": "range", "on_camera.skin_chroma": "range",
    "on_camera.background_y_max": "number",
    "broll.frame_y": "range", "night.frame_y": "range",
    "skin_hue": "range", "yellow_hue": "number", "neutral_chroma_max": "number",
    "clip_pct_max": "number", "drift.face_y": "number", "drift.skin_hue": "number",
}


def _range(node, path: str) -> None:
    if not (isinstance(node, list) and len(node) == 2 and all(_is_number(x) for x in node)
            and node[0] <= node[1]):
        raise ValueError(f"{path}: must be a list of 2 numbers [low, high]")


def _validate_targets(targets: dict) -> None:
    for dotted, kind in TARGET_FIELDS.items():
        node, path = targets, "targets"
        for part in dotted.split("."):
            if not isinstance(node, dict):
                raise ValueError(f"{path}: must be an object")
            path += "." + part
            node = node.get(part)
        if kind == "range":
            _range(node, path)
        elif not (_is_number(node) and node >= 0):
            raise ValueError(f"{path}: must be a number >= 0")


def validate_look(d: dict) -> dict:
    """Return d if valid; raise ValueError naming the dotted field path."""
    if not isinstance(d, dict):
        raise ValueError("look: must be an object")
    if not isinstance(d.get("name"), str):
        raise ValueError("name: must be a string")
    if not isinstance(d.get("version"), int) or isinstance(d.get("version"), bool):
        raise ValueError("version: must be an integer")
    for key in ("saturation", "exposure_gain", "offset_max", "white_balance_max"):
        if not _is_number(d.get(key)) or d[key] <= 0:
            raise ValueError(f"{key}: must be a positive number")
    _range(d.get("saturation_range"), "saturation_range")
    if not isinstance(d.get("targets"), dict):
        raise ValueError("targets: must be an object")
    _validate_targets(d["targets"])
    return d


def load_look(path: Path = BUNDLED) -> dict:
    return validate_look(json.loads(Path(path).read_text()))


def check_lut(rel: str, lut_root: Path) -> str:
    """A LUT path as Resolve wants it: relative to its LUT folder, and the file is there."""
    if not isinstance(rel, str) or not rel.strip():
        raise ValueError("the look LUT must be a path relative to Resolve's LUT folder")
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        raise ValueError(f"the look LUT must be a path relative to Resolve's LUT folder "
                         f"({lut_root}), got {rel!r}")
    if p.suffix.lower() not in LUT_SUFFIXES:
        raise ValueError(f"the look LUT {rel!r} is not a LUT file ({', '.join(LUT_SUFFIXES)})")
    if not (Path(lut_root) / p).is_file():
        raise ValueError(f"the look LUT {rel!r} is not in Resolve's LUT folder ({lut_root})")
    return p.as_posix()


def set_luts(workdir: Path, lut_root: Path, day: str | None = None, night: str | None = None) -> None:
    """Record a LUT for this video; it also becomes the default for new videos."""
    new = {LUT_KEYS[k]: check_lut(v, lut_root) for k, v in (("day", day), ("night", night)) if v}
    if not new:
        return
    for path in (_config_path(workdir), user_config_path()):
        _write(path, {**_read(path), **new})


def luts(workdir: Path, lut_root: Path) -> tuple[dict, list[str]]:
    """({"day": rel or None, "night": rel or None}, notes). A video keeps the LUTs it first
    used: a default found in the user config is copied into the video's config. A night scene
    without a night LUT uses the day LUT."""
    cfg_path = _config_path(workdir)
    cfg, user = _read(cfg_path), _read(user_config_path())
    out, notes, pinned = {}, [], {}
    for kind, key in LUT_KEYS.items():
        rel = cfg.get(key)
        if not rel and user.get(key):
            rel = pinned[key] = user[key]
            notes.append(f"{kind} look LUT taken from your default: {rel}")
        out[kind] = check_lut(rel, lut_root) if rel else None
    if pinned:
        _write(cfg_path, {**cfg, **pinned})
    if not out["day"]:
        notes.append("no look LUT configured: the Look node stays empty (set one with --lut)")
    elif not out["night"]:
        out["night"] = out["day"]
        notes.append("no night look LUT configured: night scenes use the day LUT")
    return out, notes
