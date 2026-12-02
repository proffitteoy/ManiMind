# Setup and production

[English README](../README.md) · [中文 README](../README.zh-CN.md) · [文档索引](README.md)

This guide starts with a source checkout and the environment from the README.
Run Python commands from the repository root. The current production workflow
and terminal messages primarily use Chinese; detailed design documents are in
Chinese. The planning example is self-contained. Completing a video requires
model, speech and rendering setup below.

## 1. Prepare your material

Copy [configs/pipeline.example.json](../configs/pipeline.example.json) to a new
manifest and choose a new `project_id`. Reusing an ID reopens that project's
state. Use ASCII letters, digits, `_` and `-` for IDs.

Set `source_bundle.documents` to your files. `raw_material` supplies source
content; `focus_points` supplies the desired emphasis. Paths are relative to the
repository working directory. UTF-8 Markdown and plain text are supported;
PDF text extraction requires `.[pdf]`. Scans need separately prepared text.
See [PDF ingestion limits](../pdf/SKILL.md).

Manifest segments are initial planning hints. Their estimated duration is not
an audio measurement or a production approval. Formal storyboarding happens
after the full recording and measured timing are available.

For local Windows VibeVoice production, the root launcher delegates to the existing
speech launcher and requires an explicit manifest. Running `./start.ps1` alone only
prints usage; it never resumes the previous video. Start with an offline check:

```powershell
./start.ps1 -Manifest configs/my-video.local.json -ReferenceAudio inputs/my-voice.wav -CheckOnly
```

Remove `-CheckOnly` to open the production console when the project brief and
environment are ready. Local `*.local.json` manifests and archived media stay out
of Git. See the [repository cleanup and archive record](仓库整理与成片归档-2026-11-30.md).

## 2. Configure model services

The Python CLI does **not** load `.env`. Export variables in the process that
runs it. [.env.example](../.env.example) lists configurable fields; the optional
local-speech launcher explicitly reads `.env`.

Configure all three routes: primary text, independent review, and worker.
Choose model IDs supported by your endpoint. Independent review checks text and
mathematics; media delivery uses local integrity checks. For example, in PowerShell:

```powershell
$env:MANIMIND_MODEL_PROVIDER = 'openai'
$env:MANIMIND_MODEL_BASE_URL = 'https://api.openai.com/v1'
$env:MANIMIND_MODEL_WIRE_API = 'responses'
$env:MANIMIND_MODEL = '<text-model-id>'
$env:OPENAI_API_KEY = '<your API key>'
$env:MANIMIND_REVIEW_MODEL = '<text-review-model-id>'
$env:MANIMIND_WORKER_MODEL = '<worker-model-id>'
$env:MANIMIND_WORKER_API_KEY = $env:OPENAI_API_KEY
```

In Bash use `export NAME=value` for the same variables. Providers implementing
Chat Completions can use `MANIMIND_MODEL_WIRE_API=chat_completions`; verify their
structured-output, reasoning and tool support. Review and worker routes inherit
the primary base URL and wire API unless overridden. The review key falls back
to `OPENAI_API_KEY`; the worker key must be supplied explicitly. Separate routes
can use `MANIMIND_REVIEW_MODEL_BASE_URL`, `MANIMIND_REVIEW_API_KEY`,
`MANIMIND_REVIEW_MODEL_WIRE_API` and the corresponding `MANIMIND_WORKER_*` fields.

Alternatively, install Codex CLI and complete `codex login`, then choose
`codex_cli` independently for the primary, review and worker wire APIs. CLI routes
reuse the local provider and default model and need no model API key; mixed API
routes still require their own credentials. `MANIMIND_CODEX_PATH` selects the
executable, and `MANIMIND_CODEX_MODEL`, `MANIMIND_REVIEW_CODEX_MODEL` and
`MANIMIND_WORKER_CODEX_MODEL` optionally select CLI models.

The CLI runs one structured assistant turn in a read-only sandbox with native
execution, apps and MCP disabled; ManiMind retains all production tools and
approval control. Its requests use the same durable ledger and unknown-result
protection as API requests. Explicit per-response output-token caps block CLI
before sending because `exec` cannot enforce them. Details and evidence paths
are in the [architecture](通用项目架构模板.md#codex-cli-模型通道).

Set these explicitly: the current code's compatibility defaults target a
third-party endpoint and particular model IDs. A copied `.env` with blank keys
or placeholder models is not a working model configuration. No provider is
contacted by `doctor` or `work-plan`.

During production, source excerpts, prompts and review frames are sent to the
configured services. Use material you are comfortable sharing with them.
The request ledger reuses successful responses and stops on unknown outcomes;
see [制作质量流程](制作质量流程.md) for reconciliation and optional budget limits.

## 3. Install rendering tools

| Component | Used for | Setup |
| --- | --- | --- |
| FFmpeg | Encoding, previews and composition | Install `ffmpeg` and `ffprobe`; place them on PATH or set `MANIMIND_FFMPEG_PATH` to the executable |
| Node.js 22+ and Chrome / Chromium | HTML and SVG frame export | Run `npm ci` in the repository root; set `MANIMIND_CHROME_PATH` to the installed browser |
| Manim CE | Mathematical scenes and transparent caption track | Install `python -m pip install -e ".[render]"` with the [Manim system prerequisites](https://docs.manim.community/en/stable/installation.html) |
| LaTeX and fonts | Formula and Chinese text rendering | Install the tools needed by your chosen Manim backend, including XeLaTeX / dvisvgm where configured; verify Chinese font availability |

The HTML renderer has legacy Windows executable defaults. On a different
machine, set explicit paths rather than relying on them. `MANIMIND_NODE_PATH`,
`MANIMIND_MANIM_PATH` and `MANIMIND_PYTHON_PATH` can select installed executables.
Run `python -m manimind.main doctor` to inspect tool discovery. Availability is
not a test render and does not establish font, TeX or media quality.

ManimGL is optional. On Windows, `scripts/setup-manimgl.ps1 -Python python`
creates a separate project environment. Select it with
`MANIMIND_MANIM_BACKEND=manimgl` and, if needed, `MANIMIND_MANIMGL_PATH`.
CE imports `manim`; GL imports `manimlib`. Switching does not translate existing
scene code. The transparent caption stage still needs Manim CE.

## 4. Choose narration and independent ASR

Select `MANIMIND_TTS_PROVIDER` **before the recording stage**. The full approved
spoken script is recorded as one take; unsupported long-form backends stop
rather than splice unrelated takes together. Independent ASR is required for
recording diagnostics. TTS timestamps alone do not replace ASR or listening.

### Local VibeVoice and Whisper on Windows

The optional CPU setup uses an isolated environment and downloads roughly 7 GB
of pinned model files. This is separate from installing ManiMind. Long-form CPU
inference is demanding; plan for substantial RAM (the current setup targets
about 32 GB) and validate speed and voice quality on your own machine.

```powershell
.\scripts\setup-local-speech.ps1 -Python python
```

Prepare a reference WAV you have permission to use. Configure the launcher's
executable paths for your machine, especially if they differ from the legacy
Windows defaults:

```powershell
$env:MANIMIND_PYTHON_PATH = (Get-Command python).Source
$env:MANIMIND_FFMPEG_PATH = (Get-Command ffmpeg).Source
$env:MANIMIND_MANIM_PATH = (Get-Command manim).Source
$env:MANIMIND_CHROME_PATH = '<absolute path to chrome.exe>'
# Put the installed TeX tools on PATH too.
.\scripts\start-local-speech.ps1 -Manifest configs/pipeline.example.json -SessionId pythagoras-demo -ReferenceAudio C:/path/to/reference.wav -CheckOnly
```

The launcher reads `.env`, which overrides matching exported values; keep any
values in that file consistent. `-CheckOnly` checks local files and dependencies
without inference or model API calls. After it passes, run the same command
without `-CheckOnly` to open production. The launcher selects VibeVoice and
configures an independent Whisper ASR command. Narration supports Chinese,
English and mixed text: ordinary prose and English names are preserved, while
mathematical notation is converted to English readings and independently
reviewed before synthesis. Whisper automatically detects language for each
recognition segment; the original written script remains the subtitle source.
Changes to reading instructions invalidate the corresponding cached reading
receipt through the existing policy fingerprints; historical WAV files are
preserved and reuse is checked by the production workflow.

Setup and file checks do not validate a completed recording. See [本地声音路径](制作质量流程.md#本地长稿声音路径2026-11-27).

### Other narration backends

ElevenLabs uses `MANIMIND_TTS_PROVIDER=elevenlabs`, `ELEVENLABS_API_KEY` and
`ELEVENLABS_VOICE_ID`. It is a separate service from the LLM provider. Configure
`MANIMIND_AUDIO_TRANSCRIPT_COMMAND` with an actual independent ASR adapter:
a JSON argv array containing `{audio}` and `{output}`. Its JSON output must bind
the WAV SHA and real word times to the contract consumed by
`audio_quality.py` / `audio_timeline.py`; arbitrary transcript text is insufficient.

An optional Qwen service uses `remote_speech`, an existing HTTPS endpoint or
private loopback tunnel, and `MANIMIND_SPEECH_TOKEN_FILE`. The current remote
adapter rejects a complete script longer than 600 characters. Do not select it
for a longer recording. Service setup and all recording / alignment constraints
are described in [制作质量流程](制作质量流程.md) and the existing adapters in
[src/manimind/tts.py](../src/manimind/tts.py).

## 5. Produce and review

```bash
python -m manimind.main console configs/pipeline.example.json --session-id pythagoras-demo
```

The first production pass researches the material, writes and independently
reviews the script, then pauses for you. Later passes stop for full listening,
storyboard and sample-shot review, batch review and final viewing. The terminal
accepts `continue` / `继续`, `exit` / `退出`, or concrete feedback. Its `continue`
at an audio review records your listening confirmation: use it only after
listening to the entire recording.

Close and reopen the same manifest to resume; `project_id` owns progress and
`session_id` groups execution evidence. Reopening or reading status does not
start generation. These commands help inspect or advance a project:

| Command after `python -m manimind.main` | Effect |
| --- | --- |
| `work-plan <manifest> --all` | Inspect the proposed work without model calls |
| `plan <manifest> --session-id <session>` | Write a local plan snapshot, useful before opening the web console; no generation |
| `production-status <manifest>` | Inspect checkpoint, version and available actions |
| `production-command <manifest> continue --session-id <session>` | Execute the currently authorized work until the next human stop |
| `rework-plan <manifest> --checkpoint final --shot <shot_id>` | Preview the affected scope of a shot repair |
| `production-realign <manifest> --session-id <session>` | Re-analyze and align the retained full recording |
| `trace <manifest> --session-id <session> --failed-only` | Inspect recorded failures |

Use `--help` on a subcommand for its options. CLI approval / return commands must
match the current checkpoint and version; do not fabricate approvals in JSON.
`finalize` continues delivery after final approval and reuses the locked WAV.
Its old `--tts-provider` option is retired; it cannot switch or regenerate audio.

Complete, confirmed measured sentence timing is required for captions and final
delivery. If alignment is incomplete, keep the recording and fix the timing;
never estimate subtitle timestamps from text length.

## 6. Optional interfaces

For the Textual panel, install `.[console]` and add `--panel` to `console`.
For the web console:

```bash
python -m pip install -e ".[api]"
python -m manimind.main plan configs/pipeline.example.json --session-id pythagoras-demo
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

In another terminal:

```bash
cd frontend/manimind-console
npm ci
npm run dev
```

Open `http://localhost:3000/live?project_id=pythagoras-demo&session_id=pythagoras-demo`.
See the [frontend guide](../frontend/manimind-console/README.md) for API addressing
and project selection. The local API has production controls; keep it bound to
loopback for this setup.

## Common problems

| Symptom | Check |
| --- | --- |
| Missing model key or unexpected provider | Export all model routes in the launching process; Python does not read `.env` |
| Empty or damaged PDF text | Inspect the original, supply prepared text for scans, and report missing coverage |
| Missing browser / FFmpeg / Manim | Set executable paths and inspect `doctor`; a Python install does not install these system tools |
| Audio cannot advance | Check full-take completion, independent ASR diagnostics, listening confirmation and measured timing separately |
| Stale approval or changed inputs | Read current status and review the new version; do not clear the ledger or reuse an old approval |
| Unknown API outcome | Inspect the request evidence and reconcile it before another send; a timeout does not prove the provider did no work |

In the plain terminal, enter `帮助` for available commands, `请求列表` to list
unresolved requests, `请求详情 16` to inspect the recorded transport evidence,
or `请求对账 16` for guided reconciliation. You can claim an original provider
JSON response, confirm no execution, explicitly authorize a retry, or record
only a bill. Retry authorization requires typing `接受重复费用`; `返回` cancels.
Saving never sends a request or approves production. Historical unresolved
requests protect overlapping work from resends; they do not imply that the
current stage failed. The original `请求对账 <JSON path>` command remains available.

Source material, narration and generated code require human checking. Offline
CI validates contracts and recovery with fixtures; it is not an evaluation of
live mathematical accuracy, speech quality or final video quality.
