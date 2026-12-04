# ManiMind 资源

| 资源 | 可执行入口与来源 |
| --- | --- |
| 固定 HTML 卡片墙、组件 CSS、本地字体 | [swiss_production.py](../src/manimind/swiss_production.py)、[来源](skills/html-animation/SOURCE.json) |
| Manim 组件 | [components.py](skills/manim/components.py)、[来源与许可](skills/manim/SOURCE.json) |
| 数学证据与风格运行库 | [humanizer.py](../src/manimind/humanizer.py)、[固定版本](skills/mathematician-humanizer/SOURCE.json) |
| PDF 文本摄取 | [ingest.py](../src/manimind/ingest.py) |

所有 SKILL 和角色/共享 Markdown 说明均已退役；运行时从 [校验器及机器契约](../src/manimind/contract_store.py)和已有代码配方装配。来源和裁剪记录保存在各 SOURCE.json 与 Git 历史。两项消融只直接覆盖落盘修复与 HTML 制作，不能证明所有研究、口播、Manim/SVG 质量保持。

[审计、删减与证据边界](../docs/verification/agent-text-audit/report.md)。第三方母版、字体、桥接与组件样式未改动，许可见 [THIRD_PARTY_NOTICES](../THIRD_PARTY_NOTICES.md)。
