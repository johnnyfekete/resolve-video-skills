# Resolve notes for video-color

Verified on DaVinci Resolve Studio 21.2.0.6, macOS, in a scratch project with colour science
`davinciYRGBColorManagedv2` (the skill requires a `davinciYRGBColorManaged*` mode and stops otherwise), input `Rec.2100 HLG`, timeline `DaVinci WG/Intermediate`, output
`Rec.709 Gamma 2.4`, working luminance `HDR 1000`. Script: `scripts/spike_color.py`.

## Results

| Check | Result |
|---|---|
| `Graph.ApplyGradeFromDRX(path, 0)` with `assets/nodes_template.drx` | PASS: 3 nodes labelled `RVS Balance`, `RVS Look`, `RVS Vignette`. **The graph object is stale afterwards: call `item.GetNodeGraph()` again** before reading nodes. |
| `TimelineItem.SetCDL({"NodeIndex": "2", "Slope": "r g b", "Offset": ..., "Power": ..., "Saturation": ...})` | PASS: changes only that node. Values are space-separated strings. |
| `Graph.SetNodeLabel(i, text)` / `GetNodeLabel(i)` | PASS. |
| `Graph.SetLUT(node, path)` | Absolute paths outside Resolve's LUT folder **fail** (returns False). Copy the `.cube` into `/Library/Application Support/Blackmagic Design/DaVinci Resolve/LUT/resolve-video-skills/` (writable by the user), call `Project.RefreshLUTList()`, then `SetLUT(2, "resolve-video-skills/<name>.cube")`. `GetLUT(2)` returns that relative path. The skill installs it as `<stem>-<sha1[:8]>.cube` and never overwrites a file there: grades in other projects reference the LUT by name, so changing one in place would regrade them. |
| Output tone mapping | Under managed colour v2 the setting that matters is **`outputDRT`** (`DaVinci` by default). `colorSpaceOutputToneMapping` has no effect. `outputDRT = None` hard-clips HDR (frame Y' 160 → 198, clipped 0.7% → 49%). The skill only checks that `outputDRT` is not `None` and sets `DaVinci` if it is. |
| Input space per clip | `MediaPoolItem.SetClipProperty("Input Color Space", "Rec.709 Gamma 2.4")` PASS; an untouched clip reads `"Project"`, which means the project's `colorSpaceInput` (the skill treats it as equal when that is the wanted space and writes nothing). **An SDR screen recording in an HLG-input project is misread as HLG**: Y' 157 with 52% of the frame clipped, fixed to Y' 114, 0% clipped. ProRes from Remotion has `color_transfer=unknown`. |
| Stills | `OpenPage("color")`, `Timeline.SetCurrentTimecode(tc)`, `Project.ExportCurrentFrameAsStill(path)`: PASS, ~0.43 s per still. |
| Solo a track | `Timeline.SetTrackEnable("video", n, False)` exists; not exercised (the spike timeline had one track). `export_item_still(solo=True)` checks its return value (a failed disable stops the step) and restores tracks in `finally` (a failed restore is a warning naming the track). |
| Fingerprint | `TimelineItem.ExportLUT(resolve.EXPORT_LUT_17PTCUBE, path)`: every untouched clip hashes the same (input space does not change it); one CDL change alters the hash and reverting restores it. PASS. **Limit:** the exported LUT is a colour transform only, so it cannot see a window, a blur or other spatial change. Hand-grade detection therefore also checks the node layout: untouched needs one unlabelled node with no LUT, ours needs exactly the three `RVS` labels. |
| Fork independence | Grading a `DuplicateTimeline` copy leaves the original's grade untouched. PASS. |
| Inspector keyframes vs grading | **Not verified**: a keyframe could not be made from the background (the Inspector diamond click did not register) and an FCPXML import with keyframes came in offline. `apply` must compare `rvs.timeline_keyframes` before and after grading and abandon the step on any difference (plan Task 9, step 6). |
| `Graph.AddNode` | Does not exist. Node layout comes only from the template DRX. |

## Exposure response

Node 1 slope vs face Y' (8-bit still): slope 0.8 → ×0.76, slope 0.65 → ×0.55. So
`slope = (target / measured) ** k` with **k ≈ 0.78** (`exposure_k` in `house_look.json`).

## The house look as built

- Node 2 (`RVS Look`): LUT `rvs_shoulder.cube` (1D, soft shoulder from 0.5 in timeline space) +
  CDL slope `1.02 1.0 0.975`, power `0.95`, saturation `1.03`.
- Node 3 (`RVS Vignette`): inverted circular window, size 90, softness 30, slope 0.92 (in the DRX).
- Measured on two HLG talking heads with node 1 slope 0.85 / 0.82: face box Y' 167 / 154, wall
  189 / 192 (from 219 / 228), frame mean 138 / 156, skin hue 132° / 127°, no clipping.
- A stronger warmth (blue slope 0.95) pushed skin to 138° and the wall to chroma 17: **yellow**. Keep the
  blue slope ≥ 0.97.
- Plain CDL cannot put a sunlit white wall below the face: in timeline space they are only a few
  hundredths apart. Targets are therefore "wall clearly below white and close to the face", not
  "wall below the face" (see `targets` in `house_look.json`).
