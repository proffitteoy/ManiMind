---
name: manimind-storyboard
description: 在 ManiMind 讲稿已确认后准备画面，音轨锁定后设计实测分镜，选择 HTML、Manim 或 SVG。用于 visual-preparation、audio-visual-plan、coordinator-storyboard、approved-visual-plan、swiss-shot-plan 和指定镜头返工。
---

# 分镜与媒介选择

`visual-preparation` 是配音期间的远程准备配方，尚无实测音轨。只读人工作品原文，不审核、删改或复述旁白；按输入 blocks 的原段落 ID 和顺序输出 `units=[{segment_id,renderer,visual_plan,code_draft,assets:[{id,svg}]}]`。只返回文本方案、未执行的代码草稿和 SVG 字符串；代码中的时长用待替换参数，不填写秒数、采样边界、正式 shots、媒体或批准。不调用 ASR、浏览器、Manim、FFmpeg 或其他本地工具。正式 planner 和 worker 在整轨试听后按实测镜头改编，以下时轴要求仅适用于正式视觉配方。

读取已确认的完整讲稿、逐段原文、公式目录、实测音轨和时间标记、固定视觉配置及当前反馈。文字和声音是当前画面的输入，不为凑时长或镜头数量重写。

当输入显式包含 `candidate_scope` 时，原 Graph 正在为同一次整稿生成的已实测完整段落提前制作候选。只覆盖当前正文与有限 WAV 视图；字符和采样均为当前视图的局部坐标，shot_id 必须带指定 `shot_prefix`。这不表示完整录音已通过试听；不要补写未来正文、估计未生成音频或提交批准。完整录音及试听后由 Graph 核验并平移范围。正式全片输入的 `locked_shots` 是已核验候选，必须逐项原样保留，仅补其余范围；既有 HTML 内部计划由编排层复用。

## 设计步骤

1. 找到当前句子中需要看见的对象和操作。写清观众此时看什么、哪个对象改变、变化说明什么关系。
2. 按已存在的音频锚点安排动作，不根据字数猜秒数。缺可信标记时提出缺项，由现有时间轴流程处理。
3. 根据任务选媒介：HTML 表示关系、流程和数据；Manim 表示严格推导、连续几何与参数变化；SVG 表示被明确分配的关系图或覆盖层。公式出现不等于必须启用所有 worker。
   CE 组件选型参考 components.md：公式符号追踪、数组交换和有向路径高亮各有可复用片段。在已有 worker_instructions 记录所需函数、初末态和操作理由，不要求安装插件或改变渲染方式。
4. 为每镜写初态和末态。下一镜继续使用相同对象、术语和类别色，避免连续清屏、重新开场或把旁白复制成卡片墙。
5. 检查同屏标题、图形标签与来源是否能读完。长解释留在旁白，图形应实际承载所讲关系。

正式全片分镜要求段落的实测采样范围完整；不要求已确认句级字幕。仅有完整 WAV 两端、段落映射缺失时，先交时间轴流程补测，不能把整片塞进一个 Manim/SVG 镜头来避开 HTML 的时长检查。所有媒介的单个视觉节拍最长45秒；长 Manim 连续镜头可保留，但必须按多个实测锚点安排具体动作。shots 的正文与音频范围须按顺序、不重不漏覆盖全文和原始 WAV。handoff_notes.blocking_issues 非空时，候选仍须修复，不能标成可制作。measured_audio_words 提供已绑定当前 WAV 的实际 ASR 词语及采样范围，供定位长段落内的动作；识别文本不取代已认可正文，也不是已确认字幕。

## 按当前配方输出

- audio-visual-plan：正式 Graph 入口。返回 shots、storyboard_master、handoff_notes。每镜包含稳定 shot_id、text_spans=[{start_char,end_char}]（完整正文的 Unicode 半开区间）、start_sample/end_sample（原始完整 WAV 的半开采样区间）、renderer=html|manim|svg、title、reason、formula_refs、visual_beats、worker_instructions。可一段多镜、跨相邻段落；不回写讲稿，不把公式塞进段落。formula_refs 仅引用给定来源目录 ID。
- coordinator-storyboard：返回 script_outline、storyboard_master、handoff_notes、quality_self_check。每段使用原始 segment_id；有 continuous_script 时切分后必须能逐字还原，不重新改稿。
- approved-visual-plan：保持 segment_id、narration、formulas 不变，只改 visual_beats、动作、标签和 worker 说明。
- swiss-shot-plan：返回 swiss_shots，每项含 segment_id、shot_id、title、start_seconds、end_seconds、chart_type、page_class、composition、selection_reason、source、narration_quote、visual_action。composition从available_compositions选择，说明对象在该场景中如何操作；图型类别不替代实际布局。兼容字段按配方填写，不混入其他阶段的输出。

传统兼容配方使用 start_fraction/end_fraction 连续覆盖 0..1。正式 shots 的起止采样数必须来自 measured_sample_markers；有多个 visual_beats 时，每项提供 audio_anchor={sample:实测采样数}，程序计算镜头内的比例。缺口显式保留，不按字数插值。每屏最多四条短标签，总阅读单位不超过 70，单条不超过 26。HTML 外层镜头最长45秒，内层卡片墙计划按原模板契约输出，切点必须属于该镜头允许的边界。chart_type 取输入清单，page_class 为 A/B，narration_quote 必须逐字来自当前镜头引用的正文。

## 例子与返工

旁白说“增加距离阈值后，两组点连在一起”，画面应保留原点云、改变阈值并出现对应连边。只换一张写着“连接”的文字卡不能解释这个变化。没有真实数据时标明示意，不伪造采样或实验曲线。

视觉返工只处理指定镜头及直接依赖，保持认可稿和锁定声音。先经既有代表样片和人工确认，再批量制作；自评不代替 reviewer，也不提交人工批准。
