# resources 目录说明

2026-12-01：新增原创 [visual-layout](skills/visual-layout/SKILL.md)，由 audio-visual-plan、swiss-shot-plan、HTML/SVG worker、Manim generate/repair 实际装配。规定统一标题、同参数联动、尺度生长、真实数据和按语义选择实测停顿转场；渲染后读取当前候选技术证据，不替用户批准画面。HTML 标题统一在编排装配层实现，未修改第三方母版、字体或 bridge。

继续扩充：Manim当前19个组件函数，其中6个用于点云生成、逐点出现、显式/距离连边、三团填面、邻域与连续生长；HTML同库扩展物件当前10类，新增文件夹、档案袋、翻面明信片、天平、齿轮与进度链。操作与依赖见原指南，预览在 `outputs/component-library-expanded/`；不增加运行入口或外部依赖。

2026-12-01 对照原素材库补同类对象：Manim的原 `components.py` 增加变量框/改值、栈/入栈/出栈、图边权和tracker数字/滑块，参见[指南](skills/manim/references/components.md)；HTML新增[物件样式](skills/html-animation/references/components.css)，选取原AI_Animation的笔记本、便签、路线站点和步骤印章，仍在同一卡片墙母版中使用。各SOURCE.json记录原文件与适配，不新增主题、引擎或模型请求。

2026-11-28 后续：视频写作由[原始案例与研究依据](skills/mathematician-humanizer/references/video-explanation-research.md)支持，规划/写稿/编辑/返修/正文审核实际读取全文；资料中的原视频定位、官网文本案例和课堂研究分别标明范围。未以自编示例或工程测试替代写作效果验收。[调研说明](../docs/字幕与视频写作调研-2026-11-28.md)。

2026-11-28：口播转换与独立审核同时加载 [数学读法对照表](skills/speech-production/references/mathematical-readings.md)正文，保留 MathCAT 中文 SimpleSpeak 的历史来源，2026-11-29按用户要求改为原创英文数学读法；中英文正文保留，内容参与指令指纹。HTML 分镜与 worker 额外获得原母版的类组件 CSS；Humanizer 的视频专用说明与 planning/review 同步约束科普内容取舍。详情见[成片质量改进](../docs/成片质量改进-2026-11-28.md)。

`resources/` 存放项目原创流程说明和第三方精选资产，不再使用独立 `vendor/` 根目录。许可与来源分别见 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md) 和各资源的来源记录。

## 目录结构

- `resources/skills/`：项目流程 skill，以及固定版本的数学与动画资源

## 同步方式

使用 `scripts/sync-thirdparty-assets.ps1` 检查固定 HTML 资源：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\sync-thirdparty-assets.ps1 -DryRun
```

HTML 卡片墙已固定，Manim 说明已改为项目原创；`-HtmlSkillSource` 或 `-ManimSkillSource` 非空均明确拒绝。脚本报告路径存在性，`-DryRun` 不写文件。原创流程 skill 不由第三方同步脚本覆盖。

## 全流程 skill 与实际入口

以下按职责分组。一个角色可以在不同任务使用不同 skill，不把角色名当成完整操作方法。

| 工作 | 操作说明 | 实际消费者 |
| --- | --- | --- |
| PDF文本摄取 | `pdf/SKILL.md`（仓库根目录，原创说明） | ingest 使用 pypdf；不附带 OCR、表单或图像导出脚本 |
| 论文阅读、事实与证据整理 | [paper-research](skills/paper-research/SKILL.md) | explorer-findings、lead-summary |
| 讲解顺序与内容取舍 | [narrative-planning](skills/narrative-planning/SKILL.md) | planner-brief |
| 数学理解、完整讲稿、编辑与返修 | [mathematician-humanizer](skills/mathematician-humanizer/SKILL.md) 与[视频讲解说明](skills/mathematician-humanizer/references/video-narration.md) | continuous-script、humanizer-editorial、script-repair；上游运行库核验数学证据 |
| 口播转换、独立读法审核、完整配音与试听准备 | [speech-production](skills/speech-production/SKILL.md) | stages/audio 的两条专用文字请求实际加载；TTS/ASR及声学检查由既有适配器执行 |
| 语义断句与停顿 | [项目原创断句契约](prompts/shared/narration-prosody.md) | stages/audio 分别装配规划与独立审核指令；程序核验原文精确覆盖与数学读法保护；仍连续录制完整讲稿 |
| 锁定音轨后的分镜和媒介选择 | [storyboard](skills/storyboard/SKILL.md) | stages/storyboard 的 audio-visual-plan、swiss-shot-plan；兼容coordinator-storyboard、approved-visual-plan |
| 配音期间远程画面准备 | storyboard、html-animation、manim、svg-animation（均为本表已有说明） | visual-preparation：只读原稿，返回未测时方案、代码草稿和SVG；不运行本地工具，正式worker再按实测镜头适配 |
| HTML卡片墙 | [html-animation](skills/html-animation/SKILL.md) | html-worker；母版仍由程序装配 |
| 数学动画 | [manim](skills/manim/SKILL.md) | manim-generate、manim-repair |
| Manim组件片段 | [选型与示例](skills/manim/references/components.md)、[原生场景函数](skills/manim/components.py) | 分镜读取说明；生成/修复额外读取源码，只将所需函数写入原场景 |
| SVG图形动效 | [svg-animation](skills/svg-animation/SKILL.md) | svg-worker |
| 正文、分镜和实际媒体审核 | [production-review](skills/production-review/SKILL.md) | script-preflight、逐镜图片visual-unit-review、汇总review-draft，按当前范围检查 |
| 审阅片、正式交付和恢复 | [delivery](skills/delivery/SKILL.md) | review-draft加载门禁说明；实际导出仍由production_control/review_workflow/post_produce执行，不新增模型调用 |

`src/manimind/prompt_system.py` 的 `RECIPE_SKILLS` 按具体任务选择并读取全文，缺文件即停止装配；能力注册表只负责可发现性，不代替提示词注入。口播转换保留 shared 下的专用转换与审核提示词，主 skill 与专用提示词一起进入真实请求。当前卡片墙使用原母版的 cue/tws；`export-bridge.js` 与 `scripts/html_to_video.js` 完成项目适配和帧导出。

HyperFrames 参考目录、注册与同步入口于 2026-11-29 退役；来源、范围和删除原因见 [第三方整合](../docs/第三方整合.md#hyperframes-退役2026-11-29)。现有固定母版、字体、浏览器导出与 FFmpeg 编码继续使用。

所有操作沿用现有长期/会话路径、请求账本和审核流程。相关skill参与请求身份，逐镜缓存绑定审核说明、角色规则、装配规则和共享样式；已通过口播保存instruction_sha256，复用音轨前核对现行指令。缺少该字段的旧口播不能视作按新规则通过，后续正式继续时须重验。此次不改写已有项目产物。

## 来源与改编（2026-11-27）

Manim 组件片段的来源与裁剪单独记录在 `skills/manim/SOURCE.json` 和 `licenses/`：MF-Tools 的公式字形映射逻辑裁成一个函数，数组/有向图示例使用原生 Manim 对象；只扩充 skill 与提示词资源。

流程 skill `paper-research`、`narrative-planning`、`speech-production`、`storyboard`、`svg-animation`、`production-review`、`delivery` 为 ManiMind 原创，由本地 `skill-creator` 指导整理，依据本仓库实际配方、JSON契约与执行器编写。

LangGraph 重构同步更新原创 speech-production / storyboard / production-review / delivery 的状态归属、独立镜头契约、整体试听与字幕门禁，防止完整 skill 仍要求旧的段落分镜协议。未裁剪第三方模板、字体、Manim 文档或 Humanizer 规则；外部来源及固定版本保持下文记录。

HTML来源固定为 `Unclecheng-li/AI_Animation@3d17ba3eb0b0ea631b593bc646b01b83c8d861e4`，见其 SOURCE.json/ADAPTATION.md；此次只重写操作说明，未修改模板、字体、桥接或许可。Humanizer固定 `proffitteoy/Mathematician-Humanizer@82013b34476389d39d92a16ab78fc4291207e152`；保留数学协议和运行库，增加项目适用说明及原创口播例子，改编前与当前资源哈希分列在 SOURCE.json，不冒充原样镜像。Manim 旧副本于 2026-11-29 因许可不可核验而替换为原创说明，PDF 受限包同时退役；具体范围和原因见 [第三方整合](../docs/第三方整合.md#开源许可整理2026-11-29)。
