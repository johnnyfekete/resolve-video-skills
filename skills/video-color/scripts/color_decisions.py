"""Colour decisions and night hints.

`decisions.json` is written by the agent after looking at one still per unit. A unit is one
camera setup (on-camera, uid = setup id) or one b-roll item (uid = item key). Night hints come
from the transcript lines framing writes (`MM:SS.ss-MM:SS.ss <setup> <text>`, timeline time).
Named color_decisions because video-framing has a decisions module (same-name imports shadow).
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

NIGHT_WORDS = ("night", "evening", "dark", "tv", "television", "netflix", "bed", "bedtime", "lamp",
               "late", "midnight", "sleep", "couch at night")
ROLES = ("on_camera", "broll", "graphic")
HINT_MARGIN_S = 2.0

_LINE = re.compile(r"^\s*(\d+):(\d+(?:\.\d+)?)-(\d+):(\d+(?:\.\d+)?)\s+(.*\S)\s*$")
_NIGHT = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(w) for w in NIGHT_WORDS) + r")(?!\w)",
                    re.IGNORECASE)


def _parse(line: str):
    m = _LINE.match(line)
    if not m:
        return None
    a = int(m[1]) * 60 + float(m[2])
    b = int(m[3]) * 60 + float(m[4])
    return a, b, m[5]


def night_hints(start_s: float, end_s: float, transcript_lines: list[str]) -> list[str]:
    """Transcript lines within 2 s of the range that mention a night word."""
    out = []
    for line in transcript_lines:
        parsed = _parse(line)
        if parsed is None:
            continue
        a, b, text = parsed
        if b >= start_s - HINT_MARGIN_S and a <= end_s + HINT_MARGIN_S and _NIGHT.search(text):
            out.append(line)
    return out


def _unit(spec) -> dict:
    """`spec` is a list of item keys, or {"items": [...], "role": ..., "hints": [...]}."""
    if not isinstance(spec, dict):
        spec = {"items": spec}
    hints = list(spec.get("hints") or [])
    return {"items": list(spec.get("items") or []), "role": spec.get("role"), "night": bool(hints),
            "hints": hints, "reason": ""}


def template(units: dict) -> dict:
    return {"units": {uid: _unit(spec) for uid, spec in units.items()},
            "reclassify": {}, "input": {}, "issues": []}


def _strings(value, path: str) -> None:
    if not isinstance(value, list):
        raise ValueError(f"{path}: must be a list of strings")
    for n, v in enumerate(value):
        if not isinstance(v, str):
            raise ValueError(f"{path}[{n}]: {v!r} must be a string")


def validate(d: dict) -> dict:
    """Return d if valid; raise ValueError naming the field path (units.A.night, ...)."""
    if not isinstance(d, dict):
        raise ValueError("decisions: must be an object with units, reclassify, input and issues")
    units = d.get("units", {})
    if not isinstance(units, dict):
        raise ValueError("units: must be an object of unit id -> unit")
    for uid, u in units.items():
        path = f"units.{uid}"
        if not isinstance(u, dict):
            raise ValueError(f"{path}: must be an object with items, night and reason")
        _strings(u.get("items", []), f"{path}.items")
        _strings(u.get("hints", []), f"{path}.hints")
        if not isinstance(u.get("night"), bool):
            raise ValueError(f"{path}.night: {u.get('night')!r} must be true or false")
        if not isinstance(u.get("reason", ""), str):
            raise ValueError(f"{path}.reason: must be a string")
    reclassify = d.get("reclassify", {})
    if not isinstance(reclassify, dict):
        raise ValueError("reclassify: must be an object of item key -> role")
    for key, value in reclassify.items():
        if value not in ROLES:
            raise ValueError(f"reclassify.{key}: {value!r} must be one of {', '.join(ROLES)}")
    inputs = d.get("input", {})
    if not isinstance(inputs, dict):
        raise ValueError("input: must be an object of item key -> input format name")
    for key, value in inputs.items():
        if not isinstance(value, str) or not value:
            raise ValueError(f"input.{key}: {value!r} must be an input format name")
    issues = d.get("issues", [])
    if not isinstance(issues, list):
        raise ValueError("issues: must be a list of {\"text\", \"where\"}")
    for n, i in enumerate(issues):
        if not isinstance(i, dict) or not all(isinstance(i.get(f), str) and i[f].strip()
                                              for f in ("text", "where")):
            raise ValueError(f"issues[{n}]: needs non-empty strings \"text\" and \"where\" "
                             f"(clip name and timecode), got {i!r}")
    return d


def load(path) -> dict:
    d = json.loads(Path(path).read_text())
    if not isinstance(d, dict):
        validate(d)   # raises with the path
    d.setdefault("units", {})
    d.setdefault("reclassify", {})
    d.setdefault("input", {})
    d.setdefault("issues", [])
    return validate(d)


def save(path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def merge(old: dict, new_units: dict) -> dict:
    """Keep `night` and `reason` of units whose item set is unchanged; changed units start from
    the fresh hints. Reclassify, input and issues always carry over."""
    out = template(new_units)
    for uid, u in out["units"].items():
        prev = old.get("units", {}).get(uid)
        if prev is not None and set(prev.get("items", [])) == set(u["items"]):
            u["night"] = prev.get("night", u["night"])
            u["reason"] = prev.get("reason", "")
    out["reclassify"] = dict(old.get("reclassify", {}))
    out["input"] = dict(old.get("input", {}))
    out["issues"] = list(old.get("issues", []))
    return out
