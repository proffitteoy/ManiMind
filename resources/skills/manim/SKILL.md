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
`duration_seconds` comes from the measured audio interval. Read
`storyboard_entry.worker_instructions.math_spec` before choosing animation APIs.
Derive missing implementation details from the approved definitions and repair
your own calculations. Report a precise missing source or timing input to the
orchestrator when it cannot be derived; do not invent facts or ask the user to debug code.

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
   Compute every mathematical point, edge, face and quantitative mark from the
   declared definitions and data. A construction example must have explicit
   formulas and parameters; a "schematic" label does not permit arbitrary data.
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

## Precision and executable checks

The storyboard skill defines `math_spec`: objects/sources, parameters and units,
display mapping, invariants, cross-shot continuity, numeric checks and approximation.
Keep these in the source as named constants/functions so that a repair can locate
the owning definition. Before adding objects to the scene, execute the planned
checks against the same functions/arrays that drive the drawing, using assertions
with the check ID, actual value, expected value and tolerance in failures. Test
initial, critical and final parameters; threshold animations also test both sides
of each event. Assertions must fail normally so the existing render feedback
returns the defect to this worker. Never catch and suppress them, test a separate
handwritten copy of the formula, or claim unexecuted checks passed.

Use one parameter for all coupled views. For delay coordinates, the waveform
markers and moving point both evaluate `(f(t), f(t+tau))`; retained traces use the
same evaluated samples. Changing seconds to phase requires the explicit scale
`theta=2*pi*t/T` and converted delay. Use equal screen units on every axis when
circles, angles or Euclidean distances matter. A declared 3D projection or graph
layout must state which metric claims it does not preserve.

For filtrations, keep the same points and compute the distance/event table once.
Distinguish edge threshold epsilon from intersecting-ball radius r; use the
declared complex convention for edges and faces. Derive barcodes/persistence
diagrams from that exact filtration and a specified coefficient field, never
from convenient hand-placed bars or independently randomized points. If a prior
shot supplies the data, preserve it rather than substituting a similar picture.

Sampling a curve, integrating an ODE or projecting a surface requires the
declared domain, sampling/method and defensible error bound. Mathematical
construction, numerical error and raster resolution are separate. Do not call
a finite sample an exact continuous object; do not use an unbounded visual
approximation where the claim depends on a critical event.

## Repair and handoff

Read the current candidate, exact render error and QA evidence. Make the smallest
change that fixes the failure while preserving the class name, backend,
mathematical meaning, visual contract and measured duration. Re-run the relevant
checks. Do not add voice synthesis, subtitles, playback acceleration or a new
rendering framework to bypass a failure.

Submit source, media and the evidence required by the current tool contract.
The harness checks execution and artifact integrity. Content choices and final
acceptance belong to the user; no independent AI visual veto or automatic content
rework follows worker success. Report only checks that actually ran.
