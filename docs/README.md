# ManiMind 文档

- [配置与制作指南](getting-started.md)：面向使用者的安装、制作、听审和续跑说明。
- [终端工作台](console-workbench.md)：阶段视图、命令兼容、事件身份和恢复规则。
- [贡献指南](../CONTRIBUTING.md)、[资源与许可](第三方整合.md)。
- [指令审计与盲化消融](verification/agent-text-audit/report.md)：原始逐条清单、冻结规则、得分和适用边界。

- [滚动生产与候选协议](production-architecture.md)：共享准入、镜头预算、提交日志与恢复。
- [布局验证边界](verification/visual-layout-harness-20261207.md)：HTML/SVG 与 Manim CE 的逐帧检查和缓存约束。
- [PR 整合与治理记录](../.audit/consolidate-governance-20261207/REPORT.md)：来源版本、六方面覆盖、修复与验收证据。
- [制作故障与消耗复盘](verification/production-recovery-20261207/report.md)：该阶段的真实失败链、请求消耗、修复及当时未完成项。

实现约束以 [ContextRecord](../src/manimind/models.py)、[角色契约](../src/manimind/contract_store.py)、[制作状态机](../src/manimind/production_graph.py)、[目录与依赖检查](../scripts/audit-agent-text.py)及相应测试为准。早期方案和逐轮实施记录保存在 Git 历史，不再要求先读历史文档。
