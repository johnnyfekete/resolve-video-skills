# video-color: design

> **Superseded (2026-11-15).** This describes the first design (colour-managed project, three `RVS` nodes, a bundled house look). The skill now puts a six-node log chain on every clip and uses the user's own look LUT; see `skills/video-color/SKILL.md` and `skills/video-color/references/resolve-notes.md`.

Status: ready for approval (builder check done 2026-11-12). Step 5 of the pipeline (after `video-framing`, before `video-sound`).

## Why

Talking-head videos shot on a phone in a bright room usually look washed out once they are in an editor. The typical case: HDR footage (iPhone HLG) converted to normal video with no highlight compression, so white walls go to pure white, everything else is pushed pale, and the face loses colour. Measured on the first real video: average brightness 174 and 195 (of 255) on two talking-head frames, where about 110 to 130 is normal for this kind of shot. That project's colour management had output tone mapping switched off (`colorSpaceOutputToneMapping = None`), which hard-clips highlights.

The user wants a **natural, warm grade that reads as a professional storyteller without looking filtered or boring**. `video-color` does that job the way a colourist would for a solo creator: correct conversion, consistent exposure per setup, one house look, checked with numbers and eyes.

## The look (decided with the user)

Reference: the shared visual identity of several creator channels the user likes, never named in the skill. Their common thread, which is the house look:

1. **The face is the brightest, warmest thing in the frame.** The room sits a step behind.
2. **Walls and background are cream or light grey, never pure white.** They keep texture.
3. **Gentle contrast with real blacks.** A dark T-shirt keeps depth; highlights roll off softly instead of clipping.
4. **Warmth in the midtones (skin), leaning slightly away from green**, so it reads warm and never yellow. Whites stay near neutral.
5. **Saturation natural to slightly rich on skin**, calm elsewhere. No teal-and-orange, no faded-film look.
6. **A light vignette** that pulls the eye to the face.

The user picked the stronger of two mockups ("Warm B"). Approximate numbers from that mockup, as a starting target only (8-bit, made from an already clipped still, so the real grade will have more highlight detail):

- Average frame brightness on a bright-room talking head: ~130 to 145 of 255 (from 174 to 195).
- Midtone warmth: red up ~6%, blue down ~5%, a touch of magenta (green down ~1%); highlights get about a third of that.
- Highlights mapped down: source white ends near 83% instead of 100%.
- Vignette: light, visible only when looked for.

The exact ffmpeg filter behind "Warm B", applied to an 8-bit Rec.709 still exported from Resolve (a reference for tuning, not the implementation):

```
curves=master='0/0 0.14/0.08 0.45/0.42 0.7/0.66 0.88/0.76 1/0.83',
colorbalance=rm=0.06:gm=-0.012:bm=-0.05:rh=0.02:bh=-0.025,
eq=saturation=1.03,
vignette=a=PI/7
```

Measured result: average brightness 174 -> 133 (living-room setup, 4:17) and 195 -> 144 (sofa setup, last frame). The user's only complaint was the clipped skin highlights (forehead, nose), which come from the clipped 8-bit source and are expected to recover when grading from the HDR original.

The user's red line: **it must not turn things yellow.** Skin must stay skin, whites must not go cream-yellow, greens must not go olive.

**This is the default house look for every video**, not chosen per video. It ships with the skill and is stored so a user can replace it with their own (see Options).

## Who decides

Same as `video-framing`: the skill runs to the end without stopping for approval. The agent makes the judgement calls, scripts do measuring and maths, every decision is written down with its reason, and anything a person should look at becomes an issue in `EDIT_CHECKLIST.md` with clip name and timecode in the new timeline.

## Goals

1. **Correct input conversion.** Read each clip's real colour format from the file (`ffprobe`: transfer, primaries, matrix, bit depth). HDR footage (HLG, PQ) gets a conversion to Rec.709 with highlight compression, not clipping. SDR footage is left as is. Never assume a phone or a format.
2. **Consistent exposure and balance per setup.** Clips from the same setup (same room, angle and light, reusing `video-framing`'s setup grouping) get one shared balance so cuts between them do not jump. Each clip is then measured against its group and corrected or flagged if it drifts (light changed during the take, clouds, etc.).
3. **The house look on everything on camera**, on top of the balance.
4. **B-roll follows the same warmth and look** (decided with the user), balanced on its own because it is shot in different light.
5. **Night/"fake dark" scenes:** b-roll meant to feel like evening or night (the user's example: watching TV), even if filmed in daylight, gets a night variant: darker overall, cooler room, the screen or lamp kept as the warm bright spot. Detected from the script/storyboard text for that scene (evening, night, TV, bed, lamp and the like) and the measured picture. Unclear cases get the agent's best call plus an issue.
6. **Verified, not guessed.** Before/after stills per setup and per b-roll shot, measured face brightness, wall/highlight clipping, skin hue. A contact sheet the agent looks at before finishing.

## Non-goals

- Masks, face tracking, relighting, Magic Mask background defocus, sky replacement.
- Screen recordings and generated graphics (Remotion clips, titles): no look, no warmth. Only a legal-range check so screens stay neutral and readable.
- Changing framing, cuts or timing.
- HDR delivery. Delivery is SDR Rec.709 (the project records delivery resolution; colour target is Rec.709 Gamma 2.4 unless the project says otherwise).

## Anti-goals: a failure even if it technically works

- **Yellow.** Skin going yellow or orange, whites going cream-yellow, greens going olive.
- **Pure white walls** or clipped foreheads on the delivered grade where the source has detail.
- Muddy, underexposed faces from pulling the room down too far.
- Visible jumps in colour or brightness on a cut between clips of the same setup.
- A heavy, "filter" look: crushed blacks, faded blacks, strong teal/orange, heavy vignette.
- Overwriting a grade the user made by hand in Resolve.
- Changing project settings other than the one highlight-compression setting (see Constraints).
- Grading screen recordings.

## Constraints

- All timeline changes through `resolve-bridge` (`begin_step("color")` fork, `finish_step`). Never touch the current or archived versions.
- **Highlight compression may be switched on project-wide** (decided with the user). Colour-management settings are per project, so turning on output tone mapping (e.g. `colorSpaceOutputToneMapping` from `None` to `DaVinci`) also changes how archived versions look. The user accepted this: archived versions getting softer highlights is fine. The skill records the old and new value in the step summary and adds an info issue, so the change is never silent. It does not change any other project setting.
- Inspector keyframes from `video-framing` (push-ins) must survive. `SetProperty` on a keyframed item wipes its keyframes; the builder must confirm grading calls (`SetCDL`, LUT, DRX, node graph) do not, and the bridge's keyframe check must pass after the step.
- Generic: works for any camera, any setup count, SDR or HDR, with or without a script.
- Resolve Studio 21.2 scripting API. What was verified on 2026-11-12 on the real project: `TimelineItem.GetNodeGraph()` works (`GetNumNodes`, `GetToolsInNode`, `GetLUT`), colour versions are readable, `Project.GetSetting()` returns all colour-management keys, `Project.ExportCurrentFrameAsStill` exports exactly what Resolve outputs (works after `OpenPage("color")` + `SetCurrentTimecode`). Not yet verified: `SetCDL`, `Graph.SetLUT`, `ApplyGradeFromDRX`, colour groups, timeline-level node graph, `ApplyAutoColor` quality.

## How it works (outline; details to the builder)

1. **Probe:** per clip on the timeline: colour format from `ffprobe`, role (talking head on V1/V2, b-roll, screen recording/graphic), setup (from `video-framing`'s grouping, or the same method), existing grade (anything beyond an untouched single node counts as a hand grade and is left alone).
2. **Measure the starting point:** export a still per setup and per b-roll shot from Resolve; measure face brightness (face position is already found by `video-framing`), highlight clipping, black level, skin hue, overall white balance.
3. **Decide:** per setup a balance (exposure and white balance to a fixed face target), per b-roll shot its own balance, the house look on top, the night variant where a scene calls for it. The agent writes each decision with its reason.
4. **Apply** on the forked timeline: input conversion with highlight compression, balance node, look node, vignette, the same order on every graded clip so a user can adjust any layer by hand. **Separate adjustable layers are strongly preferred** (decided with the user). Only if the scripting API truly cannot build or set them may the skill fall back to one baked adjustment per clip (balance and look combined, e.g. a generated LUT); it then says so in the step summary and adds an issue. The builder must try the layered route first and document why it failed before using the fallback.
5. **Verify:** export after-stills, measure again, check every target (face brightness band, no clipping where the source has detail, skin hue inside the natural range, same-setup clips within tolerance of each other, screens untouched). Fix and re-check, or raise an issue.
6. **Review sheet** for the user: before/after per setup and per b-roll shot, with the numbers, in `generated/color/`.
7. `finish_step` with a summary (setups graded, b-roll graded, night shots, clips left alone, issues raised).

## Re-runs and hand edits

- A clip with a hand grade is left alone entirely, including the input conversion, and gets an issue ("hand-graded, not touched; may not match its setup"). Builder's call, chosen because never overwriting the user's work outranks matching. Builder's call: anything beyond one untouched default node counts as a hand grade.
- Re-running `video-color` replaces only grades this skill made and the user did not change. Builder's call: the skill stores a fingerprint of every node it wrote (label plus values: CDL, LUT path, etc.) in its step data, and a node whose current values differ from the fingerprint counts as a hand grade.
- Hand edits to cuts or framing since the last step are recorded by `resolve-bridge` first, as always.

## Output for review

- New timeline `<base>_vNN_color`.
- `generated/color/`: before/after contact sheet(s) and a short report of every decision and its numbers.
- Issues in `EDIT_CHECKLIST.md` for: drift the skill could not fix, clips that clip in the source itself (nothing to recover), unclear night/day calls, hand-graded clips skipped, any project-wide setting change.

## Options

- `--look <path>`: replace the house look with the user's own (format left to the builder: a LUT, a `.drx`, or a parameter file). Builder's call: the choice is persistent, not per run. It is saved as a per-user default (the per-user config the roadmap describes) and recorded per video in the project's settings at the first colour run, so a re-run without the flag keeps the same look and one video never mixes two looks.
- `--strength`: scale the look (default as decided).
- `--night` / `--day <clip or range>`: override the night detection.
- Pace-style presets are not needed for colour.

## Testing

Unit tests for everything that is maths or decisions without Resolve (format detection, measurements, targets, night detection from scene text, drift checks), as in the other skills. One real run on the user's video as the acceptance test: the user looks at the contact sheet and the timeline.

## Left to the builder

- Exactly how highlight compression is set up (the project-wide tone-mapping setting is allowed; check the result on stills).
- How the house look is stored and applied (generated `.cube` LUT, `.drx`, CDL plus LUT), as long as it is replaceable and identical across videos.
- Exact measurement method for skin hue and face brightness, and the tolerances.
- Whether `ApplyAutoColor` helps as a starting balance or is skipped.
- Node structure and labels.

## Follow-ups (separate work)

- A pipeline runner skill that runs the steps with subagents.
- Magic Mask background defocus for clutter that neither cropping nor grading can remove.
