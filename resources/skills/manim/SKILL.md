---
name: manim
description: Implement and repair a ManiMind mathematical scene using its assigned backend and measured audio interval.
---

# Manim scene work

These are original ManiMind instructions for `manim-generate` and `manim-repair`.
The worker contract is defined in `resources/prompts/roles/manim_worker.md` and
`src/manimind/prompt_system.py`. Use the assigned scene and existing rendering
tools; the project controls narration, captions and review.

## Inputs and output

Read `scene_class`, `render_backend`, `storyboard_entry`, `formula_catalog`,
`visual_beats`, `handoff_notes` and `visual_references`. The supplied
`duration_seconds` comes from the measured audio interval. If a mathematical
object or timing anchor is missing, return a specific blocker instead of
inventing it.

Return one complete Python source file with one Scene subclass whose name
matches `scene_class`. Do not wrap it in Markdown. In the worker tool flow,
write and validate the candidate through the assigned tools, then submit the
validated result. Stay within the assigned output and session paths.

| Backend | Import | Formula / creation APIs |
| --- | --- | --- |
| `manimce` | `from manim import *` | `MathTex`, `Create` |
| `manimgl` | `from manimlib import *` | `Tex`, `ShowCreation` |

Use only the assigned backend's API. Official references:
[Manim CE](https://docs.manim.community/en/stable/) and
[ManimGL](https://3b1b.github.io/manim/). No upstream implementation or tutorial
text is bundled in this instruction file.

## Build the scene

For CE, the supplied [component guide](references/components.md) and
[scene functions](components.py) cover glyph mapping, indexed arrays and directed
path highlighting, named variables, stack push/pop, graph weights and live
tracker numbers/sliders selected from the same upstream libraries.
Point-cloud fragments additionally cover ordered point reveals, explicit or
distance-based edges, triangle filling, planar neighborhoods and Rips growth.
Copy only the needed functions into the current scene file;
use native objects for GL. The existing worker still renders and reviews the
scene. Do not import a complete upstream plugin or install dependencies.

1. Verify the mathematical objects, equations and transformations against the
   approved source references. Keep object names and meanings consistent across
   visual beats; do not change the approved narration to fit a drawing.
2. Use the shared `configs/visual-style.json`, canvas and supplied local font
   paths. Keep labels legible, preserve the caption area and use native geometry
   for mathematical relationships. Do not download assets or install fonts.
3. Time every animation and pause against the measured interval. For an interval
   of 8 seconds, actions lasting 2 + 3 seconds leave 3 seconds of still time.
   If actions already exceed 8 seconds, shorten or simplify them. Add only the
   actual positive remainder; never force a minimum ending pause beyond the
   assigned interval. Keep the ending compatible with the next shot.
4. Create TeX objects during setup. Use `DecimalNumber` or update existing
   objects for changing values; creating `Tex` / `MathTex` inside an updater or
   `always_redraw` recompiles formulas every frame. Ordinary labels use `Text`;
   mathematical expressions retain mathematical typesetting.
5. Render with the existing worker tools and inspect actual frames and logs.
   Check object placement, clipping, formula meaning and measured duration.
   Source validation alone does not establish visual correctness.

## Repair and handoff

Read the current candidate, exact render error and QA evidence. Make the smallest
change that fixes the failure while preserving the class name, backend,
mathematical meaning, visual contract and measured duration. Re-run the relevant
checks. Do not add voice synthesis, subtitles, playback acceleration or a new
rendering framework to bypass a failure.

Submit source, media and the evidence required by the current tool contract.
Existing technical integrity checks and the user's delivery decision still
apply after worker success. Report only checks that actually ran.
