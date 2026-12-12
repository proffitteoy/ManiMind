# ManiMind

**Turn papers and notes into narrated mathematical explainer videos.**

[![CI](https://github.com/proffitteoy/ManiMind/actions/workflows/ci.yml/badge.svg)](https://github.com/proffitteoy/ManiMind/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](pyproject.toml)

English | [简体中文](README.zh-CN.md)

ManiMind is a local production workflow for mathematical explanations: research
source material, choose a narrative route, write a continuous script, record
narration, render HTML / Manim / SVG shots, and assemble a captioned video.
You choose the route, approve the script, listen to the full recording, and
decide when the final video is ready.

## See it in action

[![A sine wave becomes a circle through delay embedding, with synchronized animation, formulas and Chinese captions](docs/assets/delay-embedding.gif)](docs/assets/delay-embedding.mp4?raw=true)

**How does a sine wave become a circle?** A 20-second excerpt from an actual
ManiMind video about speech and topology, delivered on December 1, 2026.
The GIF loops silently; [play or download the MP4 with narration](docs/assets/delay-embedding.mp4?raw=true)
(960 × 540, about 455 KiB). This is a production excerpt; the quick-start
example below uses a separate teaching note about the Pythagorean theorem.

## What it gives you

- **A narrative before a storyboard.** Start with a central question and a
  communication goal, research the sources, then choose or edit a proposed route.
  Scripts use Markdown with `$...$` inline math and `$$...$$` display math.
  Imported human scripts remain authoritative.
- **Continuous narration and measured captions.** Record the approved spoken
  script as one take. Independent ASR supplies timing evidence; captions retain
  the written script. New projects read mathematics in Chinese while preserving
  variable identities and English names.
- **Different media for different explanations.** Use Manim for mathematical
  objects, HTML for explanatory cards and SVG for diagrams. Remote visual drafts
  can be prepared during narration; formal shots use the measured recording.
- **Resumable production and targeted repairs.** LangGraph saves progress and
  approvals. Return individual shots with specific feedback while retaining the
  recording and unaffected media. Optional transitions fit existing pauses.
- **Your decision on the result.** Text and mathematical content receive
  independent AI review. The media harness checks execution, rendering and
  artifact integrity; visual content and delivery remain your decision.

```mermaid
flowchart LR
    Sources[Papers and notes] --> Research[Research]
    Research --> Narrative[Choose a narrative route]
    Narrative --> Script[Script and review]
    Script --> Audio[Full narration and listening]
    Audio --> Shots[Measured storyboard and rendering]
    Shots --> Review[Captions and final viewing]
    Review --> Delivery[Delivery]
```

By default, production pauses for the narrative route, script, full-take
listening and final viewing. Technical storyboard and batch checks advance
automatically. Set `MANIMIND_HUMAN_REVIEW=stepwise` for intermediate sample and
batch reviews. Primary, review and worker models can independently use an API or
the locally authenticated Codex CLI.

**Early-stage software.** Production currently targets local Windows workflows.
Offline CI covers Windows and Linux; full media production on other platforms
has not been validated. Models, speech, independent ASR and rendering tools
require separate configuration. The terminal and detailed docs primarily use
Chinese; narration supports Chinese, English and mixed text.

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
python -m manimind.main work-plan configs/pipeline.example.json --all --summary
```

The bundled example explains the Pythagorean theorem using an
[original teaching note](inputs/notes/pythagoras.md). `doctor` reports available
tools; missing media tools are expected before production setup. `work-plan`
prints the proposed work. Both `work-plan` and `production-status` accept
`--summary` for a short report and default to JSON. These commands do not call a model, download speech
weights, render video or create production approvals. They preview the workflow;
they do not produce a finished video.

## Make a video

Copy [the example manifest](configs/pipeline.example.json), choose a new
`project_id`, and supply your source files, central question and communication
goal. Reusing an ID reopens that project's progress.

Follow the [setup and production guide](docs/getting-started.md) to configure
text generation and review models, a narration backend with independent ASR, and the
rendering tools. Production sends source excerpts and prompts to the
configured model services; external speech services receive narration text.
Check your provider configuration before starting.

Once configured, start the stage-based terminal workbench:

```bash
python -m manimind.main console configs/my-video.local.json --session-id my-video
```

Interactive terminals use Textual by default, with stage navigation, object details,
history and version-bound review actions. Confirm audio only after listening to the
entire take. Add `--plain` for the text conversation; redirected output, `NO_COLOR`
and `TERM=dumb` select it automatically. Reopening observes saved state; production
resumes only after an explicit action. The Python CLI reads environment
variables; it **does not automatically load `.env`**.

To start from your own Markdown, select `使用已有讲稿` or enter
`使用讲稿 path/to/script.md` in plain mode. Review the script before starting audio.
In plain mode, use `status` to check progress and `修改 s05 标签太小` to request
a change. Unrecognized input leaves the project unchanged.

For local Windows VibeVoice production, `./start.ps1` requires an explicit
`-Manifest` and reads `.env`; run `-CheckOnly` first as described in the guide.

Textual ships with the standard installation; `--panel` remains compatible.
See the [workbench guide](docs/console-workbench.md). Project state lives in `runtime/projects/<project_id>/`,
session evidence in `runtime/sessions/<session_id>/`, and media in
`outputs/<project_id>/`.

## Documentation

| Read this | For |
| --- | --- |
| [Getting started](docs/getting-started.md) | Models, speech, renderers, production commands and troubleshooting |
| [Documentation index](docs/README.md) | User guides, executable contracts and ablation evidence |
| [Resources](resources/README.md) | Templates, executable components and their actual consumers |
| [Instruction audit](docs/verification/agent-text-audit/report.md) | Preregistered ablation and executable repository checks |
| [Contributing](CONTRIBUTING.md) | Development setup, offline tests, pull requests and showcase maintenance |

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
