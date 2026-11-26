# ManiMind

ManiMind 是一个面向数学科普动画生产的多 Agent 编排项目。输入论文和笔记，输出可审核的讲解脚本、分镜、Manim 数学动画、HTML 科普片段，以及后续配音、字幕、剪辑拼接所需的结构化产物。

仓库定位是“编排层”，不重写外部渲染引擎内部实现。
`ClaudeCode/` 仅作为可选参考源码包，其可复用编排能力已抽取到 `src/manimind/`。

## 当前架构要点

1. 预启动阶段加载文档与配置，检测工具链，注册能力路径。
2. 主 Agent 解析论文与笔记，产出研究总结、公式目录与项目状态。
3. 通稿经数学与语言复核后停等人工确认；配音试听并锁定句级时间轴后，再正式安排分镜和媒介。
4. 子 Agent 分别回写长期上下文和短期协作上下文。
5. 实际音频与逐秒画面检查通过后生成 AI 草案；人工审核确认后进入字幕、剪辑拼接。
6. 唯一风格固定为用户指定的 AI_Animation `shot-4-5_卡片墙越攒越好用.html`：暖纸、金边集换卡、彩色属性槽与贴纸。HTML、SVG、Manim 共用 `configs/visual-style.json` 和项目本地字体；数学仍由 Manim 精确渲染。
7. 实测音频 → coordinator 镜头表 → HTML worker 内容插槽 → 原样板与确定性 cue/tws 导出 → 实际 MP4 四关键帧/OCR/色板 → AI 逐镜审核 → 人工门禁。固定资源在 `resources/skills/html-animation/`；其他模板入口已移除。详见 [制作质量流程](docs/制作质量流程.md)。

## 目录结构

```text
ManiMind/
├─ AGENTS.md
├─ README.md
├─ docs/
├─ inputs/
│  ├─ papers/
│  └─ notes/
├─ frontend/
├─ configs/
├─ scripts/
├─ pdf/
├─ src/manimind/
├─ manim-worker-pov/
├─ tests/
├─ resources/
│  ├─ skills/html-animation/
│  ├─ skills/manim/
│  └─ references/hyperframes/
├─ runtime/
├─ outputs/
└─ logs/
```

## 输入素材放置

默认上传多份原始资料和一份重点笔记，使用 `source_bundle.documents` 分别声明 `raw_material` 与 `focus_points`。笔记决定重点和取舍，科学事实以原始资料为据；显式 documents 优先，旧字段仍兼容。示例见 `configs/pipeline.example.json`。

- 论文主文档放 `inputs/papers/`（支持 `.md/.txt/.pdf`）。
- 辅助笔记放 `inputs/notes/`。
- 在 manifest 里使用相对路径引用，例如：
  - `source_bundle.paper_path = "inputs/papers/my-paper.pdf"`
  - `source_bundle.note_paths = ["inputs/notes/outline.md"]`

## 初始化步骤

1. 初始化目录与占位文件：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\init-workspace.ps1
```

2. 第三方同步只刷新 HyperFrames 工具白名单与显式指定的 Manim skill：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\sync-thirdparty-assets.ps1 -DryRun
```

卡片墙模板、短规范、字体与来源已经固定，脚本不会清空或覆盖 `resources/skills/html-animation/`，也不会恢复其他主题。更新该风格须按 `SOURCE.json` 手工核对来源与原件 SHA256。HyperFrames 按白名单更新渲染参考，保留项目适配的风格规则；刷新前先 DryRun 核对。

3. 检查依赖：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\check-prerequisites.ps1
```

制作质量门禁在编排环境使用 NumPy；首次运行生产链路前安装 `python -m pip install -e ".[pdf,llm,quality]"`。Pocket 模型依赖继续使用独立解释器，不安装到编排进程。

## 关键约束

- 第三方资产统一放在 `resources/`，不再使用独立 `vendor/`。
- 长期上下文只写 `runtime/projects/<project_id>/`。
- 短期协作上下文只写 `runtime/sessions/<session_id>/`。
- 审核未通过不得进入后处理。

## 编排 CLI（新增）

首轮连续完成资料理解、内部研究、Humanizer写稿和复核，停在完整通稿；后续保留音频、分镜与代表样片、分批粗剪、最终成片停点。研究材料供AI内部使用，不自动打开调研成果页。关闭终端后保留状态；等待期间不调用模型。

简单终端：`python -m manimind.main console <manifest.json> --session-id <session>`。每完成一部分，执行子进程退出，自动打开本地成果页；终端只等待“继续”“退出”或修改意见。关闭后重开仍停在原处，等待时不调用模型。文字意见可直接写“第二段标签太小”，目标不明确时只询问具体段落；未确认代表样片不能批量制作。音频成果页说明试听与实测范围，输入“继续”记录本次听审，无需勾选或编辑JSON。原Textual高级面板保留为`console ... --panel`，仅此选项需要`.[console]`或隔离的Textual依赖。默认入口使用标准库。

正式配音将整篇已批准讲稿作为一个任务一次提交，返回完整WAV后再按后端实测时间戳对齐视觉段落。音频退回影响下一次完整录制，不抽换句子、不拼接不同候选。旧逐段/逐句音频不能作为整稿录制复用；不支持整稿的后端明确阻断，不自动切换服务。ElevenLabs整稿模式使用带字符时间戳的接口；自定义command后端须返回相同格式的实测对齐回执，不能按字数估时。

配音前新增独立“口播转换”part：转换API把数学书面式、英文词/缩写和数字转换为中文口播，独立审核API核对含义、音译、覆盖和重复遗漏；普通中文正文逐字保留。通过后整稿使用转换稿，不以静态发音字典替代该part。转换稿独立保存在项目`spoken-narration.json`，音频审阅页可查看。整轨生成后，实际ASR逐词转写与口播稿核对，另查局部赶速、公式长停顿、相邻LUFS、真峰值和重复平顶。`MANIMIND_AUDIO_TRANSCRIPT_COMMAND`配置实际转写工具的JSON命令参数，缺失时在生成前停止；TTS自带时间戳不充当ASR。

视频长度以最终自然配音的实测采样数为准。语速及其与参考声音的差异只作诊断，不强制匀速或为凑时长重抽声音；保留句内停顿，标点边界停顿不足时仅补静音，不拉伸发声波形。

费用控制由所有模型及付费TTS共用的持久化账本执行：逻辑任务最多两次实际发送，HTTP重试和内容修复共同消耗；重复执行复用响应；超时/断流等未知结果不自动重发。并发任务先原子预留再发送，未知费用不记为零。项目总预算可选，配置方法和状态生命周期见[制作质量流程](docs/制作质量流程.md)。

Humanizer引文位置由本地精确计算；汇总证据不合格时，流程复用已读材料和候选，在同一请求额度内补读完整主论文并修复。阅读覆盖和数学判断仍须实际核查，不由缓存自动批准。

所有结构化角色共用数据契约与自动修复，协议错误返回原角色，内容退回交写作者返修后重审。输入超量先无损压缩并共享重复内容，保持原预算；中断后按项目锁和原账本恢复。终端/API显示短故障说明，完整诊断留在会话日志，生命周期见[通用harness说明](docs/制作质量流程.md#通用-harness-收口2026-11-26)。

讲稿审核只检查正文，不要求尚未制作的分镜。讲稿页先显示本次停止原因和完整草稿，历史审核与内部诊断收在详情中；旧分镜退回意见不作为当前失败原因或通过回执。

语言编辑请求保留当前完整正文、原文窗口、数学审核和Humanizer任务；不重复携带写稿阶段的旧分镜与规划，使用紧凑JSON以遵守现有输入上限。

- `work-plan <manifest> --all [--output <json>]`：离线汇总全部阶段的发送次数、累计输入/最大输出和图片上限，不调用模型。
- `rework-plan <manifest> --checkpoint final --segment <id> [--shot <id>]`：只读预览具体返工目标、影响范围与生成额度；面板随选择即时展示。
- `production-status <manifest>`：读取检查点、下一轮工作与账本。
- `samples <manifest>`：在分镜检查点显式生成代表样片。
- `human-review <manifest> approve|return --checkpoint facts|script|audio|storyboard|batch|final`：批准或退回当前产物；视觉退回须指定 `--segment`，HTML可再指定 `--shot`。
- `timeline-update <manifest> <segment_id> <json>`：导入实测分块或人工句子/关键词标记；`human-review ... return --checkpoint audio --timing-only` 只退回时间标记，不重做声音。
- 音频批准需完整试听，确认发音、句间连贯、音色与语调；CLI使用`human-review ... approve --checkpoint audio --listened`，终端分别勾选四项。确认时间轴不等于确认声音自然。

生产质量 v2 的完整顺序、状态失效规则和验证限制见 [制作质量流程](docs/制作质量流程.md)。历史试制的“文件存在/时长接近”不能满足新门禁。

审核实际接收关键帧图片、必要图形源码和指纹，核对几何、填面、条形码与标签位置；源码只读范围限定在当前 outputs，超长会标记截断。未变逐镜审核可复用，最终汇总只接收短证据。显式配置的渲染器优先于全局 PATH，避免隔离环境被全局安装覆盖。

- `plan <manifest.json>`：生成标准项目计划。
- `context-pack <manifest.json> <role_id> <stage>`：生成角色上下文包。
- `context-pack ... --render-prompt-sections`：额外输出提示词分段渲染结果。
- `task-update <manifest.json> <task_id> <status> <actor_role>`：按状态机推进任务。
- `agent-message <manifest.json> <event_type> <role_id> <stage> --payload '{...}'`：写入 `worker.progress / worker.blocker / worker.result / review.decision` 结构化消息。
- `run-to-review <manifest.json>`：执行已获授权的有限工作，返回 `waiting_for_human`；不会穿透检查点自动跑完整片。
- 计划阶段先按正式讲稿配音，再分发视觉任务；worker 上下文重载时读取实测音频时长，覆盖旧估时。配音失败不会把分镜任务标记完成，非法实测时长会阻断分发。
- 原始资料按哈希缓存，研究按原文偏移分块完整覆盖；稿件复核取相关原文窗口并标记覆盖限制。最终审核发送真实关键帧、必要源码与事实，复用未变化镜头审核，不装入整篇论文或重复母版。
- 产物变化或缺失会使相应批准失效并阻断推进；显式退回后，只重做目标及直接依赖，不能自动扩大付费工作范围。
- `rerun <manifest.json> <runner_name> [--segment <segment_id>] [--shot <shot_id>]`：续跑当前已授权工作并复用结果；要修改已批准产物，先用有范围的`human-review return`提交反馈，不因重复命令购买新一轮生成。
- `rerun <manifest.json> plan --use-prepared-script`：核验并配音，保持已认可稿件不变。
- `rerun <manifest.json> plan --replan-visuals --script-only`：只重排视觉并复审，锁定旁白与公式。
- `review-video <manifest.json> --session-id <session>`：AI门禁通过后导出完整审阅MP4与SRT，不记录人工批准。
- `rerun <manifest.json> plan --script-only`：只运行全片通稿、分镜、数学审查、Humanizer 编辑与当前稿复核；停在配音前，不标记分镜生产完成。
- 分发中个别片段失败时，成功片段与失败原因仍写入审核证据；修复后可按片段重跑，失败证据不能用于放行。
- `trace <manifest.json> --session-id <session_id> [--stage] [--role] [--failed-only]`：查询会话级 LLM trace。
- `human-review <manifest.json> approve|return`：人工审核放行或打回。
- 人工批准必须基于当前会话成功生成的 AI 审核草案；输入论文、计划、脚本、渲染记录或媒体变化后，需重新执行审核，旧批准不能用于新版本。
- 审核草案保留脚本质量与退回建议；`evidence_checks` 核验已有结构化证据，人工听审与完整播放列入 `must_check`，交由 `human_reviewer` 最终确认。
- `finalize <manifest.json> --tts-provider powershell_sapi|command|f5_tts|noop`：审核通过后执行后处理并完成打包。
- 生产字幕使用确认后的句级时间轴，不按字数分配时间。视觉节拍从可信句子或关键词标记导出；缺标记时阻断，不伪造对齐。最终交付复用锁定WAV，不降级重新配音。
- `finalize` 会按分镜顺序读取每段的编排路由（`primary_worker_path`），对 HTML/Manim 代码对应片段渲染并合成视频：先输出媒介轨道（如 `html-segments-merged.mp4`、`manim-segments-merged.mp4`），再生成总片 `outputs/<project_id>/video/segments-merged.mp4`；若有真实 wav 配音会继续生成 `final-with-audio.mp4`。
- 若某个分镜在其路由媒介上无法得到视频片段，`finalize` 会显式报错 `missing_segment_videos:*`，不会静默跳过该段。
- `context-pack` 默认会阻断角色非法阶段请求；需要显式放行时使用 `--allow-disallowed-stage`。
- 三个命令支持 `--session-id`，并会把状态与事件日志落盘到 `runtime/projects/<project_id>/` 与 `runtime/sessions/<session_id>/`。
- 进度日志默认开启（stderr 输出），可用 `MANIMIND_PROGRESS_LOG=0` 关闭。
- F5-TTS 子进程日志默认实时透传（前缀 `[f5_tts]`）；可用 `MANIMIND_F5_LIVE_LOG=0` 关闭。

### F5-TTS 固定参考音频（项目内缓存）

默认约定把参考音频放在：

- `runtime/projects/<project_id>/voice/selena_reference.m4a`

这样参考音频不会暴露在仓库根目录。模型缓存也固定在项目内：

- `runtime/projects/<project_id>/voice/hf-cache/`

使用一键脚本触发 `finalize + f5-tts`：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\finalize-with-f5-tts.ps1 `
  -Manifest configs/max-function-review-demo.json `
  -ProjectId max-function-review-demo `
  -RemoveSilence
```

可选参数：

- `-ReferenceAudio`：覆盖默认参考音频路径
- `-ReferenceText`：提供参考音频文本（不填则自动转写）
- `-RefMinSeconds`：参考音频有效时长下限（默认 `28` 秒，不足会自动补静音）
- `-MaxTotalSeconds`：单次 batch 的参考+生成总时长预算（默认 `30` 秒）
- `-SessionId`：指定会话 ID
- `-HfCacheRoot`：指定已有 HuggingFace 缓存根目录（可复用本地已下载权重）
- `-PythonExe` / `-FfmpegExe`：覆盖本机工具路径

### 可选 ManimGL 环境

默认后端仍为 Manim CE。Windows 可创建独立环境后，在当前 PowerShell 会话显式选择：

```powershell
.\scripts\setup-manimgl.ps1 -Python python
$env:MANIMIND_MANIM_BACKEND = 'manimgl'
python -m manimind.main doctor
```

脚本只安装项目内 `manimgl_env/`，不改全局 Python；已有 GL 可执行文件也可通过 `MANIMIND_MANIMGL_PATH` 指定。配置默认读取根目录 `manimgl.yml`，可用 `MANIMIND_MANIMGL_CONFIG` 覆盖。仍需准备 FFmpeg、XeLaTeX、dvisvgm 和配置中的中文字体。非 Windows 可用 `python3 -m venv manimgl_env` 后在该环境安装 `-e '.[render-gl]'`。

GL 模式生成及修复 `manimlib` 代码，CE 模式使用 `manim`；中间媒体分别落在 `media/manimgl/` 与 `media/manimce/`。切回 CE 使用 `$env:MANIMIND_MANIM_BACKEND = 'manimce'`，切换不会自动转译既有源码，需重跑对应分镜及审核。

### 可选远程声音服务

本地只需标准库客户端；在已有 HTTPS 服务或私有 SSH 隧道可用后配置：

```powershell
$env:MANIMIND_TTS_PROVIDER = 'remote_speech'
$env:MANIMIND_SPEECH_BASE_URL = 'http://127.0.0.1:17666'
$env:MANIMIND_SPEECH_TOKEN_FILE = '<本机私有 token 文件路径>'
$env:MANIMIND_SPEECH_VOICE = 'Uncle_Fu'
python -m manimind.main run-to-review configs/pipeline.example.json --session-id remote-voice
```

客户端按不超过 600 字的片段请求 `/v1/audio/speech`，校验 SHA256 和非空单声道 PCM16 WAV；长讲稿拼回完整音频。`finalize` 也接受 `--tts-provider remote_speech`；显式选择远程声音后，服务失败会阻断流程，不以估时或无声成片冒充成功。可选配置有 `MANIMIND_SPEECH_MODEL`、`MANIMIND_SPEECH_INSTRUCTIONS`、`MANIMIND_SPEECH_TIMEOUT`（秒，默认 600）。

GPU 机器可在独立环境安装 `-e '.[speech-server]'`，准备兼容 CUDA 的 PyTorch、Qwen3-TTS 1.7B CustomVoice 本地权重，以及至少 32 字符且无空白的私有 token 文件，再启动：

```bash
python -m manimind.speech_service --model-path '<本地模型目录>' --cache '<项目语音缓存目录>' --token-file '<私有 token 文件>' --port 8766
```

服务只监听 GPU 机器的 `127.0.0.1`；隧道由维护者按已有连接建立，本仓库不保存账号、主机或 token。客户端拒绝重定向及非回环明文 HTTP。音频与回执按请求指纹缓存在 `outputs/<project_id>/audio/remote-speech/`，有效的同请求缓存会复用；回执和音频都纳入审核绑定。更换远端权重后应更新 `MANIMIND_SPEECH_CACHE_VERSION`（默认 `1`）以生成新音频；缓存命中不证明远端模型仍未变化，也不等于人工听审通过。

### Pocket TTS 本地中文旁白

**当前安装的Pocket中文适配器依赖短块独立生成，不满足整稿连续配音要求，已禁止用于正式整稿任务。** 下述隔离环境和短样本能力保留用于诊断；启动正式项目时不会将整稿拆开兜底，也不会自动切换到付费服务。

`MANIMIND_TTS_PROVIDER=pocket_tts` 使用本机 CPU，不需要配音 API key。中文接入使用上游列出的社区模型 [PocketTTS-ZH-6L](https://huggingface.co/hustfyb/PocketTTS-ZH-6L)，不是 Pocket TTS 默认的英文权重。当前适配固定 `pocket-tts==3.0.2`、`wetext==0.2.1`；模型 demo 的 tokenizer 接口与 4.0.1 不兼容，版本不符会显式报错。

在独立环境安装 `.[speech-local]`，准备模型固定版本 `dbd96b917b7f85443abf249d456db0ffce0d638d` 的 `demo.py`、`tn.py`、`config.yaml`、`tokenizer.model` 和 `model_int8.pt`。设置 `MANIMIND_POCKET_PYTHON`（该环境解释器）、`MANIMIND_POCKET_MODEL_DIR` 和 `MANIMIND_POCKET_REFERENCE_AUDIO`（建议 3–10 秒清晰参考音频）。本次验证使用的环境与公开模型分别位于 `runtime/cache/pocket-tts/venv/`、`runtime/cache/pocket-tts/models/<revision>/`；它们不进入版本控制，也不改全局 Python。参考音频用于条件合成，不修改模型参数。

适配器通过隔离子进程复用上游模型API、规范化和切分函数，强制离线与受限checkpoint加载。按完整标点均衡分组，先采用32 token上限，只有声学失败才重排一次到40 token上限；每块每种分组默认六次，可用`MANIMIND_POCKET_ATTEMPTS`设置1至12次，仅保留声学检查通过的候选。公式与字母读法按实际展开覆盖加权，不把整句误判为公式；不做时间拉伸或变调。`MANIMIND_POCKET_CALIBRATION_AUDIO`可指向已认可样音，独立于音色参考；默认使用参考。文本、模型、依赖、参考、校准、策略和代码指纹绑定WAV与回执；同配置的通过子句可在失败续跑时复用。速度、音高或削波异常会阻断流程。专业术语、漏读、自然度和相似度仍需实际听审；自动测量不等于听审通过。

### ElevenLabs 中文旁白

从讲稿生成旁白使用 [Text to Speech API](https://elevenlabs.io/docs/api-reference/text-to-speech/convert)，[Dubbing](https://elevenlabs.io/app/dubbing) 则用于翻译已有音视频。本项目的 `elevenlabs` provider 接文字转语音，不需要部署 GPU 服务。

启动前设置 `MANIMIND_TTS_PROVIDER=elevenlabs`、`ELEVENLABS_API_KEY` 和 `ELEVENLABS_VOICE_ID`。声音 ID 从账户可用声音中选择，配音密钥与 LLM 密钥分开。默认模型 `ELEVENLABS_MODEL=eleven_multilingual_v2`，语速 `ELEVENLABS_SPEED=0.95`（允许 0.7–1.2），请求超时 `ELEVENLABS_TIMEOUT=600` 秒。根目录 `.env.example` 提供字段示例；Python CLI 不自动加载 `.env`，需导出变量或由启动脚本显式读取。

每个请求最多 10000 字，取得单声道 24kHz PCM 后封装为 WAV。音频和不含密钥的回执缓存到 `outputs/<project_id>/audio/elevenlabs/`；相同请求复用校验通过的缓存，避免重跑重复生成。更改文字、声音、模型、语速或 `ELEVENLABS_CACHE_VERSION` 会生成新请求。API 失败会阻断视觉制作或交付；生成成功仍需人工听审。`finalize` 可指定 `--tts-provider elevenlabs`，审核绑定沿用现有音频与回执机制。

### LLM 配置（Responses / Chat Completions）

如需启用真实模型推理，至少配置：

- `OPENAI_API_KEY`
- `MANIMIND_MODEL_BASE_URL`（例如 `https://api.apipool.dev`）
- `MANIMIND_MODEL`（例如 `gpt-5.5`）

可选配置：

- `MANIMIND_REVIEW_MODEL`（默认同 `MANIMIND_MODEL`）
- `MANIMIND_REVIEW_API_KEY`（默认复用 `OPENAI_API_KEY`）
- `MANIMIND_REVIEW_MODEL_BASE_URL`（默认复用 `MANIMIND_MODEL_BASE_URL`）
- `MANIMIND_MODEL_WIRE_API`（`responses` 或 `chat_completions`，默认 `responses`）
- `MANIMIND_REVIEW_MODEL_WIRE_API`（默认跟随主路由）
- `MANIMIND_MODEL_PROVIDER`（默认 `apipool`）
- `MANIMIND_MODEL_REASONING_EFFORT`（如 `xhigh`）
- `MANIMIND_MODEL_SUPPORTS_REASONING_SUMMARIES`（`true/false`）
- `MANIMIND_DISABLE_RESPONSE_STORAGE`（`true/false`）
- `MANIMIND_WORKER_MODEL`（例如 `deepseekv4flash`）
- `MANIMIND_WORKER_API_KEY`（worker / planner / coordinator / renderer 路由的 API key）
- `MANIMIND_WORKER_MODEL_BASE_URL`（默认复用 `MANIMIND_MODEL_BASE_URL`）
- `MANIMIND_WORKER_MODEL_WIRE_API`（`responses` 或 `chat_completions`）
- `MANIMIND_WORKER_MODEL_REASONING_EFFORT`
- `MANIMIND_WORKER_MODEL_SUPPORTS_REASONING_SUMMARIES`

说明：

- `deepseekv4flash` 会自动规范化为 `deepseek-v4-flash`。
- 主链路已移除模型回退逻辑；`primary / review / worker` 三条路由都使用显式配置。

## Web API 骨架（新增）

- 新增 `backend/` FastAPI 骨架，直接复用编排内核：
  - `POST /api/projects/plan`
  - `GET /api/projects/{project_id}/runtime`
  - `POST /api/projects/tasks`
  - `POST /api/projects/tasks/update`
  - `POST /api/projects/context-pack`
  - `POST /api/projects/events/message`
  - `GET /api/projects/{project_id}/events`
  - `GET /api/projects/{project_id}/trace`
  - `POST /api/projects/run-to-review`
  - `POST /api/projects/rerun`
  - `POST /api/projects/trace`
  - `POST /api/projects/review/decision`
  - `GET /api/projects/{project_id}/review-return`
  - `POST /api/projects/finalize`
- 启动示例（安装 `api` 依赖后）：

```powershell
python -m pip install -e ".[api]"
python -m uvicorn backend.main:app --reload
```

如本机命令名不是 `python`，请替换为对应解释器。

## 前端控制台骨架（新增）

- 新增目录：`frontend/manimind-console/`
- 技术栈：`Next.js 16 + React 19 + Tailwind CSS 4`
- 当前作用：先验证控制台首页的信息结构、模块边界和后续 API 接线点
- 当前数据：`/live` 已接入 `backend/` 的项目、任务、上下文、审核证据、产物与 trace 接口；`/mock` 仅保留为静态演示页

启动示例：

```powershell
cd frontend\manimind-console
npm install
npm run dev
```

## 文档入口

本项目继续以论文与笔记到可审核科普动画的编排为目标。组织仓库的通用审核、渲染预检和字幕能力按需回迁，来源与排除范围见 [第三方整合](./docs/第三方整合.md#组织仓库按需回迁2026-11-23)。

- [docs/README.md](./docs/README.md)
- [docs/角色职责与能力分发说明.md](./docs/角色职责与能力分发说明.md)
- [docs/前端控制台骨架方案.md](./docs/前端控制台骨架方案.md)
- [docs/阶段1计划.md](./docs/阶段1计划.md)
- [docs/通用项目架构模板.md](./docs/通用项目架构模板.md)
- [docs/上下文与状态设计.md](./docs/上下文与状态设计.md)
- [docs/第三方整合.md](./docs/第三方整合.md)
- [docs/ClaudeCode抽取清单.md](./docs/ClaudeCode抽取清单.md)

## 独立 POV（新增）

- `manim-worker-pov/`：Manim Worker 最小验证闭环（固定 spec -> 代码生成 -> 渲染 -> 日志修复）。
- 当前定位是独立 POC，用于验证 worker 侧协议与渲染修复，不视为 `src/manimind/` 已接入的正式执行器。



模型输出上界包括思考与正文，研究和高思考审核当前为65536 token。长度截断保留真实用量，原样继续会在发送前阻断；需修正任务或额度后由人再次继续，不自动扩大请求重试。费用上界按新额度预留，实际费用仍待供应商usage与渠道价格核算。
