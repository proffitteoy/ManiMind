# Manim Skill

`SKILL.md` 是 ManiMind 的场景生成说明，原文作者为 ericksun（孙自翔）。旧副本未记录可核验的上游仓库 URL、版本和许可证，本次不补造这些信息，也不再将改编文件称为原样镜像。

2026-11-27 按本地 `skill-creator` 整理输入、输出、步骤与验证要求。裁去独立配音、默认 1.35 倍加速、重复字幕、通用安装教程及当前目录缺失的脚本调用；这些内容与已有配音和审核流程冲突。新增 CE/GL 区分及不超出实测音轨的时长示例。

实际 worker 要求在 `resources/prompts/roles/manim_worker.md` 与 `src/manimind/prompt_system.py`，应与本说明保持一致。同步脚本只有显式传入 `-ManimSkillSource` 才覆盖本文件；刷新前核对项目适配，避免恢复旧配音流程。
