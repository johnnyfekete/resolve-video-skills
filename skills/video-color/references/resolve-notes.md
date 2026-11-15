# Resolve notes for video-color

Verified on DaVinci Resolve Studio 21.2.0.6, macOS, in a project with colour science
`davinciYRGB` (not colour managed), timeline colour space `DaVinci WG/Intermediate`, output
`Rec.709-A`, on a timeline of 10-bit HLG phone footage, two 8-bit Rec.709 phone clips and two
untagged ProRes screen renders. Checks were run on a scratch copy of the timeline.

## Results

| Check | Result |
|---|---|
| `Graph.AddNode` | Does not exist. Node layout comes only from a grade file (`.drx`). |
| `Graph.ApplyGradeFromDRX(path, 0)` with `assets/nodes_template.drx` | PASS: 6 nodes labelled `CST >`, `Balance`, `Contrast`, `Saturation`, `Look`, `< CST`. **The graph object is stale afterwards: call `item.GetNodeGraph()` again** before reading nodes. |
| A grade file written by `scripts/drx.py` | PASS: Resolve accepts a file whose grade was decoded, changed and written back with an uncompressed zstd frame and without thumbnails, timeline name or gallery path. Applied next to the original export, the still is pixel-identical and the exported-LUT fingerprint is the same. |
| OFX parameters | The scripting API cannot set them. Changing `inputColorSpace` / `inputGamma` / `doInvOOTF` of the Color Space Transform inside the grade file works: the still changes accordingly, and a grade exported again carries the new values. |
| `Graph.SetLUT(node, path)` | Works for a path relative to Resolve's LUT folder (`/Library/Application Support/Blackmagic Design/DaVinci Resolve/LUT/`), sub-folders with spaces included; `GetLUT(node)` returns the same relative path. Absolute paths outside that folder fail (returns False). Setting the LUT with `SetLUT` gives the same picture and fingerprint as a grade file that already names the LUT. |
| `TimelineItem.SetCDL` | **Not used.** It rewrites the node's lift and gain from the CDL maths (on a node with lift -0.058 and gain 0.838, an offset of 0.03 came back as lift +0.035, gain 0.864), so a template's values do not survive it. Its `Saturation` goes to a different parameter (`100663301`) than the Saturation control the colour page shows (`2248148482`); the two multiply. The skill writes the values into the grade file instead. |
| Balance Offset in the grade file (`100663421..423`, R G B) | PASS: smooth and per channel. On the test clip +0.1 raised the mean of the still by about 8 of 255, +0.3 by 25, -0.3 by 27; +1.0 by 68. `exposure_gain` in `look.json` (85 per 1.0, for a face) is only the solver's first guess; it measures again after every step. |
| Saturation in the grade file (`2248148482`) | PASS: 1.34 → 1.6 changes the still as the colour page control does. |
| Stills | `OpenPage("color")`, `Timeline.SetCurrentTimecode(tc)`, `Project.ExportCurrentFrameAsStill(path)`. **The viewer can lag**: right after a playhead move, a track switch or a new grade, the export sometimes returns the picture shown before, even the one from two clips earlier (6 of 50 stills in one run). The same frame always exports byte-identical, so `export_item_still` waits 0.3 s, exports until two exports in a row are the same, and tries again when the picture is one already exported for another clip. |
| Solo a track | `Timeline.SetTrackEnable("video", n, False)` hides the tracks above an item for a still; restored in `finally` (a failed restore is a warning naming the track). |
| Exporting a clip's grade | `Timeline.GrabStill()` with the playhead on the clip and the tracks above it off, then `GalleryStillAlbum.ExportStills([still], dir, prefix, "png")` writes `<prefix>_<track>.<n>.<v>.png` and a `.drx` next to it; `DeleteStills([still])` removes the still from the gallery again. Applying that file to another clip gives the same fingerprint as the source (checked after every copy; a mismatch abandons the step). |
| Fingerprint | `TimelineItem.ExportLUT(resolve.EXPORT_LUT_17PTCUBE, path)`: includes the Color Space Transform nodes and the LUT, so two clips with the same chain but another input format differ. A forked timeline keeps the fingerprints (checked on hand-graded clips). **Limits:** the exported LUT is a colour transform only, so it cannot see a window, a blur or other spatial change; hand-grade detection therefore also compares node labels and LUTs. **Fingerprints taken in a colour-managed project do not match after the project is switched to `davinciYRGB`** (every one of 89 differed), which is why the first design's three `RVS` nodes on a recorded item count as this skill's without a fingerprint match. |
| Fork independence | Grading a fork leaves the source timeline's grades and stills untouched (stills of hand-graded clips are pixel-identical before and after). |
| Rec.709 graphics | In a `davinciYRGB` project an untagged or Rec.709 clip with one empty node passes straight through. Graphics need no node and no setting. |
| `Project.SetSetting("colorScienceMode", "davinciYRGB")`, `("colorSpaceTimeline", "DaVinci WG/Intermediate")` | **Not verified**: the test project was already set this way, so only the read side ran. The switch is reported and becomes an issue. |
| Inspector keyframes vs grading | Not exercised here either way; `apply` compares `rvs.timeline_keyframes` before and after grading and abandons the step on any difference. |

## Grade files (.drx)

A `.drx` is XML (`Gallery::GyStill`). What matters:

- `pClipFullVer/.../Body`: the clip grade. Hex text of one flag byte `0x81` followed by a zstd
  frame; the frame holds a protobuf message with no published schema. `pTrackVer/.../Body`
  is the track grade in the same encoding (left alone).
- `SrcHint` (timeline name), `GalleryPath`, `Vsr/BtThumnail/Buffer` and `ClipThumbnails`
  (pictures of the footage) identify the project the file came from. Resolve applies a file
  without them. The shipped template has them removed (`drx.scrub`).
- Resolve writes compressed frames. It also reads a frame that stores the data uncompressed
  (raw blocks), which is what `drx.zstd_store` writes: no zstd library is needed to write a
  grade or to read the shipped template. Reading a file Resolve exported (only needed to
  build a new template) needs Python 3.14's `compression.zstd`, the `zstandard` package or the
  `zstd` command.

Field numbers read from exported files:

```
body.1                    the graph
  .7 (repeated)           a node: .2 position in the chain, .6 label, .9 corrections, .10 tool data
    .9.1.6.2.3 (repeated) a correction value: .1 parameter id, .2 { .1 float | .2 int | .5 string or bytes }
    .10.1 (repeated).2.21 an OFX plugin: .2 plugin id, .5 (repeated) { .1 name, .2 { .3 int | .5 string } }
  .8 (repeated)           links between nodes
```

Nodes are stored in creation order, not chain order (`.2` gives the chain position). Length
prefixes of every enclosing field change with an edit; `drx.encode` recomputes them.

Parameter ids seen:

| Id | Meaning |
|---|---|
| `100663320..323` | Lift Y, R, G, B |
| `100663325..328` | Gain Y, R, G, B |
| `100663330..333` | Gamma Y, R, G, B |
| `100663421..423` | Offset R, G, B |
| `100663301` | CDL saturation (what `SetCDL` writes) |
| `2248147136`, `2248147137` | Contrast pivot, contrast |
| `2248148482` | Saturation (1.0 = 50 on the colour page, 1.34 = 67) |
| `2248147104`, `2248147105` | LUT kind (6), LUT path relative to the LUT folder |
| `2248147717`, `2248147721` | HDR wheels: zones (`Global`, `Dark`, `Light`, `Shadow`, each with exposure and colour), and a mode value |

Color Space Transform is the OFX plugin `com.blackmagicdesign.resolvefx.colorspacetransformv2`
with string parameters `inputColorSpace`, `inputGamma`, `outputColorSpace`, `outputGamma` and
int parameters `doInvOOTF`, `doFwdOOTF`. The template's first node has `doInvOOTF 1, doFwdOOTF 0`
(into the working space), its last `doInvOOTF 0, doFwdOOTF 1` (out to Rec.709 Gamma 2.4, tone
mapping left at the effect's default, so its parameters are not in the file).

## Input formats

The option names of the transform are plain strings in the Resolve application binary, in the
order of the effect's menus; that is where the names in `probe.INPUT_FORMATS` come from. An
unknown name is not rejected: Resolve keeps the string and renders with a fallback, so a wrong
name fails silently. Each name below was therefore applied to an HLG clip and compared with two
deliberately wrong names; "accepted" means it rendered differently from both fallbacks and
came back unchanged in a re-exported grade.

| Format | Colour space, gamma | Status |
|---|---|---|
| `hlg` | `REC2020_COLORSPACE`, `GAMMA_REC2100_HLG_EOTF` | **Verified with real footage** (iPhone HLG, Dolby Vision 8.4) |
| `rec709` | `REC709_COLORSPACE`, `TWOPOINTFOUR_GAMMA` | **Verified with real footage** (8-bit Rec.709 phone clips: natural with the inverse OOTF on, too dark with it off, too red when read as HLG) |
| `pq` | `REC2020_COLORSPACE`, `GAMMA_REC2100_PQ_EOTF` | Name accepted; no PQ footage tested |
| `applelog` | `REC2020_COLORSPACE`, `APPLE_LOG_GAMMA` | Name accepted; no Apple Log footage tested. **Detection is a guess**: ffprobe shows no transfer tag for it, so an Apple camera file in Rec.2020, 10-bit, with no transfer tag is taken as Apple Log and raised as an issue |
| `slog3-sgamut3cine`, `slog3-sgamut3` | `SGAMUT3CINE_COLORSPACE` / `SGAMUT3_COLORSPACE`, `SONY_SLOG3_GAMMA` | Names accepted; no footage tested |
| `vlog` | `VLOG_COLORSPACE`, `PANASONIC_VLOG_GAMMA` | Name accepted; no footage tested |
| `clog3`, `clog2` | `CANONLOG2_COLORSPACE` (Canon Cinema Gamut), `CANONLOG3_GAMMA` / `CANONLOG2_GAMMA` | Names accepted; no footage tested |
| `dlog` | `DGAMUT_COLORSPACE`, `DJI_DLOG_GAMMA` | Name accepted; no footage tested |
| `flog2`, `flog` | `FGAMUT_C_COLORSPACE`, `FLOG2_OETF_GAMMA`; `REC2020_COLORSPACE`, `FLOG_OETF_GAMMA` | Names accepted; no footage tested |
| `nlog` | `REC2020_COLORSPACE`, `NLOG_OETF_GAMMA` | Name accepted; no footage tested |
| `logc3`, `logc4` | `ALEXA3_COLORSPACE`, `LOGC_EI800_GAMMA`; `ARRI_LOGC4_COLORSPACE`, `LOGC4_EI800_GAMMA` | Names accepted; no footage tested |
| `bmdfilm5` | `BMDVIDEOV5_COLORSPACE`, `BMDFILMV5_GAMMA` | Name accepted; no footage tested |
| `redlog3g10` | `RWG_COLORSPACE`, `RED_LOG3G10_GAMMA` | Name accepted; no footage tested |
| `goprolog` | `REC2020_COLORSPACE`, `GOPRO_LOG2_GAMMA` | Name accepted; no footage tested; which gamut GoPro files use was not checked |

Not verified at all: that the colour space named for each camera is the one its files really
use (the pairs follow the cameras' usual documentation), the tag patterns in `TAG_HINTS`
(no sample files), and `doInvOOTF` for PQ (on, as for HLG) and for log formats (off).

## The chain as built

- Template values, from a hand grade: Balance lift -0.058, gain 0.838, gamma +0.05 (all
  channels); Contrast 1.056, pivot 0.336; Saturation 1.34; Look without a LUT.
- Targets in `look.json`, measured with `scripts/stats.py` on nine hand-graded stills (six
  talking heads, two b-roll, one night) and widened a little after a trial run on 30 more
  clips of the same shoot with the template grade:

  | | Hand-graded stills | Target |
  |---|---|---|
  | Face Y' | 91 to 145 | 85 to 155 |
  | Frame Y' (talking head) | 118 to 160 | 105 to 170 |
  | Brightest quarter of the background, Y' | 196 to 222 | at most 228 |
  | Skin hue | 104° to 120° | 100° to 126°, yellow above 130° |
  | Skin colour (chroma) | 12 to 23 | 10 to 27 |
  | Near-white walls, chroma | 1 to 7 | at most 12 |
  | Frame Y' (b-roll) | 135, 165 | 70 to 185 |
  | Frame Y' (night) | 49 | 35 to 65 |
  | Clipped pixels | 0 to 0.2% | at most 1% |

- With these ranges the template grade alone fitted every one of the 11 other camera setups and
  21 b-roll clips of the trial: the solver changed nothing. A first trial with narrow ranges
  (face 110 to 150, a white-balance step on every unit) made things worse: a face in shadow
  was pushed up until the window clipped, a dark wooden desk in b-roll was read as a warm
  cast and turned blue. Hence the wide ranges, no white balance outside talking heads, and a
  cap on how far the channels may differ (`white_balance_max`).
- The face is measured inside Apple Vision's face box. A face in profile or looking down
  measures 15 to 20 lower and redder than the same grade on a frontal face, so drift flags
  inside a setup with both are expected.
