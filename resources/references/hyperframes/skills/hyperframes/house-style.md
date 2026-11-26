# House Style — ManiMind adaptation

The user-selected AI_Animation card-wall template is fixed for every composition. Read `configs/visual-style.json` and `resources/skills/html-animation/SKILL.md`; these define the warm paper, gold cards, ink ribbons, category colors and local fonts. No style, palette or typeface selection is needed.

This adaptation removes upstream preset menus and visual defaults at the user's request. The upstream HyperFrames rendering, composition and timing APIs remain available under the retained license.

- Use the current narration and measured audio duration to place visual beats.
- Build the final readable layout before adding motion. Keep labels near their objects and preserve their meaning across shots.
- Follow the card-wall paper, cream inner panels, gold borders and sticker components, including the selected template's gradients and shadows.
- Use the project's local fonts and configured text sizes. Long explanation belongs in narration.
- For the fixed HTML template, drive motion with the provided deterministic cue/tws bridge. Do not introduce ambient CSS playback or an independent clock.
- Keep technical rendering and validation references in `references/`; they do not select another visual theme.

See `docs/第三方整合.md` in ManiMind for source, pruning and adaptation records.
