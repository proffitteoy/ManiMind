---
name: manimind-production-review
description: 按当前阶段审核 ManiMind 的讲稿、分镜或真实媒体，引用对应原文、正文、帧和测量给出具体问题。用于 script-preflight、visual-unit-review 与 review-draft；区分正文审核、媒体审核和最终人工批准，不参与内容生产。
---

# 分阶段审核

先确认当前配方、audit_scope、候选指纹、来源和实际收到的证据。只检查本轮对象；后续还没生成的产物不能伪造为已检查，也不能成为当前正文的退回理由。

## 正文审核

1. 回查原文，核对假设、量词、依赖、机制、结论范围和归属。按 humanizer_task 返回绑定当前正文与重建指纹的五类 humanizer_review 检查。
2. 核对 production_brief 的实际覆盖，给正文逐字引文或具体未采用理由，不能只检查术语是否出现。
3. 连读各段及相邻段。引用真实句子，说明前段得到什么、后段怎样使用；仅有“接下来”不证明承接。
4. 检查指代不清、抽象名词堆叠、普通句子突然变成制作说明。保留有效问句、对比和必要术语，不按句长或禁词表判错。
5. audit_scope=narration 时只审正文，不要求 visual_beats、分镜、音频或帧检查；回执不能批准这些后续产物。

按当前受众和科普主线判断深度。合理省略证明细节、背景参数或支线不是事实缺失；只有省略造成具体误解、违反用户重点要求或破坏核心机制时才要求补讲。相同结论范围已经明确时不要求各段重复防御性说明。focus_coverage 可以 omitted 并说明取舍，证据与内部风险留在审核字段。

正文请求同时附带[原始案例与研究依据](../mathematician-humanizer/references/video-explanation-research.md)。按其中G2的局部动机方法，对决定性的新概念引用三处实际正文：它解决的具体问题、概念怎样作用于已建立的对象、所得结果怎样回到原问题。可写进现有 evidence_checks 或 continuity_pairs.reason，不增加新字段；缺环节时指出具体缺什么，不能仅凭通顺、短句或术语覆盖判断“易懂”。不要求每段制造误解，也不以尚未制作的画面退回正文。

例如“完成信息互补的建模闭环”应指出究竟缺少哪个对象或操作的说明；不能只写“AI味太重”。建议改写也不能补出材料没有的机制。

## 分镜与媒体审核

正式分镜检查动作是否对应旁白、时间是否连续、媒介是否有依据、同屏标签是否过密。按实际请求范围使用当前 timing_manifest、声学与 ASR 报告、关键帧、OCR、色板、源码或绑定摘要，不要求每个请求都重复传全套证据。

visual-unit-review只核本批units及其frames/source和实际图片，不要求未传入的音频报告，不作听审结论。review-draft读取preparation_audit、visual_audits、local_checks等绑定摘要汇总，不重新要求原始图片；摘要缺项或结论互相矛盾时具体指出。

录音的 ASR 与声学疑点是提示，由用户完整试听后整体确认，不要求逐项消除识别告警。对齐和字幕缺口独立记录，不撤销已认可的完整 WAV；可信范围预览可以暂缺完整字幕，正式交付由完整句级时间门禁阻断。分镜审核按 shot_id、正文区间和完整录音采样区间核验，不把镜头和正文段落视为同一对象。

逐镜交叉检查图形关系、连边与填面、标签位置及声明数值。图形区域够大不能证明图形画对，模板一致不能证明数学正确，ASR 接近稿件不能证明韵律自然。未提供视频或音频时如实限制结论。

收到 captions.composited_frames 时，实际图片已经包含独立 Manim 字幕层；同时检查原稿英文/数学写法、两行内可读性及与图形、标签和来源的遮挡。字幕渐显只是句首阅读动效，不据关键帧判断逐字口音或宣称逐词同步。最终人工停点观看完整带字幕审阅片。

HTML 卡片墙按现有 swiss_shot_checks 返回 system、flatness、hierarchy、chart_match 四项具体证据；这些是历史字段名，纸面渐变和金边投影按当前样板判断。缺关键帧或版本不符时不能统一填通过。

## 判定与返修

visual-unit-review 按当前图片批次返回 unit_checks（unit_id、status=ok|block、evidence），卡片墙另给 swiss_shot_checks。尚未看清、证据缺失或不属于本批次的问题不能填通过；此配方的单元状态没有 missing，用 block 说明缺项。不要把全文审核字段塞进逐镜结果。

按当前配方返回 JSON。decision 固定 pending_human_confirmation，检查结果使用对应契约的 ok/block/missing 或 pass/fail/unresolved。退回项写清当前对象、真实引文或位置、具体问题及修复目标；整体结论须与阻断项一致。

格式错误交原角色修正，内容错误交写作者或对应 worker，修改后重审当前候选。reviewer 不改稿、不生成媒体、不替 human_reviewer 批准。完整人工听审与播放保留在 must_check；已有制作缺陷必须先修，不能当成让用户补检的普通待办。
