# ManiMind

**将论文和笔记转为有配音、动画与字幕的数学讲解视频。**

[![CI](https://github.com/proffitteoy/ManiMind/actions/workflows/ci.yml/badge.svg)](https://github.com/proffitteoy/ManiMind/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](pyproject.toml)

[English](README.md) | 简体中文

ManiMind 是面向数学讲解的本地视频制作工具，组织资料研究、叙事路线、完整讲稿、整稿配音、HTML / Manim / SVG 镜头、字幕和成片。你选择路线、确认讲稿、完整试听录音，再决定最终视频是否可以交付。

## 成果展示

[![延迟嵌入：正弦波上的采样点移动，在平面中画出圆，动画、公式与中文字幕同步呈现](docs/assets/delay-embedding.gif)](docs/assets/delay-embedding.mp4?raw=true)

**正弦波为什么能变成一个圆？** 这段约 20 秒的片段取自 ManiMind 于 2026 年 12 月 1 日实际交付的声音与拓扑讲解视频。动图静音循环；[播放或下载带配音的 MP4](docs/assets/delay-embedding.mp4?raw=true)（960 × 540，约 455 KiB）。下方快速开始使用另一份勾股定理教学笔记。

## 能做什么

- **先确定讲什么，再规划画面。** 从核心问题和传播目标出发，研究资料，选择或修改候选叙事路线。讲稿使用 Markdown，支持 `$...$` 行内公式和 `$$...$$` 展示公式；导入的人工讲稿由用户定稿。
- **整稿连续配音，字幕依据实测时间。** 已审口播一次录制，独立 ASR 提供时间证据；字幕保留书面稿。新项目默认用中文读数学，保留变量身份与英文专名。
- **按内容选择媒介。** Manim 表达数学对象，HTML 承载讲解卡片，SVG 制作关系图。配音期间可以准备远程画面草稿，正式镜头仍绑定实测录音。
- **保存进度，按镜头返修。** LangGraph 持久保存状态和批准；按具体意见退回指定镜头，保留录音与其他画面。可选转场使用已有停顿。
- **由你决定最终效果。** 文本与数学内容有独立 AI 审核；媒体 Harness 检查执行、渲染和产物完整性，画面内容及交付由用户决定。

```mermaid
flowchart LR
    Sources[论文与笔记] --> Research[资料研究]
    Research --> Narrative[选择叙事路线]
    Narrative --> Script[讲稿与审核]
    Script --> Audio[整稿配音与试听]
    Audio --> Shots[实测分镜与渲染]
    Shots --> Review[字幕与最终观看]
    Review --> Delivery[交付]
```

默认在**叙事路线、讲稿、完整试听和最终成片**处等待人工决定，分镜与批次的技术检查自动推进。设置 `MANIMIND_HUMAN_REVIEW=stepwise` 可增加样片和批次人工复查。主模型、独立审核和 worker 可分别使用 API 或本机已登录的 Codex CLI。

**项目仍处于早期。** 当前主要面向 Windows 本地制作。离线 CI 覆盖 Windows 与 Linux，其他平台的完整音视频制作尚未验证。模型、配音、独立 ASR 和渲染工具需要单独配置。终端和详细文档主要使用中文，配音支持中文、英文及中英混合正文。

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
python -m manimind.main work-plan configs/pipeline.example.json --all --summary
```

示例用随仓库提供的[原创教学笔记](inputs/notes/pythagoras.md)讲解勾股定理。`doctor` 显示工具可用情况，尚未配置制作环境时缺少媒体工具是正常的。`work-plan` 列出任务，`production-status` 查看进度。两个查询命令都可加 `--summary` 看摘要，省略时输出完整 JSON。以上操作均不调用模型、不下载声音权重、不渲染视频，也不产生制作批准。

## 开始制作

复制[示例配置](configs/pipeline.example.json)，选择新的 `project_id`，填写资料路径、核心问题和传播目标。同一个 ID 会重新打开已有进度。

按[配置与制作指南](docs/getting-started.md)准备文字模型、文本审核模型、配音后端与独立 ASR，以及渲染工具。制作时，资料摘录和讲稿会发送到配置的模型服务，交付阶段不发送模型画面审核请求；使用外部配音服务时会发送口播文本。开始前核对服务商配置。

配置完成后启动按生产阶段组织的终端工作台：

```bash
python -m manimind.main console configs/my-video.local.json --session-id my-video
```

交互终端默认使用 Textual。新项目可以从资料开始，也可以点“使用已有讲稿”载入 Markdown，在讲稿页确认后才会配音。完整听完录音后再确认试听。已交付项目可直接播放归档成片。

添加 `--plain` 使用纯文本交互。输入 `状态`、`阶段 讲稿` 或 `帮助` 查看信息。要返工请明确输入 `修改 s05 标签太小` 这样的指令。普通问句和未知命令不会提交修改。输出重定向、`NO_COLOR` 或 `TERM=dumb` 时自动使用纯文本。Python CLI 读取环境变量，**不会自动加载 `.env`**。

Windows 本地 VibeVoice 制作也可用 `./start.ps1`，必须显式传入 `-Manifest`；该启动器会读取 `.env`，建议先按指南运行 `-CheckOnly`。

Textual 随标准安装提供，旧 `--panel` 参数继续兼容。工作台操作与状态语义见[终端工作台](docs/console-workbench.md)。项目状态保存在 `runtime/projects/<project_id>/`，会话证据位于 `runtime/sessions/<session_id>/`，媒体输出位于 `outputs/<project_id>/`。

## 文档

| 入口 | 内容 |
| --- | --- |
| [配置与制作指南](docs/getting-started.md) | 模型、配音、渲染环境、制作命令与常见问题 |
| [文档索引](docs/README.md) | 使用指南、可执行契约和消融证据 |
| [资源说明](resources/README.md) | 模板、可执行组件及其实际调用入口 |
| [指令审计](docs/verification/agent-text-audit/report.md) | 预注册消融、删减依据与可执行约束 |
| [贡献指南](CONTRIBUTING.md) | 开发环境、离线测试、PR 和成果展示维护 |

## 求助与参与

遇到问题或有建议，可以[提交 Issue](https://github.com/proffitteoy/ManiMind/issues)。请提供操作系统、执行命令、相关版本和最小复现；分享日志前移除 API 密钥与私人资料。欢迎可复现的问题修复、文档改进和小型示例。

维护者：[proffitteoy](https://github.com/proffitteoy)。

## 许可与致谢

ManiMind 原创代码和文档采用 [MIT 许可](LICENSE)。并入的模板、字体、Humanizer 参考和示例论文保留各自许可，详见[第三方声明](THIRD_PARTY_NOTICES.md)。

项目使用 [LangGraph](https://github.com/langchain-ai/langgraph)、[LangChain](https://github.com/langchain-ai/langchain)、[Manim](https://github.com/ManimCommunity/manim)、[Mathematician-Humanizer](https://github.com/proffitteoy/Mathematician-Humanizer)，并使用 [AI_Animation](https://github.com/Unclecheng-li/AI_Animation) 的精选卡片墙模板。
