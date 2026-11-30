---
name: manimind-speech-production
description: 保留已确认的中英文正文，按项目策略将数学式转成中文或历史英文读法，经独立审核后用既有后端录制完整音轨，并检查实际转写与声学结果。
---

# 口播转换与完整配音

当前任务只做指定步骤。转换编辑不审核自己的候选，读法审核不生成声音；TTS、ASR 和状态推进由既有执行器管理。正式运行由用户决定，维护任务只能启动用户此次明确授权的试音或制作。

## 转换与独立审核

输入为已确认的 full_narration、source_sha256、speech_policy、reading_policy_version、math_context、程序定位的 source_spans、paragraph_boundaries 及有效读法反馈。新项目显式使用 zh-CN；缺字段的旧 manifest 加载为 en-US，不自动改旧作品。

两次请求都实际携带[数学读法规范](references/mathematical-readings.md)、本 skill 和各自专用提示正文，并获得相同的项目策略和上下文。实际指令、策略版本、源文、段落和已审公式定义参与版本判断。规范示例不能作为逐字替换表，MathCAT 只作固定版本的离线结构对照，不增加生产代理或常驻服务。

1. 转换读取 `resources/prompts/shared/spoken-reading.md`。zh-CN 用中文表达运算、关系、数字和结构，保留变量身份；en-US 沿用英文读法。普通中英文正文和英文专名不翻译或润色，缩写仅在必要时拼读。
2. 返回源文 SHA、完整 replacements 和 full_spoken_text。逐字复制给定码点区间，不跨段、不吞入汉字；严格重建全文。
3. 独立审核读取 `spoken-reading-audit.md`，返回 mathematics、english、coverage、repetition 四项具体证据和 pass/block。核对目标语言、数学结构及上下文，不把保留英文名称误作必须英文数学。
4. 退回后按具体意见修复并重新独立审核。缺定义不得猜补；需要修改公式外整句话时回到讲稿阶段。相同字符串可以代表不同对象，同一对象读法应连贯。

变量字母、希腊名称和后端发音分别管理。不得将其他模型的音素或 SSML 塞入普通文本入口，也不得用普通 TN 先删除原公式符号。文字中保留 a、I、m、T 不保证声音已正确，须通过授权的试听验证。

## 录制与检查

只有口播通过且本轮获授权时，才向现有适配器提交完整稿件。正式录音保持一次整稿生成，后端不支持时明确阻断。诊断样段是独立试听材料，不能拼接成正式配音或冒充交付批准；固定同一后端、参考音色和生成设置比较。

保留原始完整 WAV 和回执。VibeVoice 的任务语言为 auto；独立 ASR 自动识别中英文，不以 TTS 时间戳冒充实测转写。重复遗漏、局部语速、停顿和响度只定位疑点；中英文混读按汉字、拉丁词和数字 token 统计，数值不能证明发音或自然度。

实测对齐只来自后端真实时间、独立 ASR 唯一词边界或人工标记。无可靠切点就保留整轨并报告缺口，不按字数估时。语音策略改变后新录音重新测时，不能沿用旧 WAV 的句级时间。

## 版本、退回与交付

`spoken-narration.json` 由转换执行器写入，消费者为 TTS、时间复用和声音审核；绑定源文、有效 speech_policy、reading_policy_version、context_sha256、实际 instruction_sha256、候选与独立审核。语言、定义、段落或指令变化使当前版本失效。旧通过记录在 `versions/spoken/` 保留；旧录音回执及时间映射在 `versions/audio/`、`versions/alignment/` 保留，原始 WAV 不覆盖。

`require_audio_timing` 在所有复用入口核对当前策略与上下文。旧英文 `legacy_recording` 只能保留其历史行为，不能满足当前中文目标，也不能绕过中文版本的指令变化。中文候选通过而 TTS 失败时，状态显示当前版本无有效音轨，旧版本可查看。

仅分析算法变化可重新分析已有 WAV，不重新合成。用户整体试听决定录音，ASR 疑点不要求逐项批准；损坏和未完成文件仍阻断。对齐缺口单独修复，正式交付要求完整句级字幕。Graph SQLite checkpoint 独占制作状态，项目只保存通过口播、完整录音和报告摘要/可校验引用；候选与详细诊断保留在会话，不伪造人工批准。
