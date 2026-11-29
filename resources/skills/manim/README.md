# Manim instructions

`SKILL.md` is an original ManiMind description of the current scene worker
contract, covered by the root MIT license. It links to official Manim CE and
ManimGL documentation without copying their tutorial text or implementation.

On 2026-11-29 it replaced an adapted document credited to ericksun (孙自翔).
That legacy copy did not record a verifiable upstream URL, revision or license,
so it is no longer distributed in the current tree. This replacement does not
relicense the legacy text in Git history.

The third-party sync script rejects `-ManimSkillSource` to prevent accidental
restoration of the old copy. Maintain these instructions together with
`resources/prompts/roles/manim_worker.md` and `src/manimind/prompt_system.py`.

Small CE component functions and usage examples are kept in `components.py` and
`references/components.md`. Generation and repair prompts receive their source
so the worker can copy only the needed functions into its scene. The glyph-map
function adapts MF-Tools under its retained MIT notice; array and graph examples
use native Manim objects. Provenance and selection details are in `SOURCE.json`
and `licenses/`. These assets do not change the rendering workflow.
