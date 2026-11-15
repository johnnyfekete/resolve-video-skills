# video-color Implementation Plan

> **Superseded (2026-11-15).** This describes the first design (colour-managed project, three `RVS` nodes, a bundled house look). The skill now puts a six-node log chain on every clip and uses the user's own look LUT; see `skills/video-color/SKILL.md` and `skills/video-color/references/resolve-notes.md`.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `video-color` skill that gives a talking-head video a natural, warm house grade: highlights compressed instead of clipped, one consistent balance per camera setup, the same look on b-roll, a night variant for scenes meant to feel dark, screens left neutral. It is checked with measured stills and runs without stopping for approval.

**Architecture:** Small stdlib-only Python modules under `skills/video-color/scripts/`, driven by one CLI (`color.py`) with three commands:
- `prepare` (no changes): classifies items, probes formats, exports before-stills from Resolve, writes context and a decisions template.
- `apply`: forks `<base>_vNN_color` through `resolve-bridge` and grades it. Exposure and balance are solved in a feedback loop: set CDL, export the still from Resolve, measure, adjust. The project's colour pipeline (tone mapping, display transform) is non-linear, so a still from Resolve is the only reliable measurement.
- `check` (no changes): measures the current timeline again.

The grade on each clip is three labelled serial nodes from a template `.drx` that ships with the skill (Balance, Look, Vignette), because the scripting API cannot add nodes. Pure maths and decisions are unit-tested without Resolve; Resolve calls sit in one thin module verified by a spike.

**Tech Stack:** Python 3.11+ stdlib, `ffmpeg`/`ffprobe`, the Swift/Apple Vision face helper from `video-framing` (`measure.helper_path`, `measure.probe_frames`), DaVinci Resolve Studio 21.2 scripting API (`TimelineItem.SetCDL`, `Graph.ApplyGradeFromDRX`, `Graph.SetNodeLabel`, `TimelineItem.ExportLUT`, `Project.SetSetting`, `Project.ExportCurrentFrameAsStill`), `unittest`.

**Spec:** `docs/superpowers/specs/2026-11-12-video-color-design.md`

## Global Constraints

- Python 3.11+, standard library only inside the skill (no numpy, no PIL: pixels come from `ffmpeg -f rawvideo`).
- Depends on `resolve-bridge` (found at `../resolve-bridge` or `RVS_BRIDGE`) and `video-framing` (found at `../video-framing` or `RVS_FRAMING`). Reuses framing's `timeline.on_camera`, `timeline.item_key`, `setups.group_setups`, `setups.signature`, `measure.helper_path`, `measure.probe_frames`. No copies of that code.
- Repo text is agent-neutral, names no creator or channel, and contains nothing specific to one user's video.
- Commits are authored by the repo owner only: no `Co-Authored-By` or "Generated with" lines.
- Work on branch `video-color` cut from `main`. Merge only when the user approves.
- Mode is a **fork** (`Session.begin_step("color")` / `finish_step`, `abandon_step` on any failure). Never touch the current or archived timelines directly.
- The only project-wide changes allowed: output tone mapping on (spec, "Constraints") and a clip's input colour space corrected to its probed format. Each is recorded in the step summary and raised as an issue. No other project setting changes.
- Never set an Inspector property on any item. Grading calls only. Inspector keyframes must survive (checked in `apply`).
- Hand-graded items are never touched (Task 7 defines "hand-graded").
- Node layout on every graded item: node 1 `RVS Balance`, node 2 `RVS Look`, node 3 `RVS Vignette`. Labels are exact.
- Targets (8-bit full-range Rec.709 stills from Resolve; Y' = 0.2126R + 0.7152G + 0.0722B):
  - On-camera face mean Y' 180 ± 8; frame mean Y' 128 to 150; background highlights below the face (bright non-face region mean Y' ≤ face Y' − 5).
  - Skin hue (vectorscope angle, `atan2(Cr, Cb)` in degrees with Cb = (B − Y')/1.8556, Cr = (R − Y')/1.5748) inside 118° to 136°. Above 138° is **yellow** and is a failure flag.
  - Neutral highlights (brightest 10% of non-face pixels with low saturation): chroma ≤ 6.
  - Clipping: ≤ 1% of frame pixels with any channel ≥ 250 where the before-still had detail; clipping already in the source is flagged, not chased.
  - Same-setup drift: face Y' within ± 6 and skin hue within ± 4° of the setup's reference item.
  - B-roll (day): frame mean Y' 115 to 150, clipping as above, neutral highlights as above.
  - Night variant: frame mean Y' 55 to 90, the brightest region (screen or lamp) kept warmer than the room.
- House look reference ("Warm B", spec): measured face 197/179/166 and 196/174/162 RGB, wall 174/171/161 and 161/161/154, frame mean Y' 133 and 144.
- Tests run with `python3 -m unittest discover -s tests -v` from the repo root.

## Review Focus

1. **SDR clips in an HLG-input project** (screen recordings, Remotion renders, a second camera): the project input space applies to them too. Expected: their input space is corrected from `ffprobe`, and they are never graded with the look. Test in Task 2 (`role` = `graphic`) and Task 7 (input-space correction call).
2. **A face not found on the still** (back to camera, b-roll on V1, a dark shot). Expected: the on-camera item falls back to frame-mean targets with an issue, never crashes or grades from a zero box. Test in Task 5.
3. **An item covered by b-roll on a higher track for its whole length.** Expected: it is still graded (it may be uncovered by a later edit) but measured from its own source frame, not the composite still. Test in Task 8 (still export solos the item's track; see Task 7 `export_item_still`).
4. **Re-run after the user tweaked one of the skill's nodes.** Expected: the fingerprint differs, the item counts as hand-graded and is left alone. Test in Task 7.
5. **The feedback loop not converging** (a clip clipped in the source, a black frame). Expected: stop after 3 iterations, keep the best try, raise an issue with the numbers. Test in Task 5.

---

### Task 1: Resolve spike and template grade (scratch project)

Not test-driven: this verifies the API and produces two assets. Run it in a **scratch Resolve project** named `rvs-color-spike` with two copied clips (one HLG talking head, one SDR screen recording). Never in a user's edit.

**Files:**
- Create: `skills/video-color/scripts/spike_color.py`
- Create: `skills/video-color/assets/nodes_template.drx`
- Create: `skills/video-color/assets/house_look.json`
- Create: `skills/video-color/references/resolve-notes.md`

- [ ] **Step 1:** `spike_color.py` connects (via `rvs.connect()`), works only when the current project is named `rvs-color-spike`, and prints a pass/fail line for each check below.
- [ ] **Step 2: Template grade.** In the scratch project, by hand or with computer use: on one clip, make three serial nodes labelled `RVS Balance`, `RVS Look`, `RVS Vignette`. On node 3, add a circular window, inverted, very soft (softness ~ 30), with Gain lowered about 8% outside. Grab a still and export it as `.drx` (Gallery → Export). Save as `assets/nodes_template.drx`. Check by script: `Graph.ApplyGradeFromDRX(path, 0)` on the second clip gives 3 nodes with those labels (`GetNumNodes`, `GetNodeLabel`).
- [ ] **Step 3: CDL per node.** `TimelineItem.SetCDL({"NodeIndex": "2", "Slope": "1.05 1.0 0.95", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "1.03"})` changes node 2 only. Check with a still before/after (Step 6) and by looking at the Color page.
- [ ] **Step 4: Tone mapping.** Find which setting key actually stops highlight clipping under `davinciYRGBColorManagedv2`: try `colorSpaceOutputToneMapping` = `DaVinci` (with `colorSpaceOutputToneLuminanceMax` 100), and record whether `outputDRT` matters. Measure clip % of a white-wall still before/after. Record the key, values and the measured change.
- [ ] **Step 5: Input space per clip.** `MediaPoolItem.SetClipProperty("Input Color Space", "Rec.709 Gamma 2.4")` on the SDR clip; record the exact accepted string and that it works under managed colour.
- [ ] **Step 6: Stills.** `OpenPage("color")`, `Timeline.SetCurrentTimecode(tc)`, `Project.ExportCurrentFrameAsStill(path)`: note the time per still, and how to get one item's own picture when a higher track covers it (disable the higher tracks with `Timeline.SetTrackEnable("video", n, False)` on the fork and restore after; record if that works).
- [ ] **Step 7: Fingerprint.** `TimelineItem.ExportLUT(resolve.EXPORT_LUT_17PTCUBE, path)`: an untouched clip's export is the same file for every untouched clip with the same input space (hash it), and any node change alters the hash.
- [ ] **Step 8: Safety.** On a clip with Zoom and Position keyframes (made by hand), apply the template + `SetCDL`: the keyframes survive (bridge `timeline_keyframes`). Duplicate the timeline, grade the copy: the original's grade does not change (fork independence).
- [ ] **Step 9: Look values.** Tune node 2 (`RVS Look`) CDL on the HLG clip until its still is close to the Warm B reference numbers (Global Constraints). Save as `assets/house_look.json`:
  ```json
  {"name": "house-warm", "version": 1,
   "look": {"slope": [r, g, b], "offset": [r, g, b], "power": [r, g, b], "sat": s},
   "night": {"slope": [...], "offset": [...], "power": [...], "sat": s},
   "exposure_k": k}
  ```
  `exposure_k` is the exponent that maps a needed Y' ratio to a node 1 slope (`slope = (target / measured) ** k`), measured from two slopes. The night look: darker (slope ~ 0.55), slightly cool (blue up ~3%), saturation ~0.9.
- [ ] **Step 10:** Write `references/resolve-notes.md`: every check, pass/fail, exact strings and keys, timings. If Step 2 or 3 fails, write which call failed and how, and switch the plan to the baked fallback (one node, balance and look combined in one CDL per item) by noting it at the top of the file. Tell the user before continuing.
- [ ] **Step 11: Commit**
  ```bash
  git add skills/video-color && git commit -m "video-color: Resolve grading spike, node template, house look"
  ```

### Task 2: Format probe and item roles

**Files:**
- Create: `skills/video-color/scripts/probe.py`
- Test: `tests/test_color_probe.py`

**Interfaces:**
- Produces: `color_format(path: str) -> dict` with keys `transfer`, `primaries`, `matrix`, `bit_depth: int`, `hdr: bool`, `camera: bool` (cached by path + mtime in-process); `parse_ffprobe(data: dict) -> dict` (pure, does the work); `role(item: dict, fmt: dict, on_camera_keys: set[str], workdir: Path) -> str` returning `"on_camera"`, `"broll"` or `"graphic"`; `resolve_input_space(fmt: dict) -> str` (the Resolve input space string recorded in Task 1, e.g. `"Rec.2100 HLG"`, `"Rec.709 Gamma 2.4"`).

- [ ] **Step 1: Write failing tests** with recorded `ffprobe -show_streams -show_format -of json` dicts (no real files):
  - `test_hlg_iphone`: `color_transfer` `arib-std-b67`, `color_primaries` `bt2020`, tag `com.apple.quicktime.make` `Apple` → `hdr True`, `camera True`, `resolve_input_space == "Rec.2100 HLG"`.
  - `test_pq`: `smpte2084` → `hdr True`.
  - `test_sdr_prores_no_make`: `bt709`, codec `prores`, no make tag → `hdr False`, `camera False`, input space `Rec.709 Gamma 2.4`.
  - `test_unknown_transfer_defaults_sdr`: missing `color_transfer` → `hdr False`.
  - `test_role_graphic_under_generated`: an item whose path is under `<workdir>/generated/` → `graphic` even with a camera tag.
  - `test_role_graphic_no_camera`: SDR + `camera False` → `graphic`.
  - `test_role_on_camera`: key in `on_camera_keys` → `on_camera`.
  - `test_role_broll`: camera footage not on camera → `broll`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_color_probe -v`. Expect import failure.
- [ ] **Step 3: Implement** `probe.py`. `color_format` runs `ffprobe -v error -show_streams -show_format -of json <path>` and calls `parse_ffprobe`. HDR transfers: `arib-std-b67`, `smpte2084`. Camera = any of the make/model tags (`com.apple.quicktime.make`, `make`, `com.android.manufacturer`) present.
- [ ] **Step 4: Run** the tests. Pass.
- [ ] **Step 5: Commit** `video-color: format probe and item roles`.

### Task 3: Still measurements

**Files:**
- Create: `skills/video-color/scripts/stats.py`
- Test: `tests/test_color_stats.py`

**Interfaces:**
- Produces:
  - `pixels(still: Path, box: list[float] | None = None, size: tuple[int, int] = (96, 54)) -> list[tuple[int, int, int]]` (ffmpeg crop on the normalised box, area scale, `rgb24` raw).
  - `luma(rgb) -> float`, `hue_chroma(rgb) -> tuple[float, float]` (formulas in Global Constraints).
  - `region_stats(px: list[tuple[int,int,int]]) -> dict` with `luma` (mean Y'), `rgb` (mean), `hue`, `chroma` (of the mean colour), `clip_pct` (% with any channel ≥ 250), `black` (2nd-percentile Y').
  - `neutral_highlights(px, exclude: list[tuple[int,int,int]] = ()) -> dict | None`: mean colour + chroma of the brightest 10% of pixels whose own chroma ≤ 12; `None` when fewer than 20 such pixels.
  - `measure_still(still: Path, face: list[float] | None) -> dict` with `frame` (region_stats), `face` (region_stats or `None`), `background` (bright non-face region, region_stats or `None`), `neutral` (from `neutral_highlights`).

- [ ] **Step 1: Write failing tests.** Make PNGs in a temp dir with `ffmpeg -f lavfi -i color=c=#C5B3A6:s=192x108` and similar (skip the class when ffmpeg is missing):
  - `test_luma_formula`: `luma((197,179,166))` ≈ 181.9 (±0.1).
  - `test_skin_hue_warm_b`: `hue_chroma((197,179,166))[0]` ≈ 131.8 (±0.5); `hue_chroma((234,209,198))[0]` ≈ 122.7.
  - `test_yellow_is_above_138`: `hue_chroma((200,190,140))[0] > 138`.
  - `test_clip_pct`: a half-white (`#FFFFFF`) half-grey still → `clip_pct` ≈ 50.
  - `test_face_box_crop`: a still with a coloured rectangle at a known box; `measure_still(still, box)["face"]["rgb"]` matches that colour (±3).
  - `test_no_face`: `measure_still(still, None)["face"] is None`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_color_stats -v`. Fail.
- [ ] **Step 3: Implement** `stats.py`. `background` = frame pixels outside the face box (expanded by 50%) with Y' above the frame's 75th percentile.
- [ ] **Step 4: Run.** Pass.
- [ ] **Step 5: Commit** `video-color: still measurements`.

### Task 4: House look storage

**Files:**
- Create: `skills/video-color/scripts/look.py`
- Test: `tests/test_color_look.py`

**Interfaces:**
- Produces: `scale_look(cdl: dict, strength: float) -> dict` (moves every slope/offset/power/sat value from identity toward the look by `strength`; 1.0 = unchanged, 0 = identity); `BUNDLED: Path` (`assets/house_look.json`); `user_look_path() -> Path` (`$RVS_CONFIG_DIR/look.json`, default `~/.config/resolve-video-skills/look.json`); `load_look(workdir: Path) -> tuple[dict, str]` returning the look and where it came from; `set_look(workdir: Path, src: Path) -> Path`; `validate_look(d: dict) -> dict` (raises `ValueError` with the field name).
- Order in `load_look`: the look recorded for this video in `<workdir>/.edit/config.json` key `color_look` (a copy stored at `.edit/color/look.json`) → the user default → bundled. The first `apply` on a video copies the chosen look to `.edit/color/look.json` and records it, so later runs on that video always use the same look.

- [ ] **Step 1: Write failing tests** (temp dirs, `RVS_CONFIG_DIR` patched):
  - `test_bundled_when_nothing_set` → source `"bundled"`.
  - `test_user_default_wins_over_bundled`.
  - `test_video_copy_wins_over_user_default`: after `set_look` for the video, changing the user default does not change `load_look(workdir)`.
  - `test_set_look_updates_user_default_and_video`.
  - `test_validate_rejects_missing_look_slope` → `ValueError` naming `look.slope`.
  - `test_scale_look`: strength 0 → slope `[1,1,1]`, sat 1; strength 0.5 on slope 1.06 → 1.03.
- [ ] **Step 2: Run.** Fail.
- [ ] **Step 3: Implement** `look.py`. `config.json` is read and written as a dict, other keys untouched.
- [ ] **Step 4: Run.** Pass.
- [ ] **Step 5: Commit** `video-color: house look storage`.

### Task 5: Balance solving and checks

**Files:**
- Create: `skills/video-color/scripts/balance.py`
- Test: `tests/test_color_balance.py`

**Interfaces:**
- Consumes: `stats.measure_still` dicts (Task 3), the look dict (Task 4).
- Produces:
  - `TARGETS: dict` with the numbers from Global Constraints, keyed by `"on_camera"`, `"broll"`, `"night"`.
  - `next_cdl(cdl: dict, m: dict, kind: str, k: float) -> dict`: one feedback step on node 1. Exposure: all three slopes × `(target / measured) ** k`, where measured is face Y' (on camera, fallback frame mean) or frame mean Y'; per-step change clamped to 0.75…1.33; total slope clamped to 0.4…1.6. White balance: if `neutral.chroma > 6`, move each slope by half of the factor that would make the neutral mean grey (`grey / channel`), clamped to ±6% per step.
  - `solve(measure: Callable[[dict], dict], set_cdl: Callable[[dict], None], kind: str, k: float, max_iter: int = 3) -> tuple[dict, dict, list[str]]`: starts from identity CDL, loops set → measure → `checks` → `next_cdl`, returns (best CDL, its measurement, flags). Best = fewest failed checks, then smallest exposure error.
  - `checks(m: dict, kind: str) -> list[str]`: plain-words failures, e.g. `"face too dark (Y' 158, target 172-188)"`, `"skin looks yellow (hue 141°)"`, `"highlights clipped on 3.2% of the frame"`, `"face not found; balanced on the whole frame"`.
  - `drift(ref: dict, m: dict) -> list[str]`: face Y' ± 6, skin hue ± 4°.
  - `source_clipped(before: dict) -> bool`: `before["frame"]["clip_pct"] > 1` *and* the after-still is still clipped at slope ≤ 0.6 (the caller passes both).

- [ ] **Step 1: Write failing tests** with a fake measure function that models the pipeline as `Y' = base * slope ** (1/k_true)` and a colour cast:
  - `test_converges_to_face_target`: base face Y' 215, k 1.0 → final face Y' in 172–188 within 3 iterations.
  - `test_wb_corrects_cast_partially`: neutral (250, 240, 220) chroma > 6 → after solve, neutral chroma ≤ 6.
  - `test_no_face_uses_frame_mean_and_flags`: measurement with `face None` → targets frame mean, flags contain `"face not found"`.
  - `test_non_converging_stops_at_3_and_flags`: fake that ignores the slope → exactly 3 `set_cdl` calls, a flag naming the measured and target values.
  - `test_yellow_flag`: a measurement with skin hue 141 → `checks` contains `"yellow"`.
  - `test_night_targets`: kind `night`, frame Y' 140 → solved mean in 55–90.
  - `test_drift`: ref face Y' 180 / hue 125 vs 188 / 125 → one flag; vs 182 / 127 → none.
- [ ] **Step 2: Run.** Fail.
- [ ] **Step 3: Implement** `balance.py`.
- [ ] **Step 4: Run.** Pass.
- [ ] **Step 5: Commit** `video-color: balance feedback loop and checks`.

### Task 6: Context, decisions and night hints

**Files:**
- Create: `skills/video-color/scripts/decisions.py`
- Test: `tests/test_color_decisions.py`

**Interfaces:**
- Produces:
  - `NIGHT_WORDS = ("night", "evening", "dark", "tv", "television", "netflix", "bed", "bedtime", "lamp", "late", "midnight", "sleep", "couch at night")`.
  - `night_hints(start_s: float, end_s: float, transcript_lines: list[str]) -> list[str]`: lines from framing's `transcript.md` format (`MM:SS.ss-MM:SS.ss <setup> <text>`) overlapping the range ± 2 s that contain a night word (word-boundary, case-insensitive).
  - `template(units: dict) -> dict`: `{"units": {uid: {"items": [...], "role": ..., "night": bool (pre-set from hints), "hints": [...], "reason": ""}}, "reclassify": {}, "issues": []}`. A unit is one camera setup (on-camera, uid = framing setup id) or one b-roll item (uid = item key).
  - `validate(d: dict) -> dict`: `night` must be bool; `reclassify` values in `{"on_camera", "broll", "graphic"}`; each issue has non-empty `text` and `where`. Raises `ValueError` with the path of the bad field.
  - `merge(old: dict, new_units: dict) -> dict`: keeps `night`, `reason` for units whose `items` did not change.

- [ ] **Step 1: Write failing tests:**
  - `test_hint_found_in_overlapping_line`: `"02:41.00-02:45.00 B and then I watch TV"` with range 162–170 s → one hint.
  - `test_hint_ignores_far_lines` and `test_hint_word_boundary` ("tvos" does not match).
  - `test_template_presets_night_from_hints`.
  - `test_validate_rejects_bad_reclassify` and `test_validate_rejects_empty_issue_where`.
  - `test_merge_keeps_decision_when_items_same` and `test_merge_resets_when_items_change`.
- [ ] **Step 2: Run.** Fail.
- [ ] **Step 3: Implement** `decisions.py`.
- [ ] **Step 4: Run.** Pass.
- [ ] **Step 5: Commit** `video-color: decisions and night hints`.

### Task 7: Resolve grading layer

**Files:**
- Create: `skills/video-color/scripts/grade_resolve.py`
- Test: `tests/test_color_grade_resolve.py` (fake Resolve objects, as `tests/test_bridge_keyframes.py` does)

**Interfaces:**
- Consumes: the keys and strings recorded in `references/resolve-notes.md` (Task 1).
- Produces:
  - `NODE_LABELS = ("RVS Balance", "RVS Look", "RVS Vignette")`.
  - `ensure_tone_mapping(project) -> tuple[str, str] | None`: sets the setting found in Task 1; returns `(old, new)` when it changed, `None` when already on.
  - `fix_input_space(media_item, wanted: str) -> tuple[str, str] | None`: same contract for a clip's input colour space.
  - `grade_item(item, template: Path, look_cdl: dict) -> None`: `ApplyGradeFromDRX(template, 0)`, then `SetCDL` on node 2 from `look_cdl` (a `{"slope","offset","power","sat"}` dict: `look["look"]`, or `look["night"]` for night units), node 1 identity; raises `GradeError` when the node count or labels are wrong after applying.
  - `set_balance(item, cdl: dict) -> None`: `SetCDL` node 1 only.
  - `export_item_still(resolve, project, timeline, item, out: Path, solo: bool) -> Path`: playhead to the item's middle frame; when `solo`, disables higher video tracks first and restores them in a `finally`.
  - `fingerprint(item, tmp: Path, resolve) -> str`: sha1 of the 17-point `ExportLUT` file.
  - `hand_graded(item, fp: str, ours: dict[str, str], untouched: set[str]) -> bool`: `False` when `fp` is in `untouched` (default grade for its input space) or equals `ours[item_key]`; `True` otherwise.

- [ ] **Step 1: Write failing tests** with fakes:
  - `test_grade_item_applies_template_and_look_cdl`: the fake records `ApplyGradeFromDRX(path, 0)` then `SetCDL` with `NodeIndex "2"` and the look's slope as `"r g b"` strings.
  - `test_grade_item_raises_on_wrong_labels`.
  - `test_set_balance_touches_node_1_only`.
  - `test_ensure_tone_mapping_reports_change_and_noop`.
  - `test_fix_input_space_noop_when_equal`.
  - `test_solo_restores_tracks_on_error`: export raises → every disabled track is re-enabled.
  - `test_hand_graded`: untouched fp → `False`; our recorded fp → `False`; any other → `True` (covers Review Focus 4).
- [ ] **Step 2: Run.** Fail.
- [ ] **Step 3: Implement** `grade_resolve.py`. No logic beyond the calls; strings and keys from `resolve-notes.md`.
- [ ] **Step 4: Run.** Pass.
- [ ] **Step 5: Commit** `video-color: Resolve grading layer`.

### Task 8: `prepare` command

**Files:**
- Create: `skills/video-color/scripts/color.py`
- Test: `tests/test_color_cli.py`

**Interfaces:**
- Consumes: Tasks 2, 3, 6, 7; framing's `on_camera`, `item_key`, `group_setups`, `signature`, `helper_path`, `probe_frames`; bridge `Session`, `load_plan`.
- Produces: `units(plan: dict, workdir: Path, reclassify: dict) -> dict[str, dict]` (pure given probe results; setups from framing's `context.json` when its item keys match the plan, else regrouped with `group_setups`); files `.edit/color/context.json` (`timeline`, `units`, `items` with `clip`, `path`, `track`, `start`, `end`, `timecode`, `role`, `format`, `hand_graded`, `face`), `.edit/color/decisions.json`, `generated/color/before/<uid>.jpg`.

- [ ] **Step 1: Write failing tests** (plan dicts, monkeypatched probe and still export, as `tests/test_framing_cli.py` does):
  - `test_units_group_on_camera_by_framing_setups`.
  - `test_units_broll_one_unit_per_item_and_graphics_excluded`.
  - `test_prepare_writes_context_and_template` with night hints from a fake `transcript.md`.
  - `test_prepare_rerun_keeps_decisions` (uses `decisions.merge`).
  - `test_prepare_records_hand_edits_first`: unrecorded hand edits → `Session.sync` called before anything else, and it says so.
  - `test_covered_item_still_is_soloed` (Review Focus 3): an on-camera item fully covered by V3 → `export_item_still(..., solo=True)`.
- [ ] **Step 2: Run.** Fail.
- [ ] **Step 3: Implement** `color.py prepare --workdir`: status line, sync hand edits, classify, probe, export one before-still per unit (setup: middle of its longest item; b-roll: middle of the item) plus face probe on each on-camera still, write files, print one line per unit (`A  on_camera  5 items  face Y' 213  clip 4.1%`). Changes nothing in Resolve except the playhead and page (restored at the end).
- [ ] **Step 4: Run.** Pass.
- [ ] **Step 5: Commit** `video-color: prepare command`.

### Task 9: `apply` and `check` commands, review sheet

**Files:**
- Modify: `skills/video-color/scripts/color.py`
- Create: `skills/video-color/scripts/sheet.py`
- Test: `tests/test_color_cli.py`, `tests/test_color_sheet.py`

**Interfaces:**
- Consumes: everything above.
- Produces: `sheet.contact_sheet(rows: list[tuple[Path, Path, str]], out: Path) -> Path` (before | after per row, label burned in, 960 px wide per image); `generated/color/sheet.jpg`, `generated/color/REPORT.md`, `.edit/color/applied.json` (`{item_key: fingerprint}` and the look name/version).

`apply --workdir [--look PATH] [--strength 1.0]` order (`--strength` goes through `look.scale_look` on both the day and night CDL):
1. Sync hand edits; load decisions (validate); `--look` → `look.set_look`.
2. Read Inspector keyframes of the current timeline (bridge `timeline_keyframes`).
3. `begin_step("color")`.
4. `ensure_tone_mapping`; `fix_input_space` for every item whose probed space differs.
5. Per unit, skipping hand-graded and `graphic` items: `grade_item` on every item (night units get `look["night"]` on node 2); reference item = the before-still's item; `balance.solve` with `set_balance` + `export_item_still` + `measure_still` (face re-probed on each still); copy the solved node-1 CDL to the unit's other items; measure each and run `balance.drift`.
6. Keyframes compared with step 2; any loss → `abandon_step`, exit 2 with the clip names.
7. Write `applied.json`, after-stills, sheet, report.
8. `finish_step` with summary `"<n> setups, <m> b-roll graded (<night> night), <h> hand-graded left alone, look <name> v<version>; tone mapping <old>→<new>"`.
9. Issues (after the step is recorded): each flag, drift, hand-graded item, input-space and tone-mapping change, unconverged unit, each decisions issue. `where` = clip name + timecode in the new timeline.

Graphic items (screens): after step 4, export each one's still and compare with its before-still; a frame mean Y' change above 5 or new clipping is an issue (the project-wide changes must not alter screens).

`check --workdir`: step 5's measuring only, on the current timeline, prints flags, changes nothing.

- [ ] **Step 1: Write failing tests:**
  - `test_apply_order_and_summary` (fakes for Session and grade_resolve): `begin_step("color")` before any grading; `finish_step` summary matches the format above.
  - `test_apply_skips_hand_graded_and_graphics_and_raises_issue`.
  - `test_apply_abandons_when_keyframes_lost`.
  - `test_apply_abandons_on_grade_error` (no half-graded version recorded).
  - `test_apply_night_unit_uses_night_look`.
  - `test_apply_flags_changed_screen`: a graphic item whose after-still mean differs by 8 → one issue, and it was not graded.
  - `test_apply_rerun_regrades_only_own_items` (uses `applied.json`).
  - `test_contact_sheet_dimensions` (`ffprobe` on the output: width 1920, height = rows × 540).
- [ ] **Step 2: Run.** Fail.
- [ ] **Step 3: Implement** `apply`, `check`, `sheet.py`, and `REPORT.md`: per unit, the decision, before/after numbers (face Y', frame Y', hue, clip %), CDL values, flags; then hand-graded items left alone; then project changes.
- [ ] **Step 4: Run** `python3 -m unittest discover -s tests -v`. All pass (existing tests included).
- [ ] **Step 5: Commit** `video-color: apply and check commands, review sheet`.

### Task 10: SKILL.md and docs

**Files:**
- Create: `skills/video-color/SKILL.md`
- Modify: `README.md` (status line: `video-color` available), `docs/ROADMAP.md` (section 5 matches what was built: CDL nodes from a template, tone mapping, feedback loop, night variant, no `ApplyAutoColor`)

- [ ] **Step 1:** Write `SKILL.md` in the style of `skills/video-framing/SKILL.md`: frontmatter (name, a description with trigger phrases: washed out, too white, flat, colour grade, HDR looks wrong, warm look), requirements, workflow (status → prepare → decide → apply → look at `sheet.jpg` yourself → report), how to decide (`night`, `reclassify`, `issues`, with the reasons: night only for scenes meant to feel like evening/night; reclassify screens as `graphic`), the look in plain words with reasons (from the spec's "The look"), what it does to the timeline (fork, three labelled nodes, tone mapping and input spaces are project-wide and why, hand grades protected, keyframes checked), options (`--look`, `--strength`; night/day overrides are the `night` field in `decisions.json`), not handled (masks, relighting, HDR delivery). Never stop for approval.
- [ ] **Step 2:** `npx skills add` is not run here; check that `skills/video-color/SKILL.md` frontmatter parses (`python3 -c` reading the YAML block between `---` lines).
- [ ] **Step 3: Commit** `video-color: skill instructions and docs`.

### Task 11: Acceptance run on a real video

Not code. With the user's permission, on the user's current video:

- [ ] **Step 1:** Install the branch's skills locally (symlink as the other skills are installed) and run `status`, `prepare`, fill `decisions.json`, `apply` in the video folder, following `SKILL.md` exactly.
- [ ] **Step 2:** Open `generated/color/sheet.jpg` and check every row against the Global Constraints targets and anti-goals (no yellow, no white walls, no muddy faces, no jumps inside a setup, screens untouched).
- [ ] **Step 3:** Send the sheet to the user and point them to the new timeline. Their eye is the acceptance test. Fix what they find (look values in `assets/house_look.json` or targets), commit, re-run.
- [ ] **Step 4:** Open a PR from `video-color` to `main` only when the user asks.
