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

## 组件必须解释当前原句

每个新镜头在 `worker_instructions.visual_elements` 列出承担解释作用的组件；纸底、边框等纯样式不逐项列入。每项包含 `id`（本镜唯一稳定标识）、`locator`（计划使用的 DOM/SVG ID 或 Python 对象名）、`represents`（具体对象/数据）、`source`（已给来源或构造定义）、`narration_quote`（本镜正文的逐字引用）、`action`（实际可见操作）、`conclusion`（观众由此能看见的关系）。Manim 元素另给 `math_object_id`，引用同镜 math_spec.objects.id。程序检查结构、ID、引文范围和数学对象引用，不据此认证语义正确。

例如原句“阈值增加后，这两个点连在一起”：组件是同一组点与计算得到的边，locator 使用 `point_cloud` / `active_edges`，操作是阈值越过两点距离后加入对应边，结论是这两个点在该过滤规则下相连。不要把“出现一张卡片”写成阈值操作，不用无名称、无数据、无差异的空槽位表示多个实验结果。没有逐集数值时保留来源的定性结论，不能复制几个相同图形充当不同数据集。

分镜前先回答“每个元素代表什么、哪句需要它、状态如何变、变化支持什么结论”，答不出时改用能表达原句的对象或省去无意义装饰，不删掉已确认的解释内容。worker 实现与自查沿用这些 ID 和源码位置，发现实现偏离则在原候选修复，不交给人类定位代码。

## 数学构造先于动画

每个新 Manim 镜头在 `worker_instructions.math_spec` 写入以下对象，正式分镜提交时检查结构。其他媒介承载数学关系时也使用同样的构造原则。不要为了美术布局反向编造数据。

```json
{
  "version": 1,
  "objects": [{"id":"curve","definition":"(sin(theta), sin(theta+pi/2))","source":"明确参数的解析构造例，非语音实测","domain":"theta in [0,2*pi]","units":"dimensionless"}],
  "parameters": [{"name":"theta","value":"0","domain":"[0,2*pi]","units":"radian"}],
  "display_map": {"mapping":"origin+s*(x,y)","metric":"equal_units","justification":"x/y 每单位共用 s，圆与欧氏距离比例保持"},
  "invariants": ["x*x+y*y=1", "左右采样标记与二维点使用同一 theta"],
  "continuity": "前镜 T=3、tau=0.75；theta=2*pi*t/T，角延迟为 pi/2，不把秒与弧度混用",
  "checks": [{"id":"unit_norm","object_id":"curve","expression":"max(abs(sin(q)**2+sin(q+pi/2)**2-1) for q in [0,pi/2,pi,3*pi/2,2*pi])","expected":0,"tolerance":1e-12}],
  "approximation": {"method":"numerical","error_bound":0.001,"justification":"半径1，折线相邻角<=0.05，弦高<=1-cos(0.025)<0.001；浮点核验另用1e-12容差"}
}
```

objects、invariants、checks 不得为空；parameters 可为空但须显式给出。对象、参数、核验 ID 各自唯一；checks.object_id 引用已定义对象。checks.expected/tolerance 和 error_bound 为有限数值且容差/误差非负。approximation.method 为 exact 或 numerical；exact 的误差为 0，仅适用于确有精确构造的情况，不能把数值采样称为精确连续曲线。metric 为 equal_units、projection 或 non_metric；projection 交代投影及丢失的信息，non_metric 仅用于距离不参与结论的关系图/公式布局，不能规避圆、角度或距离的尺度要求。

实验量须有原始来源或数据文件；没有实验数据时使用带明确公式、参数和适用范围的构造例，不能标“示意”后随意摆点、造柱长或手排条形码。点云、邻域、距离矩阵、复形和持续图若互相承接，必须由同一输入和同一过滤约定计算。写清阈值指边长 epsilon 还是球半径 r（相交通常比较 2r）；跨镜写清变量换元、单位、对象 ID 以及数据是否复用。checks 是 worker 必须在场景中实际执行的计算计划；结构通过不证明表达式为真。

正式全片分镜要求段落的实测采样范围完整；不要求已确认句级字幕。仅有完整 WAV 两端、段落映射缺失时，先交时间轴流程补测，不能把整片塞进一个 Manim/SVG 镜头来避开 HTML 的时长检查。所有媒介的单个视觉节拍最长45秒；长 Manim 连续镜头可保留，但必须按多个实测锚点安排具体动作。shots 的正文与音频范围须按顺序、不重不漏覆盖全文和原始 WAV。handoff_notes.blocking_issues 非空时，候选仍须修复，不能标成可制作。measured_audio_words 提供已绑定当前 WAV 的实际 ASR 词语及采样范围，供定位长段落内的动作；识别文本不取代已认可正文，也不是已确认字幕。

## 按当前配方输出

- audio-visual-plan：正式 Graph 入口。返回 shots、storyboard_master、handoff_notes。每镜包含稳定 shot_id、text_spans=[{start_char,end_char}]（完整正文的 Unicode 半开区间）、start_sample/end_sample（原始完整 WAV 的半开采样区间）、renderer=html|manim|svg、title、reason、formula_refs、visual_beats、worker_instructions。可一段多镜、跨相邻段落；不回写讲稿，不把公式塞进段落。formula_refs 仅引用给定来源目录 ID。
- coordinator-storyboard：返回 script_outline、storyboard_master、handoff_notes、quality_self_check。每段使用原始 segment_id；有 continuous_script 时切分后必须能逐字还原，不重新改稿。
- approved-visual-plan：保持 segment_id、narration、formulas 不变，只改 visual_beats、动作、标签和 worker 说明。
- swiss-shot-plan：返回 swiss_shots，每项含 segment_id、shot_id、title、start_seconds、end_seconds、chart_type、page_class、composition、selection_reason、source、narration_quote、visual_action。composition从available_compositions选择，说明对象在该场景中如何操作；图型类别不替代实际布局。兼容字段按配方填写，不混入其他阶段的输出。

传统兼容配方使用 start_fraction/end_fraction 连续覆盖 0..1。正式 shots 的起止采样数必须来自 measured_sample_markers；有多个 visual_beats 时，每项提供 audio_anchor={sample:实测采样数}，程序计算镜头内的比例。缺口显式保留，不按字数插值。每屏最多四条短标签，总阅读单位不超过 70，单条不超过 26。HTML 外层镜头最长45秒，内层卡片墙计划按原模板契约输出，切点必须属于该镜头允许的边界。chart_type 取输入清单，page_class 为 A/B，narration_quote 必须逐字来自当前镜头引用的正文。

## 例子与返工

旁白说“增加距离阈值后，两组点连在一起”，画面应保留原点云、改变阈值并按实际距离出现对应连边。只换一张写着“连接”的文字卡不能解释这个变化。没有真实数据时给出可复算的构造例及来源边界，不伪造采样或实验曲线。

视觉返工只处理指定镜头及直接依赖，保持认可稿和锁定声音。数学定义、计算、渲染和工程缺陷由原 Agent 在既有修复循环内处理；人类负责内容路线、取舍、整轨试听与最终验收，中间样片人审仅在项目明确启用时执行。自查不提交项目批准。
