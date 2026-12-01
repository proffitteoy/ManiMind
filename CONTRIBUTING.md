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
state and session evidence, and keep independent review and human approval
mandatory.

Update the appropriate docs and examples when behavior changes. Keep the English
and Chinese READMEs consistent. Changes to module boundaries, state ownership or
external capability integration must also update the
[architecture document](docs/通用项目架构模板.md) and
[canvas](docs/architecture.canvas).

Do not commit API keys, private papers, voice recordings, runtime databases,
logs or generated media. For third-party additions, record the exact source,
revision, license and reason for inclusion; retain required notices. See
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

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
