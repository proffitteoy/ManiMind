# ManiMind

ManiMind 是一个面向数学科普动画生产的多 Agent 编排项目。输入论文和笔记，输出可审核的讲解脚本、分镜、Manim 数学动画、HTML 科普片段，以及后续配音、字幕、剪辑拼接所需的结构化产物。

仓库定位是“编排层”，不重写外部渲染引擎内部实现。
`ClaudeCode/` 仅作为可选参考源码包，其可复用编排能力已抽取到 `src/manimind/`。

## 当前架构要点

1. 预启动阶段加载文档与配置，检测工具链，注册能力路径。
2. 主 Agent 解析论文与笔记，产出研究总结、公式目录与项目状态。
3. 协调 Agent 切分分镜并并发派发 HTML / Manim / SVG 子任务。
4. 子 Agent 分别回写长期上下文和短期协作上下文。
5. 审核 Agent 通过后，进入配音、字幕、剪辑拼接。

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

2. 同步第三方精选资产（白名单）：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\sync-thirdparty-assets.ps1
```

注意：

- 该脚本会先清空 `resources/skills/html-animation/` 与 `resources/references/hyperframes/` 后再复制白名单内容。
- 当前仓库已经带有这两份资源；若未确认上游源码路径存在，不要直接重跑。
- 需要刷新资源时，优先显式传入上游路径。

源仓库不在项目根目录时，可显式传路径：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\sync-thirdparty-assets.ps1 `
  -HtmlSkillSource "<AI-Animation-Skill-main 路径>" `
  -HyperframesSource "<hyperframes-main 路径>"
```

3. 检查依赖：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\check-prerequisites.ps1
```

## 关键约束

- 第三方资产统一放在 `resources/`，不再使用独立 `vendor/`。
- 长期上下文只写 `runtime/projects/<project_id>/`。
- 短期协作上下文只写 `runtime/sessions/<session_id>/`。
- 审核未通过不得进入后处理。

## 编排 CLI（新增）

- `plan <manifest.json>`：生成标准项目计划。
- `context-pack <manifest.json> <role_id> <stage>`：生成角色上下文包。
- `context-pack ... --render-prompt-sections`：额外输出提示词分段渲染结果。
- `task-update <manifest.json> <task_id> <status> <actor_role>`：按状态机推进任务。
- `agent-message <manifest.json> <event_type> <role_id> <stage> --payload '{...}'`：写入 `worker.progress / worker.blocker / worker.result / review.decision` 结构化消息。
- `run-to-review <manifest.json>`：执行 ingest/summarize/plan/dispatch，并推进到 `review`。
- `rerun <manifest.json> <runner_name> [--segment <segment_id>]`：重跑指定 runner（例如 `rerun plan`、`rerun dispatch --segment seg-1`）。
- `trace <manifest.json> --session-id <session_id> [--stage] [--role] [--failed-only]`：查询会话级 LLM trace。
- `human-review <manifest.json> approve|return`：人工审核放行或打回。
- 人工批准必须基于当前会话成功生成的 AI 审核草案；输入论文、计划、脚本、渲染记录或媒体变化后，需重新执行审核，旧批准不能用于新版本。
- `finalize <manifest.json> --tts-provider powershell_sapi|command|f5_tts|noop`：审核通过后执行后处理并完成打包。
- 字幕以实际分段视频时长累计到毫秒，并按标点和长度拆成短句；句内时间按文字长度分配，不代表语音强制对齐。时长探测或成片合成失败时不会完成交付。
- `finalize` 会尝试调用 `ffmpeg` 合并 `manim` 片段，生成 `outputs/<project_id>/video/segments-merged.mp4`；若有真实 wav 配音会继续生成 `final-with-audio.mp4`。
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

