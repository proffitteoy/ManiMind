# ManiMind

New projects default to Chinese mathematical speech while preserving variable identities and English names. Set `speech_policy.math_language` to `zh-CN`; manifests without this field retain historical `en-US` math readings. Language and definition changes invalidate incompatible audio reuse. See the [migration notes](docs/中文数学口播迁移-2026-11-30.md).

Visual content and delivery belong to the user. The media harness checks execution, rendering and artifact integrity. Image-capable generation workers receive actual QA frames in render receipts; delivery has no independent model visual veto. New HTML shots omit the lower-left shot ID and lower-right source footer; source references remain in metadata. Existing videos are unchanged.

**Turn papers and notes into mathematical explainer videos, with review at every production milestone.**

[![CI](https://github.com/proffitteoy/ManiMind/actions/workflows/ci.yml/badge.svg)](https://github.com/proffitteoy/ManiMind/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](pyproject.toml)

English | [简体中文](README.zh-CN.md)

Primary, review and worker models can independently use an API or the locally
authenticated Codex CLI. See [model setup and limits](docs/getting-started.md#2-configure-model-services).

ManiMind is a local video-production workflow for mathematical explanations.
It helps research source material, write a continuous script, record narration,
build HTML / Manim / SVG shots, and assemble captions and a review video.
By default, you choose the narrative route, review the script, listen to the full
recording, and approve the final video. Technical storyboard and rendering checks
advance automatically. Visual content and delivery remain the user’s decision;
no model image judgement or automatic visual rework blocks delivery. Set
`MANIMIND_HUMAN_REVIEW=stepwise` for intermediate sample and batch reviews.

Narration now overlaps remote visual preparation by default (`MANIMIND_VISUAL_PREPARATION=1`): untimed plans, code drafts and SVG assets use the existing model route and request ledger. Local ASR starts after TTS exits; browser, Manim, FFmpeg and media checks share one local slot by default. Formal shots still require measured audio and full-take listening. Human manuscripts remain authoritative. Set preparation to `0` to disable it. The former `MANIMIND_STREAM_AUDIO` mode no longer starts prefix ASR or rendering for new takes; completed historical candidates remain recoverable. See [configuration](.env.example) and [architecture](docs/通用项目架构模板.md#配音期间的远程画面准备2026-11-30).

**Early-stage software.** Narration supports Chinese, English and mixed text,
with mathematical notation read according to the project's Chinese or historical English policy. Production currently targets local
Windows workflows. Offline CI runs on Windows and Linux; complete media
production on other platforms has not been validated. Model access, speech and
rendering tools require configuration.

New projects use Narrative-First: define the central question and communication goal,
research the sources, then choose or edit a proposed narrative route before script writing.
Writers and editors receive only the approved content and necessary conditions; independent
reviewers retain the research context. Existing project checkpoints keep their current flow.
See the [example manifest](configs/pipeline.example.json) and [workflow details](docs/制作质量流程.md#narrative-first2026-11-29).

Narration includes an independently reviewed sentence and pause plan before one
continuous take. Environment calibration selects speech settings; rendering and
model work have separate resource limits, and captions share the rendering pool.
A Rich live terminal keeps one fixed screen with part numbers, shot IDs and titles,
model waits, repair attempts and measured frame progress. Failures show their
location, observed limits, recovery instructions and diagnostic paths.
See the [configuration and measured scope](docs/运行性能优化-2026-11-29.md).

Human-edited Markdown scripts remain authoritative after import. The media harness
recovers execution failures through local integrity checks. Visual rework follows
explicit user feedback, while preserving the recording and unaffected media.
Caption timing can use verified ASR word boundaries without inventing human
confirmation. See the [incremental fixes and validation scope](docs/完整流程调试与增量修复-2026-11-30.md).

Media workers inline static checks after source edits and return actionable render summaries.
New media work follows write, render and submit; render receipts bind technical evidence and optional QA images to the current candidate. Extra inspection remains available. Evidence uses IDs and
bounded cursors; request timing and whole-work usage come from the ledger. Batched QA and
separate render/QA caches retain technical integrity checks. See the [implementation and measured scope](docs/运行性能优化-2026-11-29.md#媒体-worker-工具循环计量与渲染验证2026-11-30).

Targeted batch returns and optional transitions within measured pauses preserve the recording, captions and absolute shot timing. See the [workflow](docs/制作质量流程.md#用户逐镜返修与转场2026-12-01).

## What it gives you

- **A reviewable production process.** Inspect the script, full narration,
  and captioned review video. Intermediate sample and batch reviews are optional.
- **Different media for different explanations.** Use Manim for mathematical
  objects, HTML for explanatory cards and SVG for diagrams.
- **Progress you can resume.** A persistent LangGraph workflow records production
  state and approvals. Return a specific shot for repair while keeping unaffected
  work and the approved recording.
- **Evidence beside the result.** Keep source references, generated code,
  versioned assets, request records and review reports with the project.

```mermaid
flowchart LR
    Brief[Creative brief] --> Sources[Papers and notes]
    Sources --> Research[Research and content selection]
    Research --> Narrative[Choose and approve a narrative route]
    Narrative --> Script[Script and independent review]
    Script --> Audio[Full narration]
    Audio --> Shots[Storyboard and render queue]
    Shots --> Batches[Resource-aware rendering]
    Batches --> Review[Captions and final review]
    Review --> Delivery[Delivery]
```

Human approval gates separate production milestones. Independent AI review
checks mathematical and script content; it does not replace your mathematical judgment,
listening or viewing.

## Quick start: inspect an example

You need **Python 3.11+** and **Git**. Install from a source checkout; the current
workflow uses repository resources alongside the Python package. Installation
fetches a pinned public `Mathematician-Humanizer` dependency from GitHub.

```bash
git clone https://github.com/proffitteoy/ManiMind.git
cd ManiMind
python -m venv .venv
```

Activate the environment:

```powershell
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
```

```bash
# Linux / macOS
source .venv/bin/activate
```

Then, from the repository root:

```bash
python -m pip install -e ".[pdf,quality]"
python -m manimind.main doctor
python -m manimind.main work-plan configs/pipeline.example.json --all
```

The bundled example explains the Pythagorean theorem using an
[original teaching note](inputs/notes/pythagoras.md). `doctor` reports available
tools; missing media tools are expected before production setup. `work-plan`
prints the proposed work. These commands do not call a model, download speech
weights, render video or create production approvals. They preview the workflow;
they do not produce a finished video.

## Make a video

Follow the [setup and production guide](docs/getting-started.md) to configure
text generation and review models, a narration backend with independent ASR, and the
rendering tools. Production sends source excerpts and review frames to the
configured model services; speech services receive narration text as applicable.
Check your provider configuration before starting.

Once configured, start the checkpoint-based terminal:

```bash
python -m manimind.main console configs/pipeline.example.json --session-id pythagoras-demo
```

The terminal pauses for review and accepts `continue`, `exit` or feedback.
Run the same command to reopen the project. The Python CLI reads environment
variables; it **does not automatically load `.env`**.

A [web console](frontend/manimind-console/README.md) and an optional Textual panel
are also available. Project state lives in `runtime/projects/<project_id>/`,
session evidence in `runtime/sessions/<session_id>/`, and media in
`outputs/<project_id>/`.

## Documentation

| Read this | For |
| --- | --- |
| [Getting started](docs/getting-started.md) | Models, speech, renderers, production commands and troubleshooting |
| [Documentation index](docs/README.md) | Current guides and clearly separated historical records; most detailed docs are in Chinese |
| [Architecture](docs/通用项目架构模板.md) and [canvas](docs/architecture.canvas) | Workflow, state ownership, versioning and recovery |
| [Resources](resources/README.md) | Skills, templates and their actual consumers |
| [Contributing](CONTRIBUTING.md) | Development setup, offline tests and pull requests |

## Help and contributions

For bugs, setup questions or suggestions, [open an issue](https://github.com/proffitteoy/ManiMind/issues).
Include your OS, command, relevant versions and a minimal reproducible example;
remove API keys and private source material from logs. Contributions are welcome,
especially reproducible bug fixes, documentation improvements and small examples.
The project is maintained by [proffitteoy](https://github.com/proffitteoy).

## License and acknowledgements

Original ManiMind code and documentation are [MIT licensed](LICENSE).
Bundled templates, fonts, Humanizer references and the sample research paper
retain their own licenses; see [Third-party notices](THIRD_PARTY_NOTICES.md).

Built with [LangGraph](https://github.com/langchain-ai/langgraph),
[LangChain](https://github.com/langchain-ai/langchain),
[Manim](https://github.com/ManimCommunity/manim) and
[Mathematician-Humanizer](https://github.com/proffitteoy/Mathematician-Humanizer),
with a selected card-wall template from
[AI_Animation](https://github.com/Unclecheng-li/AI_Animation).
