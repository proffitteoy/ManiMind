---
name: manimind-narrative-planning
description: 根据已整理的论文事实规划视频讲解顺序，明确受众需要的背景、核心问题、各部分作用和具体风险。用于 planner-brief；输出写稿建议，不提前锁定稿件段数、配音时长或正式镜头。
---

# 讲解规划

读取 research_summary、公式目录、术语表、探索风险、目标受众和重点笔记。规划应回答：观众需要先知道什么，才能理解最后的结论。

## 工作步骤

1. 用一句话写清具体问题和预期答案，避免“全面介绍某领域”一类没有边界的目标。
2. 从答案倒推必要背景，再安排正向解释顺序。每一部分注明需要使用的前提和将得到的结果。
3. 指出最值得展开的关键步骤。常规计算可以压缩，决定结论的条件和机制不能省略。
4. 逐项检查重点笔记的要求能否由资料支持。资料不足就说明缺什么，不为满足选题编造结论。
5. 提出可能的画法和密度风险，供后续分镜参考。估时只作建议，正式秒数来自配音后的测量。

## 输出契约

只输出当前 planner-brief 的 JSON：

- segment_priorities：每项包含 segment_id、objective、primary_worker_path、estimated_seconds、semantic_type、cognitive_goal、why_this_worker、density_level、prerequisites。
- must_checks、risk_flags、narrative_arc：字符串数组，写具体事项。
- visual_briefs：对象数组，按当前配方填写建议。

primary_worker_path 是初步建议，最终媒介由获批分镜决定。沿用输入段落编号方便对应内容，但这些编号不规定完整讲稿必须分成几段。

## 例子

“先介绍三个定义，再展示结果”还不能说明解释顺序。可以改成：“先说明哪些向量是允许的拟合结果，再用正交分解找到最近的一个，最后检查这个向量对应的系数是否唯一。”这一安排只有在材料确实支持相应结论时才使用。

开头直接进入对象和问题；结尾回答问题。无需给每个部分另造悬念、冲突、引子和总结，也不以固定三十秒强拆推导。规划者不写正式旁白、不生成媒体、不作审核决定；结果写入现有 session.planner_brief。
