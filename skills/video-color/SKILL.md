---
name: video-color
description: Grades a talking-head cut in DaVinci Resolve Studio the way a colourist works by hand, with the same six-node chain on every clip. The first node converts each clip from whatever its file was recorded in (iPhone HLG, HDR10, Apple Log, plain SDR, other camera log formats) into one log working space, so the same controls behave the same on every source; then come balance, contrast, saturation and your own look LUT, and a last node converts to Rec.709. No project colour management. Each camera setup gets one balance, measured on stills, so cuts between its clips do not jump; clips you graded by hand are never touched, and the other clips of the same setup get an exact copy of your grade. Night scenes use their own LUT and darker targets. Measures stills before and after, flags skin that looks yellow, grey or too dark, walls close to white, drift and clipping, and leaves a before/after sheet to review. Produces a new timeline version through resolve-bridge. Runs on its own and leaves a report to review afterwards. Use when the user says the video looks washed out, too white, flat or yellow, the HDR looks wrong, the clips do not match, asks for a colour grade or a look, or has graded a few clips by hand and wants the rest to match.
---

# video-color

Run this after `video-framing` (it reuses framing's camera setups when they match the timeline) and before `video-sound`. Requires the **resolve-bridge** skill installed next to this one (it finds it at `../resolve-bridge`, or set `RVS_BRIDGE`), the **video-framing** skill next to it too (or set `RVS_FRAMING`), plus `ffmpeg`, `ffprobe` and `swift` (macOS ships it; Apple Vision finds the face to measure). Resolve Studio must be open with the project loaded.

Run scripts as `python3 <this skill's folder>/scripts/color.py <command> --workdir <folder>`. Commands: `prepare`, `apply`, `check`.

The scripts measure and do the maths. **You make the judgement calls** (is this scene meant to feel like night, is this clip a screen, was this file really recorded in the format the script guessed). **Never stop to ask for approval.** The user reviews afterwards. A call you are unsure about still gets your best answer and the run continues; add it to the `issues` list in `decisions.json` (see *How to decide*), and `apply` turns it into a checklist issue. The `reason` fields only go into the report.

## Workflow

1. **Where are we.** `python3 <resolve-bridge>/scripts/rvs.py --workdir <folder> status`. Adopt the timeline first if nothing is tracked yet (see resolve-bridge).
2. **Prepare.** Changes nothing in Resolve's contents:
   ```bash
   python3 scripts/color.py prepare --workdir <folder>
   ```
   Classifies every video item as `on_camera`, `broll` or `graphic` (a graphic is anything made by a skill under `generated/`, or a file with no camera tags, such as a screen recording, that is not on camera; an on-camera item with no camera tags is still graded as on-camera footage, with a warning and an issue, because exports from other apps can drop the tags), reads the colour format of every source file, groups the on-camera items into the camera setups, and exports one before-still per unit through Resolve's colour page. A unit is one camera setup or one b-roll item. Resolve's open timeline, page and playhead are put back afterwards. Graphics and hand-graded items get a before-still too, so `apply` can prove they were not disturbed.

   It writes:
   - `generated/color/before/<unit>.jpg`: one still per unit (`graphic-<key>.jpg` for graphics, `hand-<key>.jpg` for hand-graded items);
   - `.edit/color/context.json`: per unit and per item the format, the input format it will be converted from, the face box, the measured numbers, the hand-graded flags;
   - `.edit/color/decisions.json`: a template with every unit set to day (a re-run keeps decisions for units whose items did not change). A unit whose neighbouring speech mentions evening or night words starts with `night: true` and the matching transcript lines as `hints`; those hints come only from video-framing's `.edit/framing/transcript.md`, so without it there are none and every unit starts as day.

   It prints one line per unit and the number of items that already carry a hand grade. A warning names any on-camera item without camera tags (if it is really a screen or a render, reclassify it as `graphic`) and any file whose input format was guessed (see *Input formats*).
3. **Decide.** Look at every before-still and fill in `decisions.json` (see *How to decide*). Edits to `night`, `reason`, `input` and `issues` need nothing more. If you change `reclassify`, run `prepare` again before `apply` (decisions are kept); `apply` exits 2 and says so otherwise.
4. **Apply.** Needs Resolve open with the project loaded.
   ```bash
   python3 scripts/color.py apply --workdir <folder> [--lut "<folder>/<look>.cube"] [--night-lut "<folder>/<night look>.cube"]
   ```
   Forks `<base>_vNN_color` through resolve-bridge (cuts, framing, titles and hand edits stay), then:
   1. makes sure the project is not colour managed (see *What it does to the timeline*);
   2. for a unit that holds a clip you graded by hand: copies that grade, exactly, onto the unit's other clips;
   3. for every other unit: puts the node chain on its clips, with the first node set to each file's own format and the look LUT on the `Look` node (the night LUT for night units), then solves `Balance` and `Saturation` on one clip from measured stills (up to a few rounds; a unit that already sits inside the targets keeps the template grade untouched) and gives the unit's other clips the same values;
   4. measures the result and raises flags for every miss;
   5. takes stills of every graphic and every hand-graded clip again and compares them with the ones from `prepare`: a hand-graded clip that looks different abandons the step;
   6. checks that no Inspector keyframe changed.

   Then it writes `generated/color/REPORT.md`, `generated/color/after/*.jpg` and `generated/color/sheet.jpg` (one row per unit, per hand-graded clip and per screen, before on the left, after on the right), records the step (archives the previous version, saves the project), and only then turns every flag and every entry of your `issues` list into an issue in `EDIT_CHECKLIST.md`, located by clip name and timecode. Open colour issues of an earlier run that this run does not raise again are closed as superseded, because the grades they describe were replaced. Tell the user the new timeline name, the issue ids and where the sheet and report are. Exit code 2 means an expected failure with a message (no timeline tracked, decisions out of date, a LUT that is not in Resolve's LUT folder, keyframes changed, and so on); once the fork exists the step is then abandoned, the forked timeline stays in Resolve for inspection and the previous version stays current. A project setting already changed is kept, and the error message names it.
5. **Look at the sheet yourself.** Open `generated/color/sheet.jpg` and read `REPORT.md`. Check the things numbers miss: skin that looks orange, grey or yellow; a wall that is blown to white or has gone dingy; a night scene that does not feel like night; a clip that jumps against the hand-graded clips next to it; a clip that looks strangely flat, dark or oversaturated, which usually means its input format is wrong. If something is wrong, fix your own decisions (a `night` call, an `input` format, a `reclassify`) and run `prepare` then `apply` again. Re-running replaces only the grades this skill made. Do not stop on a flag that only a person can judge; it is already an issue.
6. **Check any time.** `python3 scripts/color.py check --workdir <folder>` measures every unit on the current timeline as it is and prints the flags. It changes nothing in Resolve and records nothing (it does not record hand edits). It needs a current `prepare` and exits 2 if the timeline changed since. Use it after the user hand-grades something and you want the numbers.

## How to decide

`decisions.json`:

```json
{
  "units": {
    "A": {"items": ["..."], "role": "on_camera", "night": false, "hints": [], "reason": "bright kitchen, daytime"},
    "B": {"items": ["..."], "role": "on_camera", "night": true,
          "hints": ["01:12.40-01:19.00 B I was on the couch at night, scrolling."],
          "reason": "dark room, the TV is the only light"},
    "V2@1500": {"items": ["V2@1500"], "role": "broll", "night": false, "hints": [], "reason": "street at noon"}
  },
  "reclassify": {"V3@900": "graphic"},
  "input": {"V2@1500": "slog3-sgamut3cine"},
  "issues": [
    {"text": "Unit B graded as night from the script, but the window looks bright; check the call",
     "where": "S12_IMG_0412.MOV at 01:12.40"}
  ]
}
```

`units`, `items`, `role` and `hints` are filled by `prepare`; you set `night` and `reason`. Item keys are `V<track>@<start frame>`; `context.json` gives each item's clip name and timecode.

- **`night`**: `true` only for scenes meant to feel like evening or night (a dark room, a lamp or a screen is the main light, the speaker talks about the night). Everything else is day, however dim the room is. *A night unit gets the night LUT and is brought down to a much darker target, so a daytime scene graded as night looks wrong in a way a missed night scene does not. A merely dim room should stay a day scene.* The hints are only hints: the transcript can say "night" about a scene that was filmed at noon. This is also how you override the detection either way: set `night` to `false` or `true` and re-run `apply`.
- **`reason`**: one line per unit, always. It goes into the report.
- **`reclassify`**: (run `prepare` again afterwards, before `apply`) only to correct a classification. Key is the item key, value is `on_camera`, `broll` or `graphic`. The usual case: a screen recording or a rendered clip that the script treated as camera footage should be `graphic`. *A screen already has the exact colours its maker chose, and without project colour management Rec.709 passes straight through; grading it makes the page look tinted and the text soft.* Graphics are never graded, only checked. A key that matches no item is ignored, so check it against `context.json`.
- **`input`**: only when a file's format was guessed wrongly or not recognised. Key is the item key, value is a name from the table under *Input formats*. *The first node undoes the camera's encoding; told the wrong one, every later node works on wrong values and the clip comes out flat, dark or garish.* When you set it, the issue about the guess is not raised.
- **`issues`**: every call you are unsure about, with your best answer applied. `text` says what you decided and what a person should check; `where` is the clip name and timecode, for example `S04_IMG_1234.MOV at 00:14.00`. Both must be non-empty. They become checklist issues when `apply` finishes.

## The chain

Every graded clip gets the same six nodes in a row, from the template `assets/nodes_template.drx`:

| Node | What it does | Changes per clip |
|---|---|---|
| `CST >` | Color Space Transform from the file's own format into DaVinci Wide Gamut / DaVinci Intermediate | the input side, read from each file |
| `Balance` | brightness and balance: lift -0.058, gain 0.838, gamma +0.05 as the starting point | Offset, solved per unit |
| `Contrast` | contrast 1.056 around pivot 0.336 | never |
| `Saturation` | saturation 1.34 | solved per unit, between 1.2 and 1.6 |
| `Look` | your look LUT | day or night LUT |
| `< CST` | Color Space Transform to Rec.709 Gamma 2.4, with tone mapping | never |

*Why a transform first: once every clip is in the same log space, one stop of exposure or one step of saturation is the same change on phone HDR, SDR and camera log footage, so one balance and one look fit all of them. Why not let the project do it: with the transforms on the clip, a grade can be copied between clips and projects and means the same thing, and a screen recording needs no setting at all.*

The solver is cautious on purpose. A unit whose face, frame and skin colour already sit inside the targets keeps the template grade with no change, the same as copying one grade by hand. Only a miss is corrected, and only as far as the edge of the range: exposure with the `Balance` Offset (the same value on all three channels), a colour cast on near-white walls with a small difference between the channels (talking heads only, never b-roll or night), skin that is pale or too strong with `Saturation`. Contrast and the LUT are never touched.

The targets are in `assets/look.json`, measured on a hand-graded reference set: face brightness, frame brightness, how close to white the brightest part of the background may come, skin hue range, a hue above which skin counts as yellow (never yellow), skin colour strength, how much colour near-white walls may carry, how much clipping is acceptable, how far a clip may drift from its setup, and a much darker frame brightness for night. Each is checked on the real stills after grading, and a miss becomes a flag.

### The look LUT

The LUT is yours and is not part of this skill. It must be a LUT **made for DaVinci Wide Gamut / DaVinci Intermediate, input and output**: the `Look` node sits inside the log working space, so a LUT made for Rec.709 or for a camera's own log would be wrong there. It must be inside Resolve's LUT folder, and is named by its path relative to that folder, for example `My Looks/Film.cube`.

- `apply --lut REL` and `--night-lut REL` set the LUT for this video (stored in the video's `.edit/config.json` as `color_look_lut` and `color_look_lut_night`) and make it your default for new videos (`~/.config/resolve-video-skills/color.json`, or `$RVS_CONFIG_DIR/color.json`).
- Without the flags a video uses its own setting; a new video takes your default and keeps it.
- With no LUT configured the `Look` node stays empty and the run says so. The clips are then correct, neutral Rec.709 pictures with the balance, contrast and saturation above. With no night LUT, night units use the day LUT.

### Input formats

`prepare` reads every source file with `ffprobe` and picks the input side of `CST >` from it; nothing is assumed from the project.

| Name | Recognised by | Transform from |
|---|---|---|
| `hlg` | transfer `arib-std-b67` (iPhone HDR, Dolby Vision 8.4) | Rec.2020, Rec.2100 HLG |
| `pq` | transfer `smpte2084` (HDR10) | Rec.2020, Rec.2100 ST2084 |
| `rec709` | SDR transfer tags, or no colour tags at all (8-bit camera files, screen recordings) | Rec.709, Gamma 2.4 |
| `applelog` | a guess: an Apple camera file in Rec.2020 with no transfer tag | Rec.2020, Apple Log |
| `slog3-sgamut3cine`, `slog3-sgamut3`, `vlog`, `clog3`, `clog2`, `dlog`, `flog2`, `flog`, `nlog`, `logc3`, `logc4` | a guess: the format's name in a metadata tag | the camera's own gamut and log curve |
| `bmdfilm5`, `redlog3g10`, `goprolog` | never on its own: name it under `input` | the camera's own gamut and log curve |

A guess is applied and becomes an issue naming the clip, so a person checks it. A file that fits no row is treated as `rec709` and becomes an issue too. Most camera log files do not say what they are, so for those set `input` yourself when the user or the file name tells you the format. The table lives in `scripts/probe.py` (`INPUT_FORMATS`); adding a camera is one row.

## Options

| | Default | Option |
|---|---|---|
| Look LUT | this video's, else your default, else none | `apply --lut REL` (also becomes your default) |
| Night look LUT | this video's, else your default, else the day LUT | `apply --night-lut REL` |
| Night or day call | from `decisions.json` | the `night` field of the unit |
| A file's input format | read from the file | the `input` field in `decisions.json` |
| Targets and starting values | `assets/look.json` | edit a copy of the skill; the template's node values must match |

## What it does to the timeline

- **Mode:** a fork. Colour only changes grades, so cuts, framing, titles and effects survive. It never moves a cut.
- **Nodes:** every graded clip gets the chain above. A unit's clips share one `Balance` and `Saturation` value, so cuts inside a setup do not jump. Grades this skill's first design made (three nodes labelled `RVS Balance`, `RVS Look`, `RVS Vignette`) are replaced.
- **Project-wide settings.** The chain converts every clip itself, so the project must not: colour science must be *DaVinci YRGB* (not colour managed) and the timeline colour space *DaVinci WG/Intermediate*. If the project is set differently, `apply` switches it. *This changes every timeline in the project, older versions included: anything graded for a colour-managed project looks different afterwards.* The change is listed in the report and becomes a checklist issue, and so does every hand-graded clip or screen that looks different because of it. In a project already set this way, nothing changes.
- **Hand grades are protected, and they lead.** The skill stores a fingerprint (an exported LUT of the clip's grade) and the node labels and LUTs of every grade it wrote. A clip counts as this skill's only when its fingerprint and its nodes are still exactly what was recorded for it; a clip counts as untouched only when its node graph is one node with no label and no LUT and its fingerprint is the untouched one. Everything else is yours: it is never written, and stills from before and after prove the picture did not change. Your nodes may carry the same labels as the template; labels alone never make a grade this skill's.
  - **Your grade spreads within its own setup.** When a camera setup holds a clip you graded, the setup's other clips get an exact copy of that grade (exported from your clip and applied as a whole, extra nodes included) instead of a solved one. They are recorded as this skill's, so a later run replaces them again, from your clip as it is then. If a setup holds several hand-graded clips, the longest one is the source, and the others get an issue saying so. A clip of the setup recorded in another file format gets the solved chain instead, with its own input transform.
  - Copies are not checked against the targets (your grade is the look); a copy whose face brightness or skin hue differs from your clip gets an issue, because the light changed between the takes.
- **Keyframes:** before grading, the Inspector keyframes of the timeline are read; after, they are read again. Any difference abandons the step with the clip names (nothing is recorded, the previous version stays current). If the keyframes cannot be read at all, nothing is changed.
- **Graphics** (screens, rendered clips) are never graded.
- Details and limits of the Resolve calls, and how grade files are written, are in `references/resolve-notes.md`.

## What gets flagged

Every flag is an issue with clip name and timecode, after the scripts have already tried to fix it:

- face or frame brightness outside the targets after the solver's rounds ran out;
- skin that looks yellow, skin hue outside the range, skin that looks pale or grey, or too saturated;
- background close to white; a colour cast on near-white walls; highlights clipped;
- a clip that drifts from its setup's measured values (the light changed during the take), and a copy that drifts from the hand-graded clip it was copied from;
- an input format that was guessed or not recognised; an on-camera item with no camera metadata;
- a setup with more than one hand grade;
- a project colour setting that was switched, and every screen or hand-graded clip that looks different because of it; a screen that looks different for any other reason;
- every entry of your `issues` list.

## Not handled yet

- Masks, relighting, skin smoothing, Magic Mask background defocus. A background cropping or grading cannot fix stays as it is.
- HDR delivery: the output is Rec.709 for a 1080p SDR delivery.
- Matching a reference look from a still: grade one clip of each setup by hand instead and the skill spreads it.
- Variable lighting inside one take (a cloud passing): drift is flagged, not graded away with keyframes.
- Fully automatic judgement of night versus day: you decide from the stills and script; the word hints are only a start.
- Camera log formats that the file does not name: you set `input`.
