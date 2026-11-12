---
name: video-color
description: Grades a talking-head cut in DaVinci Resolve Studio with one warm house look. Reads each clip's real colour format and fixes the input space (HDR phone footage, SDR screen recordings), checks that output tone mapping is not hard-clipping highlights, then gives each camera setup one balance so cuts between its clips do not jump. The face is the focus and the warmest thing in the frame, walls come down to cream or grey instead of white and never sit much above the face, real blacks, gentle highlights and a light vignette, never yellow. Night scenes get their own cooler, darker variant. Measures stills before and after, flags drift and clipping, and leaves a before/after sheet to review. Produces a new timeline version through resolve-bridge. Runs on its own and leaves a report to review afterwards. Use when the user says the video looks washed out, too white, too bright, flat or yellow, the HDR looks wrong, the clips do not match, or asks for a colour grade or a warm look.
---

# video-color

Run this after `video-framing` (it reuses framing's camera setups when they match the timeline) and before `video-sound`. Requires the **resolve-bridge** skill installed next to this one (it finds it at `../resolve-bridge`, or set `RVS_BRIDGE`), the **video-framing** skill next to it too (or set `RVS_FRAMING`), plus `ffmpeg`, `ffprobe` and `swift` (macOS ships it; Apple Vision finds the face to measure). Resolve Studio must be open with the project loaded, and the project's colour science must be DaVinci YRGB Color Managed (`prepare` and `apply` stop with a message otherwise, changing nothing).

Run scripts as `python3 <this skill's folder>/scripts/color.py <command> --workdir <folder>`. Commands: `prepare`, `apply`, `check`.

The scripts measure and do the maths. **You make the judgement calls** (is this scene meant to feel like night, is this clip a screen). **Never stop to ask for approval.** The user reviews afterwards. A call you are unsure about still gets your best answer and the run continues; add it to the `issues` list in `decisions.json` (see *How to decide*), and `apply` turns it into a checklist issue. The `reason` fields only go into the report.

## Workflow

1. **Where are we.** `python3 <resolve-bridge>/scripts/rvs.py --workdir <folder> status`. Adopt the timeline first if nothing is tracked yet (see resolve-bridge).
2. **Prepare.** Changes nothing in Resolve's contents:
   ```bash
   python3 scripts/color.py prepare --workdir <folder>
   ```
   Classifies every video item as `on_camera`, `broll` or `graphic` from the file's real format (a graphic is anything made by a skill under `generated/`, or a file with no camera tags, such as a screen recording, that is not on camera; an on-camera item with no camera tags is still graded as on-camera footage, with a warning and an issue, because exports from other apps can drop the tags), groups the on-camera items into the camera setups, and exports one before-still per unit through Resolve's colour page. A unit is one camera setup or one b-roll item. Resolve's open timeline, page and playhead are put back afterwards. Graphics get a before-still too, so `apply` can check they were not disturbed.

   It writes:
   - `generated/color/before/<unit>.jpg`: one still per unit (`graphic-<key>.jpg` for graphics);
   - `.edit/color/context.json`: per unit and per item the format, the face box, the measured numbers, the hand-graded flags;
   - `.edit/color/decisions.json`: a template with every unit set to day (a re-run keeps decisions for units whose items did not change). A unit whose neighbouring speech mentions evening or night words starts with `night: true` and the matching transcript lines as `hints`; those hints come only from video-framing's `.edit/framing/transcript.md`, so without it there are none and every unit starts as day.

   It prints one line per unit and the number of items that already carry a hand grade: those are left exactly as they are. A warning names any on-camera item without camera tags; if it is really a screen or a render, reclassify it as `graphic`.
3. **Decide.** Look at every before-still and fill in `decisions.json` (see *How to decide*). Edits to `night`, `reason` and `issues` need nothing more. If you change `reclassify`, run `prepare` again before `apply` (decisions are kept); `apply` exits 2 and says so otherwise.
4. **Apply.** Needs Resolve open with the project loaded.
   ```bash
   python3 scripts/color.py apply --workdir <folder>
   ```
   Forks `<base>_vNN_color` through resolve-bridge (cuts, framing, titles and hand edits stay), then:
   1. checks the project's output tone mapping and turns it on if it was off;
   2. corrects each source clip's input space to what its file really is (a clip already read that way, including an untouched clip in a project whose input space matches, is left as it is; a file used by a hand-graded item is never changed);
   3. installs the look's LUT into Resolve's LUT folder as `resolve-video-skills/<name>-<hash>.cube` (named by its content, so an installed LUT is never overwritten);
   4. puts the three labelled nodes on every unit's items and sets the look on node 2 (the day look or the night look, per unit);
   5. solves node 1 per unit from measured stills (up to a few rounds) and copies the result to the unit's other items;
   6. measures the result and raises flags for every miss;
   7. checks that no Inspector keyframe changed.

   Then it writes `generated/color/REPORT.md`, `generated/color/after/*.jpg` and `generated/color/sheet.jpg` (one row per unit and per screen, before on the left, after on the right), records the step (archives the previous version, saves the project), and only then turns every flag and every entry of your `issues` list into an issue in `EDIT_CHECKLIST.md`, located by clip name and timecode. Tell the user the new timeline name, the issue ids and where the sheet and report are. Exit code 2 means an expected failure with a message (no timeline tracked, decisions out of date, keyframes changed, and so on); the step is then abandoned, the forked timeline stays in Resolve for inspection and the previous version stays current. Project-wide corrections already made (tone mapping, input spaces, the installed LUT) are kept, and the error message lists them.
5. **Look at the sheet yourself.** Open `generated/color/sheet.jpg` and read `REPORT.md`. Check the things numbers miss: skin that looks orange, grey or yellow; a wall that is still white or has gone dingy; a night scene that does not feel like night; a face that is not the focus (a wall far brighter than it); a cut between two setups that jumps. If something is wrong, fix your own decisions (a `night` call, a `reclassify`) and run `prepare` then `apply` again. Re-running replaces only the grades this skill made. Do not stop on a flag that only a person can judge; it is already an issue.
6. **Check any time.** `python3 scripts/color.py check --workdir <folder>` measures every unit on the current timeline as it is and prints the flags. It changes nothing in Resolve and records nothing (it does not record hand edits). It needs a current `prepare` and exits 2 if the timeline changed since. Use it after the user hand-grades something and you want the numbers.

## How to decide

`decisions.json`:

```json
{
  "units": {
    "A": {"items": ["..."], "role": "on_camera", "night": false, "hints": [], "reason": "bright kitchen, daytime"},
    "B": {"items": ["..."], "role": "on_camera", "night": true,
          "hints": ["01:12.40-01:19.00 B I was on the couch at night, scrolling."],
          "reason": "he says it is late evening and the lamp is on"},
    "V2@1500": {"items": ["V2@1500"], "role": "broll", "night": false, "hints": [], "reason": "street at noon"}
  },
  "reclassify": {"V3@900": "graphic"},
  "issues": [
    {"text": "Unit B graded as night from the script, but the window looks bright; check the call",
     "where": "S12_IMG_0412.MOV at 01:12.40"}
  ]
}
```

`units`, `items`, `role` and `hints` are filled by `prepare`; you set `night` and `reason`. Item keys are `V<track>@<start frame>`; `context.json` gives each item's clip name and timecode.

- **`night`**: `true` only for scenes meant to feel like evening or night (the script says so, a lamp is the main light, the speaker talks about the night). Everything else is day, however dim the room is. *The night variant is cooler and darker on purpose, so a daytime scene graded as night looks wrong in a way a missed night scene does not. A merely dim room should be lifted to the normal target, not made moody.* The hints are only hints: the transcript can say "night" about a scene that was filmed at noon. This is also how you override the detection either way: set `night` to `false` or `true` and re-run `apply`.
- **`reason`**: one line per unit, always. It goes into the report.
- **`reclassify`**: (run `prepare` again afterwards, before `apply`) only to correct a classification. Key is the item key, value is `on_camera`, `broll` or `graphic`. The usual case: a screen recording or a rendered clip that the script treated as camera footage should be `graphic`. *A screen already has the exact colours its maker chose; grading it makes the page look tinted and the text soft.* Graphics are never graded, only checked. A key that matches no item is ignored, so check it against `context.json`.
- **`issues`**: every call you are unsure about, with your best answer applied. `text` says what you decided and what a person should check; `where` is the clip name and timecode, for example `S04_IMG_1234.MOV at 00:14.00`. Both must be non-empty. They become checklist issues when `apply` finishes.

## The look

One look for every video, stored in `assets/house_look.json` and identical across videos. In plain words:

- **The face is the focus and the warmest thing in the frame.** The room sits a step behind: the wall may sit a little above the face in brightness, never far above it. *The eye goes to the warm, bright area, and in a talking head that must be the person. A sunlit wall cannot always be pulled below the face, so the target is a wall clearly below white and close to the face.*
- **Walls and background are cream or light grey, never pure white.** They keep their texture. *A white wall competes with the face and reads as washed out or overexposed.*
- **Gentle contrast with real blacks.** A dark T-shirt keeps depth, and highlights roll off softly instead of clipping. *Flat blacks look faded; clipped highlights look like a cheap phone video.*
- **Warmth in the midtones.** Whites stay near neutral. *Warm skin reads as healthy and friendly. Too much and everything turns yellow: skin looks jaundiced, white walls look dirty, greens go olive. Never yellow.*
- **Natural to slightly rich saturation on skin, calm elsewhere.** No teal-and-orange, no faded film. *The goal is a storyteller, not a filter.*
- **A light vignette** that pulls the eye to the face. *Visible only when looked for.*

How it is built: node 2 holds a soft-shoulder LUT plus a small CDL: a touch more red, a touch less blue, saturation 1.03 (the night variant swaps in its own CDL per unit); node 3 holds an inverted soft window that darkens the corners a little; node 1 is the node the scripts solve per unit, to bring the face to its target brightness. The numbers it must reach (face and frame brightness, how far the wall may sit above the face, skin hue range, a hue above which skin counts as yellow, how neutral whites must stay (near-white, low-colour areas outside the face are measured, including a cream or bluish wall, so a colour cast shows), how much clipping is acceptable, how far a clip may drift from its setup) are the `targets` in `house_look.json`. Each is checked on the real stills after grading, and a miss becomes a flag. The night variant has its own CDL and a darker target brightness; a night talking head still gets the skin-hue and yellow checks, and `apply` also flags a night scene whose brightest spots are not warmer than the rest of the frame (a lamp should glow warm).

## Options

| | Default | Option |
|---|---|---|
| The look | the bundled house look, or your saved default | `apply --look PATH` (a `.json` look; also becomes your default, and is copied into this video) |
| Strength | 1.0 | `apply --strength 0..2`, moves every look value from neutral toward the look; above 1.2 it warns that skin may turn yellow. Recorded in the step summary and the report |
| Night or day call | from `decisions.json` | the `night` field of the unit |
| Targets, exposure response | in the look file | `targets` and `exposure_k` in the look `.json` |

A video keeps the look it first used: the first `apply` copies it into `.edit/color/look.json`, so a re-run without `--look` never mixes two looks in one video. `--look` replaces it, and it also becomes your per-user default for new videos (`~/.config/resolve-video-skills/look.json`, or `$RVS_CONFIG_DIR`). A custom look is a copy of `house_look.json` with your own numbers and, if you want, your own `.cube` named in `lut` next to it.

## What it does to the timeline

- **Mode:** a fork. Colour only changes grades, so cuts, framing, titles and effects survive. It never moves a cut.
- **Nodes:** every graded item gets the same three labelled nodes from a template: `RVS Balance` (node 1, per-unit exposure and balance), `RVS Look` (node 2, the LUT and CDL) and `RVS Vignette` (node 3). A unit's items share one node-1 value, so cuts inside a setup do not jump.
- **Project-wide settings.** Two things are not per clip, so they also change older versions of the timeline; each change is listed in the report and becomes a checklist issue:
  - *Output tone mapping* (`outputDRT`). It must not be off: with it off, Resolve hard-clips HDR highlights, which is the usual cause of a white-wall, washed-out phone video. If it is already on, nothing changes; if it is off, `apply` sets it to `DaVinci`.
  - *Input colour space per source clip.* Read from the file, never assumed. HDR clips (HLG, PQ) get the matching HDR space. Clips with no HDR tag, such as screen recordings and rendered graphics, get Rec.709. *In a project whose default input is HLG, an SDR screen recording is misread as HDR: it comes out too bright with half the frame clipped.* This also fixes screens that look wrong. An untouched clip reads `Project`, which means the project's input space; when that is already right, nothing is written. A screen whose input space was corrected gets an issue and a before/after row on the sheet; any other screen whose appearance changed under these project-wide settings gets an issue too.
- **Hand grades are protected.** The skill stores a fingerprint of every grade it wrote (an exported LUT of the item's grade). An item counts as untouched only when its node graph is one node with no label and no LUT *and* its fingerprint is the untouched one (the fingerprint shared by most such plain items, at least two of them). It counts as this skill's only when its nodes are exactly `RVS Balance`, `RVS Look`, `RVS Vignette` *and* its fingerprint is the one this skill recorded. Everything else is hand-graded: left alone entirely, including its source file's input space (that setting is per source clip, so a misread file stays misread for every item using it), and it becomes an issue ("hand-graded clip left alone; check it matches the look"). If its input space looks misread, a second issue names the space to set by hand. The fingerprint cannot see windows or blur, so the node layout check is what catches those edits. Re-runs replace only the grades this skill made and the user did not change.
- **Keyframes:** before grading, the Inspector keyframes of the timeline are read; after, they are read again. Any difference abandons the step with the clip names (nothing is recorded, the previous version stays current). If the keyframes cannot be read at all, nothing is changed.
- **Graphics** (screens, rendered clips) are never graded.
- Details and limits of the Resolve calls are in `references/resolve-notes.md`.

## What gets flagged

Every flag is an issue with clip name and timecode, after the scripts have already tried to fix it:

- face or frame brightness, wall-over-face, skin hue or whites (a colour cast on a near-white wall) outside the targets after the solver's rounds ran out;
- highlights clipped. If the source itself is clipped, the flag says so (nothing to recover); the grade still tries its best;
- yellow skin, also on night talking heads;
- a clip that drifts from its setup's measured values (the light changed during the take);
- a night scene with no warm bright spot;
- hand-graded clips skipped, and a hand-graded clip whose source's input space was left as it is but looks misread; an on-camera item with no camera metadata; screens whose input space was corrected or that changed under the project-wide settings; every project-wide setting change (the tone-mapping issue is located by the timeline name); every entry of your `issues` list.

## Not handled yet

- Masks, relighting, skin smoothing, Magic Mask background defocus. A background cropping or grading cannot fix stays as it is.
- HDR delivery: the output is Rec.709 for a 1080p SDR delivery.
- Matching a different reference look from a still (use `--look` with your own numbers).
- Variable lighting inside one take (a cloud passing): drift is flagged, not graded away with keyframes.
- Fully automatic judgement of night versus day: you decide from the stills and script; the word hints are only a start.
- Colour and vignettes for b-roll beyond the same look at a lower target brightness.
