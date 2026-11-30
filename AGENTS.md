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

## 产物约定

- 长期上下文：`runtime/projects/<project_id>/`
- 短期协作上下文：`runtime/sessions/<session_id>/`
- 输出产物：`outputs/<project_id>/`
- 检测报告：`runtime/bootstrap-report.json`、`runtime/doctor-report.json`
