"""House look storage: bundled look, user default, per-video copy."""
import json
import math
import os
import shutil
from pathlib import Path

BUNDLED = Path(__file__).resolve().parent.parent / "assets" / "house_look.json"

CDL_KEYS = ("slope", "offset", "power")
IDENTITY = {"slope": 1.0, "offset": 0.0, "power": 1.0, "sat": 1.0}
CONFIG_KEY = "color_look"


def user_look_path() -> Path:
    base = os.environ.get("RVS_CONFIG_DIR")
    root = Path(base).expanduser() if base else Path.home() / ".config" / "resolve-video-skills"
    return root / "look.json"


def _video_look_path(workdir: Path) -> Path:
    return Path(workdir) / ".edit" / "color" / "look.json"


def _config_path(workdir: Path) -> Path:
    return Path(workdir) / ".edit" / "config.json"


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_plain_cube_name(name) -> bool:
    return (isinstance(name, str) and name not in ("", ".", "..")
            and Path(name).name == name and "/" not in name and "\\" not in name
            and not Path(name).is_absolute() and name.endswith(".cube") and name != ".cube")


# What balance.py reads from "targets": dotted path -> "range" ([lo, hi] numbers, lo <= hi)
# or "number" (a finite number >= 0).
TARGET_FIELDS = {
    "on_camera.face_y": "range", "on_camera.frame_y": "range",
    "on_camera.background_max_over_face": "number", "on_camera.background_y_max": "number",
    "broll.frame_y": "range", "night.frame_y": "range",
    "skin_hue": "range", "yellow_hue": "number", "neutral_chroma_max": "number",
    "clip_pct_max": "number", "drift.face_y": "number", "drift.skin_hue": "number",
}


def _validate_targets(targets: dict) -> None:
    for dotted, kind in TARGET_FIELDS.items():
        node, path = targets, "targets"
        for part in dotted.split("."):
            if not isinstance(node, dict):
                raise ValueError(f"{path}: must be an object")
            path += "." + part
            node = node.get(part)
        if kind == "range":
            if not (isinstance(node, list) and len(node) == 2 and all(_is_number(x) for x in node)
                    and node[0] <= node[1]):
                raise ValueError(f"{path}: must be a list of 2 numbers [low, high]")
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
    for section in ("look", "night"):
        cdl = d.get(section)
        if not isinstance(cdl, dict):
            raise ValueError(f"{section}: must be an object")
        for key in CDL_KEYS:
            v = cdl.get(key)
            if not (isinstance(v, list) and len(v) == 3 and all(_is_number(x) for x in v)):
                raise ValueError(f"{section}.{key}: must be a list of 3 numbers")
        if not _is_number(cdl.get("sat")):
            raise ValueError(f"{section}.sat: must be a number")
    k = d.get("exposure_k")
    if not _is_number(k) or k <= 0:
        raise ValueError("exposure_k: must be a positive number")
    if not isinstance(d.get("targets"), dict):
        raise ValueError("targets: must be an object")
    _validate_targets(d["targets"])
    if "lut" in d and not _is_plain_cube_name(d["lut"]):
        raise ValueError("lut: must be a plain file name ending in .cube")
    return d


def scale_look(cdl: dict, strength: float) -> dict:
    """Move every value from identity toward the look by strength (1 = unchanged, 0 = identity)."""
    def mix(value, ident):
        return ident + (value - ident) * strength

    out = {key: [mix(v, IDENTITY[key]) for v in cdl[key]] for key in CDL_KEYS}
    out["sat"] = mix(cdl["sat"], IDENTITY["sat"])
    return out


def _read_look(path: Path) -> dict:
    d = validate_look(json.loads(path.read_text()))
    if d.get("lut"):
        d = dict(d, lut_path=str((path.parent / d["lut"]).resolve()))
    return d


def load_look(workdir: Path) -> tuple[dict, str]:
    """Return (look, source) with source "video", "user" or "bundled".

    The look carries "lut_path" (absolute) when it names a LUT.
    """
    cfg = _config_path(workdir)
    if cfg.exists():
        recorded = json.loads(cfg.read_text()).get(CONFIG_KEY)
        if recorded:
            path = Path(workdir) / recorded
            if path.exists():
                return _read_look(path), "video"
    user = user_look_path()
    if user.exists():
        return _read_look(user), "user"
    return _read_look(BUNDLED), "bundled"


def _copy_look(src: Path, dest_dir: Path) -> Path:
    """Copy a look file and the LUT it names into dest_dir."""
    d = validate_look(json.loads(src.read_text()))
    dest_dir.mkdir(parents=True, exist_ok=True)
    if d.get("lut"):
        lut = src.parent / d["lut"]
        target = dest_dir / d["lut"]
        if not lut.resolve().is_relative_to(src.parent.resolve()):
            raise ValueError(f"lut: resolves outside the look folder: {d['lut']}")
        if not target.resolve().is_relative_to(dest_dir.resolve()):
            raise ValueError(f"lut: would be written outside {dest_dir}: {d['lut']}")
        if not lut.exists():
            raise ValueError(f"lut: file not found next to the look: {lut}")
        if lut.resolve() != target.resolve():
            shutil.copyfile(lut, target)
    dest = dest_dir / "look.json"
    if src.resolve() != dest.resolve():
        shutil.copyfile(src, dest)
    return dest


def _record(workdir: Path) -> None:
    cfg = _config_path(workdir)
    data = json.loads(cfg.read_text()) if cfg.exists() else {}
    data[CONFIG_KEY] = ".edit/color/look.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps(data, indent=2) + "\n")


def set_look(workdir: Path, src: Path) -> Path:
    """Make src the user default and this video's look. Returns the video copy."""
    src = Path(src)
    validate_look(json.loads(src.read_text()))
    _copy_look(src, user_look_path().parent)
    dest = _copy_look(src, _video_look_path(workdir).parent)
    _record(workdir)
    return dest


def pin_look(workdir: Path) -> Path:
    """Copy the look currently in effect into the video, once. Later runs reuse it."""
    existing = _video_look_path(workdir)
    _, source = load_look(workdir)
    if source == "video":
        return existing
    src = user_look_path() if source == "user" else BUNDLED
    dest = _copy_look(src, existing.parent)
    _record(workdir)
    return dest
