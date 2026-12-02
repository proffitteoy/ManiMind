# Contributing to ManiMind

Thank you for helping improve ManiMind. Small bug fixes, clearer setup
instructions and self-contained examples are useful contributions. Open an
[issue](https://github.com/proffitteoy/ManiMind/issues) to discuss a substantial
feature or workflow change before investing in a large rewrite.

## Development setup

Use a source checkout, Git and Python 3.11+. From the repository root, in an
activated virtual environment:

```bash
python -m pip install -e ".[dev,api,console,pdf,quality]"
# Example for a change to bootstrap / path handling:
python -m pytest -q -ra tests/test_bootstrap.py
```

Locally, run the tests for the changed modules and their direct callers first.
Use `python -m pytest -q -ra` for shared orchestration, state / request contracts,
dependency changes or changes that span multiple modules. Do not repeat a passing
full suite for the same code state. Documentation-only changes need relevant
link / example checks and `git diff --check`.

Tests use fixtures for external models and media. No model keys or speech
weights are required. Keep live smoke checks disabled for an offline run:
`MANIMIND_RUN_RENDER_SMOKE=0` and `MANIMIND_RUN_LIVE_SKILL_SMOKE=0`.
Local optional checks may skip when an external tool is unavailable.
CI uses Python 3.11 and Node.js 22:

- PRs limited to root READMEs, contribution / agent notes, license notices or
  `docs/` (except `docs/verification/`) skip Python tests and the frontend build.
  Skills under `resources/` or `pdf/` still run tests, including Markdown changes.
- Code PRs run the full offline Python suite on Linux. Windows runs bootstrap,
  execution-control, Codex CLI and crash-recovery tests once, covering paths,
  subprocess ownership and recovery without repeating the whole suite.
- The frontend build runs for PRs that change `frontend/manimind-console/` or
  the CI workflow. Frontend changes also run Python tests for the Web API /
  TypeScript contract.
- Pushes to `main` and manual runs keep the full Windows / Linux suites and the
  frontend build. Windows behavior outside the PR subset is checked there.

Path selection compares the PR merge commit with its target parent, including
deleted and renamed paths. Other paths conservatively run Python tests; path
detection failures fall back to running checks. Existing Python and frontend
check names remain available; irrelevant Python setup / test steps or the
frontend job are skipped.

For frontend work, use Node.js 22+ and run inside
`frontend/manimind-console/`:

```bash
npm ci
npm run build
```

The frontend build includes TypeScript checks; do not also run a separate type
check. Skip the local frontend build when no frontend code changed. Root
`npm ci` installs the separate HTML rendering helpers when needed; it is not
required for the offline Python suite. Live rendering, TTS and model evaluations
must be reported separately from fixture-based checks.

Run `scripts/verify-request-admission.py` only when unknown-result guards,
response caching, billing reconciliation or send persistence semantics change,
following the repository's request-admission skill. Changes limited to process /
path handling or documentation do not need Lean or mutation verification. Live
models, TTS, ASR and rendering are checked only when the task requires them.

## Make a focused change

Read [AGENTS.md](AGENTS.md), the [project constraints](docs/强前置条件约束.md)
and relevant code before editing. Keep orchestration in `src/manimind/` and
reuse existing renderers and adapters. Preserve the separation between project
state and session evidence. Preserve independent text/mathematical review and
the required human stops for route, script, full listening and final viewing.
Media checks cover technical integrity; visual changes follow user feedback.

Update the appropriate docs and examples when behavior changes. Keep the English
and Chinese READMEs consistent. Changes to module boundaries, state ownership or
external capability integration must also update the
[architecture document](docs/通用项目架构模板.md) and
[canvas](docs/architecture.canvas).

Do not commit API keys, private papers, voice recordings, runtime databases,
logs or full generated productions. The curated README excerpt documented below
is the media exception. For third-party additions, record the exact source,
revision, license and reason for inclusion; retain required notices. See
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Maintain the README showcase

Both READMEs use `docs/assets/delay-embedding.gif` as a silent, looping preview
and link to `docs/assets/delay-embedding.mp4` for narration. Relative links keep
the preview and video on the same branch. GitHub READMEs display the GIF inline;
the MP4 opens separately. Keep both files small and update both language versions
together. Full videos, reference voices, source material and runtime evidence
remain outside Git; `.gitignore` allows only this named MP4.

The current excerpt comes from the December 1, 2026 delivery of
`speech-topology-20261130`, at **00:52.260–01:12.340**: moving samples on a sine
wave trace a circle. It preserves the production animation, captions and
narration, without new synthesis or a speed change. The local source is
`outputs/speech-topology-20261130/final-with-captions.mp4`; it is not required
to clone or use the project. To regenerate from that source, with FFmpeg on PATH:

```bash
ffmpeg -ss 52.26 -i outputs/speech-topology-20261130/final-with-captions.mp4 -t 20.08 -map 0:v:0 -map 0:a:0 -vf "scale=960:-2" -c:v libx264 -preset slow -crf 23 -pix_fmt yuv420p -c:a aac -b:a 96k -movflags +faststart -map_metadata -1 -y docs/assets/delay-embedding.mp4
ffmpeg -i docs/assets/delay-embedding.mp4 -filter_complex "fps=10,split[a][b];[a]palettegen=max_colors=128:stats_mode=diff[p];[b][p]paletteuse=dither=sierra2_4a" -loop 0 -y docs/assets/delay-embedding.gif
```

When replacing the excerpt, check that its narration and visible material can
be shared, record the new source and time range here, and inspect the encoded
result. Verify duration, video/audio streams and file sizes with `ffprobe`;
check local Markdown links and `git diff --check` before submitting.

## Submit a pull request

Describe the concrete problem, resulting behavior and relevant validation.
Include reproduction steps for a bug and screenshots for a visible UI change
when useful. Say which live checks were not run. Keep changes scoped and split
substantial work into logical commits. Do not mix unrelated refactors with a
bug fix.

For a bug report, include your OS, Python / Node version, command and a small
reproducible input. Share only the diagnostic excerpts needed to reproduce the
issue, with secrets and private content removed.

Original contributions are made under the project's [MIT license](LICENSE).
Third-party material retains its own license. No separate contributor agreement
is currently required.
