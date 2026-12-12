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

Keep private inputs in `inputs/YYYY-MM-DD_topic/`, one folder per video.
To use the same readable name for its output folder, set
`"runtime_layout": {"output_dir": "2026-12-05_拉普拉斯算子"}` in the manifest.
This selects a direct child of `outputs/` without changing the project ID,
checkpoints or request ledger. Without this setting, the output folder uses the ID.

Set `source_bundle.documents` to your files. `raw_material` supplies source
content; `focus_points` supplies the desired emphasis, `arrangement_guide` supplies
the user's main line and explanation order, and `reference` supplies supporting
evidence. Narrative planning, writing, editorial work and repairs receive the
current user brief separately from reference excerpts. A note intended to lead
the video should be marked `arrangement_guide`; placing it beside PDFs does not
by itself assign that role. Paths are relative to the
repository working directory. UTF-8 Markdown and plain text are supported;
PDF text extraction requires `.[pdf]`. Scans need separately prepared text.
See [PDF ingestion limits](../src/manimind/ingest.py).

Set `source_bundle.creative_brief.central_question` and `communication_goal`:
what question should the video answer, and what should viewers understand?
Research leads to proposed narrative routes; choose or edit one before writing
the script. New projects use this flow by default.

The example sets `speech_policy.math_language` to `zh-CN`. This reads
mathematical operations, relations and structures in Chinese while preserving
variable identities and English names. Old manifests without the field retain
`en-US`; changing the policy requires a matching spoken script and recording.
See the [migration notes](../src/manimind/models.py) before changing an
existing production. Written captions remain based on the original script.

Manifest segments are initial planning hints. Their estimated duration is not
an audio measurement or a production approval. Formal storyboarding happens
after the full recording and measured timing are available.

### Markdown and mathematical manuscripts

`full_narration` and imported `讲稿.md` are the written Markdown manuscript.
Use `$...$` for inline TeX and `$$...$$` for display TeX; `\(...\)` and
`\[...\]` are also accepted. For example:

```markdown
## A point on the circle

Let $x=\cos t$ and $y=\sin t$. Then

$$
\begin{aligned}
x^2+y^2 &= \cos^2 t+\sin^2 t \\
        &= 1.
\end{aligned}
$$
```

The raw manuscript, its TeX and Unicode character offsets remain unchanged.
Paragraphs and shot text ranges cannot cut inside a formula, including a
multiline block containing blank lines or Chinese labels. Formula extraction
includes both inline and display math without a fixed formula-count limit;
code literals and escaped delimiters are excluded. Imported manuscripts with
unclosed math stop before submission with the original character offset.

Speech is a separate derived view. The program removes heading/list markers,
emphasis and link destinations while retaining the heading text, prose, link
labels and code contents. Each complete formula receives one pronunciation
replacement and an independent audit using `speech_policy.math_language`.
For Chinese math speech, a single Latin variable such as `$k$` keeps the exact
letter `k` after removing the display delimiters; compound expressions still
require Chinese readings for their mathematical operations and relations.
Presentation syntax is never permission for a model to delete prose or skip a
formula. Keep screen-only production directions outside the narration.

The written manuscript can be reviewed in your Markdown editor.
Subtitles retain the written notation with presentation markers removed;
the Manim track typesets formulas, and SRT keeps a plain TeX representation.
Chinese formula labels require XeLaTeX, xeCJK and the configured Chinese font.
Long formulas remain whole; review their final size in the video.

Narration captions belong to the independent caption track. Shot code must not
draw a second narration subtitle layer. The caption scene clears its entire
layer between sentences, including animation wrapper groups. Caption composition
writes a temporary MP4 and replaces the visible output only after encoding
succeeds, so an interrupted render preserves the preceding video.

HTML charts use full-canvas coordinates by default. Explicit worker `#chart`
geometry takes precedence over export defaults; the exporter must not add a
second offset or clipping box.

Production HTML, SVG and Manim CE workers now apply a technical layout gate
before a candidate can pass inspection or submission. The host measures text
boxes on every exported frame, including frozen holds. Fully covered text under
separate opaque DOM panels or Manim rectangles is also checked. Text collisions covering
more than 25% of the smaller box, clipping below 98% visibility, and text in the
reserved caption band block when sustained for 0.3 seconds (half the duration
for shorter shots). Smaller intersections and brief transitions remain recorded
diagnostics. Missing, truncated or partial coverage cannot count as a pass.

Use one `MathTex` for a formula and its subscripts. For deliberately layered
typography, a small semantic group can declare `layout_overlap_group` in Manim
or `data-manimind-overlap-group` in HTML/SVG; the report retains that declaration.
Do not exempt the whole picture. The 1080-pixel stage reserves its bottom 240
pixels for the independent 192-pixel caption layer and 48-pixel bottom margin.

Layout reports bind the current source, media receipts and the instrumentation
source hash. Commit and reuse paths reject evidence from a changed detector,
including unchanged shots reused during a targeted repair. Whole-render caching remains enabled;
new Manim CE renders disable partial-animation caching so frame coverage is
complete. Final caption composition must pass full FFmpeg decoding and match
the caption duration within 0.25 seconds before replacing the previous output.

These checks do not certify mathematical meaning, arbitrary shape occlusion,
contrast, perspective or animation/narration correspondence. ManimGL is not
instrumented by the CE geometry hook. Historical receipts are not retroactively
new layout passes. Inspect crowded states, sentence transitions and measured
action timing in the actual captioned video; visual content remains your decision.

The storyboard formula directory combines research formulas and formulas from
the approved manuscript, with stable IDs and exact manuscript ranges. This
derived directory does not rewrite research evidence. Parser, manuscript or
reading changes invalidate matching derived receipts; historical media remain
on disk and do not automatically become an approval for the new version.

For local Windows VibeVoice production, the root launcher delegates to the existing
speech launcher and requires an explicit manifest. Running `./start.ps1` alone only
prints usage; it never resumes the previous video. Start with an offline check:

```powershell
./start.ps1 -Manifest configs/my-video.local.json -ReferenceAudio inputs/my-voice.wav -CheckOnly
```

Remove `-CheckOnly` to open the production console. Browsing and `-PlanOnly`
work without a reference WAV. The offline check and actual narration still
require the reference recording. Local `*.local.json` manifests and archived media stay out
of Git. See the [repository cleanup and archive record](../src/manimind/post_produce.py).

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
Chat Completions JSON mode also requires JSON to be requested in the messages.
The client adds an explicit JSON-object instruction when neither message
already mentions JSON, including narration prosody and its independent audit.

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
are in the [architecture](../src/manimind/llm_client.py).

All projects and processes now share an application-owned request pool, with
three active outer operations by default. CLI operations and HTTP transports
share this total; CLI slots do not claim to measure provider HTTP concurrency.
See [shared request admission](production-architecture.md#应用级共享请求准入)
for account/group mapping, rate settings, unknown reservations and explicit recovery.
An explicit CLI `turn.failed` capacity rejection with no generated output is
recorded as rejected and uses the existing bounded retry. Partial answers,
disconnects and unconfirmed failures retain the unknown-result protection.
CLI source-hash arguments are constrained to the current candidate SHA and
refreshed after edits; frame-image hashes retain their separate meaning. After
a new CLI shot passes inspection, the harness commits that technical candidate
without another model turn. Explicit user rework keeps its separate submit step,
and final human approval remains required.

CLI tool arguments use the host tools' JSON object schemas; the host performs
wire encoding. HTML workers can call `write_slots(css, markup, cue_code)` and
read or patch decoded slot text with `field="markup"`, `"css"` or `"cue_code"`.
Each edit still requires the current source SHA, a unique patch match, and
immediate validation. An exhausted worker stops further batch dispatch while
retaining completed evidence, so the same contract failure is not repeated
across every remaining shot.
Registered keyframes also expose `frame_index`: `read_frame` can resolve the
path and hash from this number while still checking the current source and
image evidence. A mistyped frame reference does not consume source-repair rounds.
Repeated identical CLI images share one attachment while retaining every history
reference. After a new shot passes technical checks, its source is held for frame
inspection and submission; further visual edits require explicit user rework.
`MANIMIND_BATCH_SIZE` also applies in essential review mode. With a value of `1`,
each shot is committed before the next starts, without adding a human checkpoint.
The CLI schema permits one state-changing tool call per turn; independent reads
can still be batched. Component diagnostics list every missing class in the
affected markup field, and CSS diagnostics locate each unscoped selector.
HTML component classes are read as parsed attributes, so whitespace around `=`
is accepted. CSS rules use `tinycss2`: descendant whitespace may include newlines,
and commas inside `:is(...)` or attribute strings do not split selector lists.
Every selector must still target a descendant of `#shot-content`; sibling escapes,
chassis IDs, imports and external URLs remain rejected. Composition components
must occur within the chart instead of elsewhere in the page.

New HTML receipts use compilation contract version 2. Each physical shot saves
`compilation-contract.json` with the template, component CSS, export bridge,
style settings and font hashes used for that export. Receipt and artifact hashes
bind this snapshot. Later installed assets do not change validation of that saved
shot. New generation and render-cache identities include the current compiler
and asset versions. Version 1 receipts keep their original slot validation and
byte-exact recomposition, including the existing full-style serialization variant;
their original live assets must remain available because those receipts predate
compilation snapshots. An unknown compilation version is rejected explicitly.
HTML frame sampling excludes the timeline endpoint even when floating-point
rounding puts the nominal frame count just above an integer; a genuine partial
last frame is retained. Explicit preflight fractions must still stay below `1`.

### Candidate evaluation and task context

Newly frozen shot work uses candidate protocol 1. Existing frozen work without
this field retains the low-level tools described above. To explicitly select
the old tools for a new work cycle, set `"candidate_protocol":"legacy"` in the
project's `execution-policy.json`; an active frozen work list is not changed.

The new model-facing tools are `evaluate_candidate(base_revision, input_ref,
spec_or_patch)`, `inspect_detail(evidence_id, selector)` and
`finish_candidate(candidate_revision, observation_refs)`. Evaluation saves an
immutable draft, compiles it, runs source checks, preflight, rendering and QA,
and delivers the current candidate's image evidence in one action. A static
failure retains the previous active candidate; the returned `draft:<hash>` can
be the explicit input to a subsequent patch. A wrong base revision is rejected
before changing files or rendering. A complete source remains available for
Manim/SVG and complex legacy HTML slots, with the same source and media checks.

For example, HTML content can use
`{"html":{"markup":"<svg viewBox='0 0 100 100'><circle cx='50' cy='50' r='10'/></svg>","css":"","cue_code":""}}`.
The host supplies `head`, `chart`, the selected card/container, timeline and
export bridge. Only local content, styles and cues are supplied by the model.
Alternatively, `math.objects` accepts literal Unicode formula/label text,
points, edges and string-cell tables. `math.actions` accepts timed display,
move, highlight and edge-path reveal. Unknown object/action fields fail
explicitly. TeX and more complex animation use the local-code/source extension;
the compiler does not silently convert or remove unsupported mathematics.

`inspect_detail` reads current or draft source, decoded HTML fields, registered
text evidence or a current `frame:N`. Source/field selectors accept
`:offset:length` and return `next_selector`, so a long candidate remains fully
readable. Finishing checks the candidate revision, media/report hashes and
references to images actually included in that model request. These receipts
record technical inspection; they never approve visual content or delivery.

A persisted validation or completed submission can be resumed in a new shot
generation when the coordinator explicitly authorizes the old artifact hashes.
The validation is checked against the current candidate before files needed by
the adapter are copied from the authorized prior generation directories. QA and
frame reads retain their original paths and hashes; restored validation can be
delivered to the next model decision without repeating its render. A completed
submission needs no new model decision. Missing authorization, changed old files
or conflicting new files block recovery and preserve the receipts. An unknown
render without persisted validation remains blocked.

After an evaluation's tool receipt has been durably settled, the worker may
start a fresh provider conversation from its current `ShotState`. The full
preceding provider transcript, including reasoning and tool results, is saved
under the worker's `provider-cycles/` directory. Pending tool chains are never
compacted. The new cycle retains the shot task, mathematical conditions,
current candidate, unresolved diagnostics, accumulated usage and current images;
it does not resend obsolete candidates, screenshots or fixed template sources.

An offline fixed-candidate test with identical source, render and frame checks
uses five model requests with the old tools and two with candidate protocol 1.
This is a deterministic call-count comparison, not a measured live-model
throughput, quality or billing improvement.

Set these explicitly: the current code's compatibility defaults target a
third-party endpoint and particular model IDs. A copied `.env` with blank keys
or placeholder models is not a working model configuration. No provider is
contacted by `doctor` or `work-plan`.

During production, source excerpts and prompts are sent to the configured
model services. Media delivery uses local technical integrity checks. A worker
may inspect candidate frames through an image-capable model route; this is
separate from your final viewing decision. External speech services receive
narration text. Use material you are comfortable sharing with those services.
The request ledger reuses successful responses and stops on unknown outcomes;
see [制作质量流程](../src/manimind/production_control.py) for reconciliation and optional budget limits.

### Cumulative shot allowances

Existing projects have no new default shot cap. To set one, add `shot_budget`
to the project's `runtime/projects/<project_id>/execution-policy.json`:

```json
{
  "shot_budget": {
    "default": {
      "soft_outer_calls": 12,
      "max_outer_calls": 24,
      "max_no_progress_decisions": 8
    },
    "targets": {
      "s03": {"max_outer_calls": 16},
      "s12": {"max_outer_calls": 32, "max_candidate_evaluations": 8}
    }
  }
}
```

These numbers are configuration examples, not measured optimal limits. Target
entries override the default fields. A shot's `work_lineage_id` is derived from
its project and shot ID. The request ledger retains its allowance across model,
session, candidate, code, production epoch and process changes. Reviewer calls
must set `request_task(..., lineage_target=shot_id)` or inherit the shot's active
scope; they then spend the same allowance. Audio and unrelated planning tasks
do not acquire a shot allowance merely by having a nonempty target.

The counters have separate units: `model_decisions`, `outer_calls`, `exec_calls`,
`transport_attempts`, and `candidate_evaluations`. The corresponding optional
limits use a `max_` prefix. `outer_calls` conservatively counts admitted attempts,
including rejected or unconfirmed attempts. A logical decision can have multiple
transport retries. `model_decisions` reserves a distinct logical decision before
execution; a blocked decision is not evidence of a provider response. The harness
keys it by the persisted conversation input, so recovery replay does not spend it
twice. `exec_calls` counts outer CLI executions, whose internal HTTP
requests may be unobservable. A transport cap requires explicit transport
observation; absent observations are reported separately and never filled with
an assumed true network count. Exact cached response reuse spends no new send.

The optional `budget` field inside a shot's default or target limit uses
`{"amount": 1.0, "currency": "CNY"}`. It requires configured prices and a finite
resource reservation, just like the project budget. Known costs and unresolved
reservations count together. Unknown historical costs block monetary admission;
they are not zero. Older ledger attempts are imported into the cumulative outer
count. Missing legacy decision/evaluation observations block a cap in those units.

`max_no_progress_decisions` stops a loop only when explicitly configured.
Verified source, render, inspection and submission stages, or a strict reduction
in the best known diagnostic constraints, count as progress. Changing a source
hash, rotating errors, successful reads or reopening the process do not reset
the streak. Progress and stop reasons persist in the same ledger. A coordinator
can use `failure_scope(error)` to separate a shot's exhausted allowance or
contract failure from route authentication/overload and project-wide input or
stop failures. Changing a limit requires a new production configuration cycle;
it does not rewrite any approval or spent count.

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

For separate dated production folders, set optional
`runtime_layout.output_dir` in the manifest, for example
`{"output_dir":"2026-12-07_勾股定理"}`. The directory must be a direct child
of `outputs/`; the immutable `project_id`, runtime state and request ledger keep
their existing identity. Omitting this setting uses the project ID as before.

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
configures an independent Whisper ASR command. Opening the console skips the
speech dependency imports and model-weight scan; speech preparation runs that
preflight before spoken-reading requests and synthesis. Use `-RefreshPerformance` to explicitly
recalibrate local CPU allocation. Narration supports Chinese,
English and mixed text: ordinary prose and English names are preserved, while
mathematical notation follows the project's `speech_policy.math_language`
(`zh-CN` in the example, `en-US` for historical manifests without the field) and
is independently reviewed before synthesis. Whisper automatically detects
language for each recognition segment; the original written script remains the
subtitle source.
Changes to reading instructions invalidate the corresponding cached reading
receipt through the existing policy fingerprints; historical WAV files are
preserved and reuse is checked by the production workflow.

During narration, remote visual planning, code drafts and SVG preparation run
by default (`MANIMIND_VISUAL_PREPARATION=1`; set it to `0` to disable). These
untimed drafts are references for later work. Local ASR starts after TTS exits;
browser, Manim, FFmpeg and media checks share one local slot by default. Formal
storyboarding still requires measured audio and full-take listening. The former
`MANIMIND_STREAM_AUDIO` prefix-ASR/render mode is retired for new recordings.

Shot component quotes must be exact substrings of the written Markdown covered
by that shot, including the original LaTeX spelling. Failed component or math
contracts are reported together with each affected shot's exact text and ranges
to the existing planner repair loop. This feedback preserves the manuscript,
recording and valid shot bindings; it does not rewrite quotes or waive checks.
HTML shot planning receives the complete output contract before its first
request, including IDs, local times, chart/page/composition choices and source
quotes. A rejected response lists every shot's missing fields together with
that contract, while keeping the timing and exact-quote checks in force.

Setup and file checks do not validate a completed recording. See [本地声音路径](../src/manimind/tts.py).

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
are described in [制作质量流程](../src/manimind/production_control.py) and the existing adapters in
[src/manimind/tts.py](../src/manimind/tts.py).

## 5. Produce and review

```bash
python -m manimind.main console configs/pipeline.example.json --session-id pythagoras-demo
```

Production researches the material and pauses for a narrative-route choice.
After you choose or edit a route, it writes and independently reviews the script.
The default human stops are the route, script, full-take listening and final
viewing; technical storyboard and batch checks advance automatically. Set
`MANIMIND_HUMAN_REVIEW=stepwise` to add intermediate sample and batch reviews.
Imported Markdown scripts are user-authored and adopted locally.
For a new project, choose `使用已有讲稿`, enter the Markdown path and press the
same button to load it. In plain mode enter `使用讲稿 path/to/script.md`.
Both interfaces compute the absolute `path` and current `sha256` for the
`use_script` command. It snapshots the exact UTF-8 text, skips route selection and AI
writing/review, and waits at script confirmation without starting audio. The
same source file remains the editable working copy. Save changes, import them,
then confirm the script to begin audio; full listening and final viewing still
require user decisions.
In the plain terminal, `编辑讲稿` opens the last saved manuscript even while a
previous script run is marked running. On Windows it requests the editor
association, with Notepad as a fallback. Opening it does not import or approve
edits; imports still require an available submission action and matching version.

The plain terminal accepts `continue` / `继续`, `exit` / `退出` and `status` / `状态`.
Use `修改` followed by a space and your feedback to start a revision, for example
`修改 s05 标签太小`. Unrecognized input leaves the project unchanged.
At an audio review, `continue` records your listening confirmation. Use it
only after listening to the entire recording. Visual content and delivery remain
your decision. The media harness checks execution, rendering and artifact
integrity without automatic AI content vetoes or visual rework.

Close and reopen the same manifest to resume; `project_id` owns progress and
`session_id` groups execution evidence. Reopening or reading status does not
start generation. These commands help inspect or advance a project:

| Command after `python -m manimind.main` | Effect |
| --- | --- |
| `work-plan <manifest> --all --summary` | See the planned tasks and estimated sends. Omit `--summary` for full JSON |
| `plan <manifest> --session-id <session>` | Write a local plan snapshot without generation |
| `production-status <manifest> --summary` | See the current stage and any blocking request. Omit `--summary` for full JSON |
| `production-command <manifest> continue --session-id <session>` | Execute the currently authorized work until the next human stop |
| `rework-plan <manifest> --checkpoint final --shot <shot_id>` | Preview the affected scope of a shot repair |
| `production-realign <manifest> --session-id <session>` | Re-analyze and align the retained full recording |
| `trace <manifest> --session-id <session> --failed-only` | Inspect recorded failures |

Use `--help` on a subcommand for its options. CLI approval / return commands must
match the current checkpoint and version; do not fabricate approvals in JSON.
`finalize` continues delivery after final approval and reuses the locked WAV.
In the default automatic batch mode, final preparation and delivery revalidate
completed media that lack a saved technical batch check. Source/media integrity
and existing approvals must pass; this records only automatic technical checks
and preserves the user's final approval. Stepwise review still requires its
batch decisions.
The old `finalize --tts-provider` option is retired; it cannot switch or regenerate audio.

Captions and final delivery require valid measured timing bound to the current
WAV. Human-confirmed sentence boundaries take precedence; verified ASR word
boundaries can also supply caption timing without recording a human confirmation.
Markdown whitespace does not consume the visible-text caption cut budget; cuts
still require the same verified ASR word boundaries and content correspondence.
Whitespace-only runs remain layout advances without shaping an empty glyph run.
If alignment is incomplete, keep the recording and fix the timing; never
estimate subtitle timestamps from text length. When analysis is unavailable,
ordinary continuation retains its diagnostics; use explicit `production-realign`
to retry analysis of the retained recording.

At final review, return a single shot or submit per-shot feedback. Save this
example as `repairs.json`, replacing the shot IDs and feedback with your own:

```json
{
  "checkpoint": "final",
  "reason": "Apply the following per-shot feedback",
  "repairs": [
    {"shot_id": "shot-02", "reason": "Separate the overlapping labels"},
    {"shot_id": "shot-03", "reason": "Keep the moving point visible"}
  ]
}
```

Submit it with the existing command, using your project's manifest:

```bash
python -m manimind.main production-command configs/my-video.local.json return --payload repairs.json
```

Use actual shot IDs from your project's storyboard. Targeted repairs retain the
recording, captions and unaffected shots. Optional transitions use existing
measured pauses without shifting audio or captions; see the
[repair and transition workflow](../src/manimind/production_control.py).
Manim workers validate measured clip duration inside the candidate repair loop,
using the same one-second tolerance as composition. A mismatch returns actual
and expected seconds for a timing-only source repair before committing media.
For a measured Manim shot, a return entry can explicitly use
`{"kind":"timing_only","shot_id":"s05","reason":"Match the locked recording duration; preserve content."}`.
After the measured duration and required frame checks pass, Codex CLI timing
repairs commit the technical candidate without an extra model submission turn.
Ordinary visual repairs can still inspect before editing; final viewing remains
the user's decision.
Multi-shot batch feedback stays active until every requested shot has completed;
finishing the first batch does not clear instructions for the remaining shots.

## 6. Terminal workbench and optional API

The standard installation includes Textual 8.2.8. `console` opens the workbench
in an interactive terminal. `--panel` and the old `.[console]` extra remain
compatible. Add `--plain` for a text conversation without screen redraws;
pipes, `NO_COLOR` (including an empty value) and `TERM=dumb` select plain mode
automatically. A missing Textual installation also falls back to plain mode.

Browse stages without leaving the active run. F2 returns to the active stage,
F6 opens object history, and F8 switches light/dark themes. At 120 columns the
stage navigation is on the left; 80 columns uses a top selector; below 80 columns
objects use two rows. Feedback supports Chinese and multiple lines. Expand
the modification controls for manuscript editing/import, timing, targeted repair
and request reconciliation. Both terminals use the same controller and checkpoint
checks. In plain mode, `阶段 讲稿` and `历史 讲稿` inspect saved work.
After delivery, use `播放成片` to play the verified archive video or `打开归档`
to browse the package. Historical bills remain available under `请求列表`.

Ctrl+C during production requests a stop and waits for the owned process tree
to exit. Reopening reads checkpoints, receipts and the request ledger; it does
not send requests, re-record or approve anything. Details, event semantics and
verification limits are in the [workbench guide](console-workbench.md).

The independent local API exposes saved project state and production commands:

```bash
python -m pip install -e ".[api]"
python -m manimind.main plan configs/pipeline.example.json --session-id pythagoras-demo
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

The local API has production controls; keep it bound to loopback for this setup.

## Common problems

| Symptom | Check |
| --- | --- |
| Missing model key or unexpected provider | Export all model routes in the launching process; Python does not read `.env` |
| Codex CLI connection failure / SSE idle timeout | The CLI child receives discovered system HTTP/HTTPS proxies, including Windows proxy settings, while explicit proxy environment variables take priority. A terminal failure reports its actual message and retains transport evidence; an unknown result still requires reconciliation before retry. |
| Empty or damaged PDF text | Inspect the original, supply prepared text for scans, and report missing coverage |
| `PDF 转义兼容提示` | pypdf recovered nonstandard escape sequences. Repeated messages are counted per PDF extraction; other warnings and extraction failures remain visible. Check the extracted text against the source where needed. |
| Missing browser / FFmpeg / Manim | Set executable paths and inspect `doctor`; a Python install does not install these system tools |
| Audio cannot advance | Check full-take completion, independent ASR diagnostics, listening confirmation and measured timing separately |
| Stale approval or changed inputs | Read current status and review the new version; do not clear the ledger or reuse an old approval |
| `audit_unique_typed_checks_required` | Script reviewers receive the executable audit contract. Each `evidence_checks` entry needs a unique `name`, a `status` of `ok`, `block` or `missing`, and evidence. Editorial `type` checks do not replace these fields; a return recommendation still requires revision. |
| Unknown API outcome | Inspect the request evidence and reconcile it before another send; a timeout does not prove the provider did no work |
| `swiss_head_and_chart_required` | The required IDs belong to HTML elements inside `$.markup`. Worker diagnostics identify the element, current and expected ID, and its exact range in the saved JSON source. Top-level `head` / `chart` keys do not satisfy this check. Each source patch immediately reruns validation. |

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
