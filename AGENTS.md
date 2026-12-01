# ManiMind Agent Notes

默认使用中文。

## 文档优先级

1. 当前文件
2. `docs/强前置条件约束.md`
3. `docs/通用项目架构模板.md`
4. `docs/代码组织.md`
5. 根目录 `README.md`

## 仓库边界

- `resources/skills/html-animation/`：HTML 动画 skill 与模板资产（白名单并入）。
- `resources/skills/manim/SKILL.md`：项目原创的 Manim worker 操作说明。
- `pdf/SKILL.md`：项目原创的 PDF 文本摄取说明，读取器位于 `src/manimind/ingest.py`。
- `scripts/html_to_video.js` 与卡片墙 `export-bridge.js`：当前 HTML / SVG 帧导出适配；所需浏览器与 FFmpeg 显式检测。
- 编排逻辑统一放在 `src/manimind/`。

## 修改原则

- 优先改编排层，不复制外部仓库内部实现。
- 长期上下文与短期上下文必须分离建模，不允许混写。
- 任何新增状态都必须定义生命周期、写入者、消费者和失效规则。
- 画面内容和交付由用户决定；不得引入 AI 画面否决或自动返修关卡。Harness 只处理执行、渲染及产物完整性问题。
- 修改 `resources/` 下第三方资产时，必须在文档中写明来源与裁剪原因。

## 开发检查范围

- 本地默认只跑改动模块及直接调用链的相关测试；纯文档改动只检查链接、示例和 `git diff --check`。
- 共享编排、状态/请求契约、依赖或跨模块行为变更才扩大到全量回归；同一代码状态通过后，不重复跑全量。
- 前端改动运行 `npm run build`，其中已包含 TypeScript 检查，不再重复运行独立类型检查；未改前端时不做本地前端构建。
- 请求准入专项仅在未知结果保护、响应缓存、费用对账或发送落账语义变化时运行；仅涉及进程/路径或文档的改动不触发 Lean 和破坏变体验证。
- 真实模型、配音、ASR 和渲染仅按具体任务需要验证，不作为普通开发检查的默认前置条件。

## 产物约定

- 长期上下文：`runtime/projects/<project_id>/`
- 短期协作上下文：`runtime/sessions/<session_id>/`
- 输出产物：`outputs/<project_id>/`
- 检测报告：`runtime/bootstrap-report.json`、`runtime/doctor-report.json`
