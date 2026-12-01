# ManiMind

图像能力开关同时作用于 HTTP 与 CLI worker。支持图像的生成 worker 在渲染回执中直接取得当前源码/视频/报告 SHA 绑定的真实 QA 帧；顺利路径为写入、渲染、提交，inspect/read_frame 留给补查。相同图片在同次请求历史中只发送一次。技术检查点证明证据已交付，内容与交付仍由用户决定。

支持最终人审时逐镜批量返修、统一 HTML 标题和渲染后技术证据检查。转场由分镜按内容转折选择，只使用已有实测停顿；镜头按绝对采样边界分配帧数，保持录音、字幕和全片时长。见[返修与转场](docs/制作质量流程.md#用户逐镜返修与转场2026-12-01)。

新项目默认用中文表达数学运算、关系和结构，保留变量与英文专名。顶层 `speech_policy.math_language` 为 `zh-CN`；缺字段的旧配置按 `en-US` 加载。策略和定义变化会阻断旧音轨复用。详见[中文数学口播迁移](docs/中文数学口播迁移-2026-11-30.md)。

画面内容及交付由用户决定。自动图片审查、全片模型总结审查和自动内容返修已退役；下文相关历史记录不再作为执行指令。Harness 保留执行、渲染和文件/哈希校验，配色、字号、文字密度、构图与图形占比只作非阻断诊断。默认不准备模型审核截图；旧模型返修反馈在 Graph.prepare 退役，用户明确返修仍保留。字幕缓存只绑定实际源码与实测计划，读取不写盘。新 HTML 镜头移除左下镜头编号和右下来源角注，来源继续保存在镜头计划及产物元数据；不改写已有成品。

配音期间默认并行远程画面准备（`MANIMIND_VISUAL_PREPARATION=1`）：通过原模型通道和请求账本生成未测时的方案、代码草稿和 SVG 素材，设为 `0` 可关闭。TTS 退出后才运行本地 ASR；浏览器、Manim、FFmpeg 和媒体检查默认共用一个本地名额。正式分镜仍依赖实测音轨与整轨试听，人工稿保持权威。旧 `MANIMIND_STREAM_AUDIO` 不再为新录音启动前缀 ASR 或渲染，已完成的历史候选仍可核验恢复。见 [.env.example](.env.example) 和[架构说明](docs/通用项目架构模板.md#配音期间的远程画面准备2026-11-30)。

用户导入的 Markdown 讲稿由用户定稿；媒体执行失败按原 Harness 恢复；画面返修只在用户明确要求时执行。保留录音和其他镜头，字幕可使用核验过的 ASR 实测词边界，不伪造人工确认。完整会话总结、增量改动与验证边界见[流程调试与增量修复](docs/完整流程调试与增量修复-2026-11-30.md)。

默认只在叙事路线、讲稿、完整试听和最终成片处等待人工决定；技术检查自动推进，画面内容和交付由用户决定。`MANIMIND_HUMAN_REVIEW=stepwise` 恢复样片和小批次复查。

配音前增加独立断句与停顿规划，审核后仍整稿连续配音；环境校准动态分配线程，画面和字幕共享渲染队列。默认终端使用 Rich 实时固定面板，标明 part、分镜编号、ID、标题与子步骤，区分排队、模型等待、渲染和返修；失败直接列出实测值、阈值、恢复方法与诊断路径。详见[运行性能优化](docs/运行性能优化-2026-11-29.md)。

新项目统一采用 Narrative-First：填写核心问题和传播目标 → 研究 → 人工选择或修改路线 → 写稿与独立审核。网页和终端均接入；已有制作记录保持原流程。示例见 [pipeline.example.json](configs/pipeline.example.json)，操作与验证边界见[制作质量流程](docs/制作质量流程.md#narrative-first2026-11-29)。

**将论文和笔记转为数学讲解视频，在每个制作节点审阅和确认。**

[![CI](https://github.com/proffitteoy/ManiMind/actions/workflows/ci.yml/badge.svg)](https://github.com/proffitteoy/ManiMind/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](pyproject.toml)

[English](README.md) | 简体中文

主模型、独立审核和 worker 可分别使用 API 或本机已登录的 Codex CLI；支持混用，沿用请求账本与未知结果保护。配置和显式 token 上限的边界见[模型配置](docs/getting-started.md#2-configure-model-services)。

ManiMind 是面向数学讲解的本地视频制作工具。它组织资料研究、完整讲稿、整稿配音、HTML / Manim / SVG 镜头、字幕和审阅片。你可以审稿、完整试听、检查代表样片与画面批次，在最终观看确认后交付。

**项目仍处于早期。** 配音流程支持中文、英文及中英混合正文，数学表达式按项目的中文或历史英文策略读取；当前主要面向 Windows 本地制作。离线 CI 覆盖 Windows 与 Linux，其他平台的完整音视频制作尚未验证。模型、配音与渲染工具需要单独配置。

媒体 worker 在写入/修改后自动静态检查，渲染回执直接给出诊断和提交身份，顺利路径可用三次工具调用完成。证据按 ID/游标读取；请求采用独立发送计时与整项用量汇总。批量 QA、分层缓存及验证边界见[实施记录](docs/运行性能优化-2026-11-29.md#媒体-worker-工具循环计量与渲染验证2026-11-30)，文本和口播独立审核、人工门禁保留；媒体交付只做技术完整性检查。

## 能做什么

- **分阶段审阅。** 依次查看讲稿、完整录音、分镜、代表样片、画面批次和带字幕审阅片，再决定是否继续。
- **按内容选媒介。** Manim 表达数学对象，HTML 承载讲解卡片，SVG 制作关系图。
- **保存进度并局部返工。** LangGraph 持久保存制作状态和批准；可以退回某个镜头，保留未受影响的画面和已批准录音。
- **保留结果的依据。** 来源引用、生成源码、版本化资产、请求记录和审核报告随项目保存。

```mermaid
flowchart LR
    Sources[论文与笔记] --> Script[研究与完整讲稿]
    Script --> Audio[整稿配音]
    Audio --> Shots[分镜与代表样片]
    Shots --> Batches[分批渲染]
    Batches --> Review[字幕与最终审阅]
    Review --> Delivery[交付]
```

各制作节点之间设置人工确认。独立 AI 审核检查讲稿和口播；媒体 Harness 只检查技术完整性。画面内容、完整试听与观看由使用者决定。

## 快速开始：查看示例

需要 **Python 3.11+** 和 **Git**。请从源码仓库安装，当前流程还会读取 Python 包之外的仓库资源。安装时会从 GitHub 获取固定版本的公开 `Mathematician-Humanizer` 依赖。

```bash
git clone https://github.com/proffitteoy/ManiMind.git
cd ManiMind
python -m venv .venv
```

激活环境：

```powershell
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
```

```bash
# Linux / macOS
source .venv/bin/activate
```

随后在仓库根目录执行：

```bash
python -m pip install -e ".[pdf,quality]"
python -m manimind.main doctor
python -m manimind.main work-plan configs/pipeline.example.json --all
```

示例用随仓库提供的[原创教学笔记](inputs/notes/pythagoras.md)讲解勾股定理。`doctor` 显示工具可用情况，尚未配置制作环境时缺少媒体工具是正常的；`work-plan` 输出工作计划。这两个命令不调用模型、不下载声音权重、不渲染视频，也不产生制作批准；它们用于了解流程，还不会生成成片。

## 开始制作

按[配置与制作指南](docs/getting-started.md)准备文字模型、文本审核模型、配音后端与独立 ASR，以及渲染工具。制作时，资料摘录和讲稿会发送到配置的模型服务，交付阶段不发送模型画面审核请求；使用外部配音服务时会发送口播文本。开始前核对服务商配置。

配置完成后启动逐阶段终端：

```bash
python -m manimind.main console configs/pipeline.example.json --session-id pythagoras-demo
```

终端在审阅节点停下，可以输入“继续”“退出”或修改意见；重新运行相同命令可重开项目。Python CLI 读取环境变量，**不会自动加载 `.env`**。

另有 [Web 控制台](frontend/manimind-console/README.md)和可选 Textual 面板。项目状态保存在 `runtime/projects/<project_id>/`，会话证据位于 `runtime/sessions/<session_id>/`，媒体输出位于 `outputs/<project_id>/`。

## 文档

| 入口 | 内容 |
| --- | --- |
| [配置与制作指南](docs/getting-started.md) | 模型、配音、渲染环境、制作命令与常见问题 |
| [文档索引](docs/README.md) | 当前规范和单独列出的历史记录；详细文档主要为中文 |
| [项目架构](docs/通用项目架构模板.md)与[白板](docs/architecture.canvas) | 工作流、状态归属、版本和恢复 |
| [资源说明](resources/README.md) | skill、模板及其实际调用入口 |
| [贡献指南](CONTRIBUTING.md) | 开发环境、离线测试和 PR |

## 求助与参与

遇到问题或有建议，可以[提交 Issue](https://github.com/proffitteoy/ManiMind/issues)。请提供操作系统、执行命令、相关版本和最小复现；分享日志前移除 API 密钥与私人资料。欢迎可复现的问题修复、文档改进和小型示例。

维护者：[proffitteoy](https://github.com/proffitteoy)。

## 许可与致谢

ManiMind 原创代码和文档采用 [MIT 许可](LICENSE)。并入的模板、字体、Humanizer 参考和示例论文保留各自许可，详见[第三方声明](THIRD_PARTY_NOTICES.md)。

项目使用 [LangGraph](https://github.com/langchain-ai/langgraph)、[LangChain](https://github.com/langchain-ai/langchain)、[Manim](https://github.com/ManimCommunity/manim)、[Mathematician-Humanizer](https://github.com/proffitteoy/Mathematician-Humanizer)，并使用 [AI_Animation](https://github.com/Unclecheng-li/AI_Animation) 的精选卡片墙模板。
