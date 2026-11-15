"""Review sheet for video-color: one row per unit, before | after, each 960x540, label burned in."""
from __future__ import annotations

import subprocess
from pathlib import Path

import probe  # noqa: F401  (puts video-framing on sys.path)
from preview import HALF_H, HALF_W, _label  # video-framing's drawtext label


def _safe(text: str) -> str:
    """drawtext-safe label: no quotes, backslashes or colons."""
    return text.replace("\\", "").replace("'", "").replace(":", " ").replace("%", " pct")


def contact_sheet(rows: list[tuple[Path, Path, str]], out: Path) -> Path:
    """Stack (before, after, label) rows into one JPEG, 1920 px wide and 540 px per row."""
    if not rows:
        raise ValueError("contact_sheet needs at least one row")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    args, chains, stacked = [], [], []
    fit = (f"scale={HALF_W}:{HALF_H}:force_original_aspect_ratio=decrease,"
           f"pad={HALF_W}:{HALF_H}:(ow-iw)/2:(oh-ih)/2,setsar=1")
    for n, (before, after, label) in enumerate(rows):
        args += ["-i", str(before), "-i", str(after)]
        chains.append(f"[{2 * n}:v]{fit},{_label(_safe('before  ' + label), '12', '12')}[b{n}]")
        chains.append(f"[{2 * n + 1}:v]{fit},{_label('after', '12', '12')}[a{n}]")
        chains.append(f"[b{n}][a{n}]hstack=inputs=2[r{n}]")
        stacked.append(f"[r{n}]")
    if len(rows) > 1:
        chains.append(f"{''.join(stacked)}vstack=inputs={len(rows)}[out]")
        final = "[out]"
    else:
        final = "[r0]"
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", *args, "-filter_complex", ";".join(chains),
                        "-map", final, "-frames:v", "1", "-q:v", "3", str(out)],
                       capture_output=True, text=True)
    if r.returncode != 0 or not out.exists():
        raise RuntimeError(f"ffmpeg could not write {out}:\n{r.stderr.strip()}")
    return out
