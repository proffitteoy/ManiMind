# ManiMind 卡片墙接入约定

继续补充同系列展示物件：从shot-0-1取文件夹与散页，shot-0-4取档案袋/封口/内页，shot-5-2取双面明信片，shot-1-1b取天平与托盘；原shot-4-6再取齿轮SVG，shot-5-1再取进度链。仅保留物件，不恢复原片深夜/黑色电影/深色桌布等舞台。统一局部lib-*选择器、既有暖纸色板和离线字体，动作改由cue/tws驱动；上游路径及原文件SHA256见SOURCE.json。当前组件上下文约42K字符，测试保持48K上限，仍不注入整页上游样片。

2026-12-01 同库组件扩充：`references/components.css` 从同一固定提交的 `shot-1-1_读两遍的习惯.html` 选取双页笔记本/装订环/胶带便签，从 `shot-5-1_三篇一条线与双结论.html` 选取路线/站点牌，从 `shot-4-6_沉淀成工具.html` 选取步骤印章。只复用物件结构和材质规则：选择器改为本镜作用域的lib-*类，尺寸裁到字幕区以上，字体统一为已有本地字体，颜色统一为暖纸/深墨/蓝绿红；去掉原片计数、人物、主题背景、外链和自播放动画。原样保留当前母版、字体和export-bridge。运动仍由当前cue/tws驱动，component_css随原资源指纹失效，不新增状态或执行器。

用户于2026-11-25指定AI_Animation的shot-4-5卡片墙为唯一风格，并要求删除其他风格。此指令覆盖上游风格轮换与旧Swiss约定。

- assets/template.html是所选HTML的原始字节副本，绑定SOURCE.json的SHA256。装配替换画面、原片专用cue、DUR和标题，并移除两处角注节点，保留此页CSS组件、播放器与cue/tws引擎。
- 导出关闭片头/HUD、WebAudio与外链字体。项目fonts/复制到每镜输出并纳入证据绑定；CSS自播放关闭，所有运动由确定性cue/tws驱动。
- #head及#chart是内容契约，按composition选择主卡、开放桌面、筛选、文档、卡墙或图解；仅主卡场景要求cardFrame/cardInner，图形区≥55%。HTML/SVG/Manim共用visual-style.json，不重新选主题，不用HTML替代严格数学。
- 原片商标、人物、论文缩略图、300张计数和文案不默认带入新片；仅作为原样板参考保留其必要文件。
- 为兼容已有任务/会话，内部保留swiss_shots/swiss_production/swiss_shot_checks与swiss_production.py历史名称，不代表Swiss美术。回执额外绑定style_id，旧风格不能放行。
- 人工停点和音频门禁继续使用既有执行器；媒体交付只做本地技术检查；不另建流水线、不代替人工批准。模板/字体/规则/媒体变化后重验对应产物。

字体来自Google Fonts的ZCOOL KuaiLe、Baloo 2和Long Cang，均为OFL 1.1，文本保存在fonts/；不安装系统字体。所选样板的来源、裁剪及许可见SOURCE.json和LICENSE。

2026-11-27 使用本地 skill-creator 整理 SKILL.md：明确规划与制作的输入输出，增加可解析的JSON插槽例子，说明秒/毫秒、逐镜时长、来源角注和CSS作用域。此项只改项目说明；上游模板、字体、导出桥接与许可保持原有版本，未宣称新增渲染验证。实际角色提示词按具体配方加载本skill。

2026-11-28 针对实际成片构图重复，扩充 SKILL.md 的组件用途与动作对照，并由 swiss_production.skill_context 从同一原件提取类组件 CSS 供分镜和 worker 使用。仅公开原件已经包含的组件，说明隐藏状态、固定 ID 和关闭 transition 后的确定性补间；没有引入其他主题或复制底层引擎。母版原字节及 SOURCE.json 中的模板 SHA256 保持不变。

后续修正真正解除全屏大卡限制：swiss_production将原件内容ID选择器映射到作用域内的tpl-*类并实际装配，复用原规则而非重写组件；分镜composition与所需组件在渲染前核对。导出桥接只调整内容区几何位置，给原稿字幕留下底部240px，不修改原件、时钟或素材。composition由协调者写入既有shot-plan，worker和审核读取，生命周期与镜头计划一致；变更随plan_sha和请求指纹使相关源码、媒体与审核失效。

2026-11-30 按用户要求在项目 compose_shot 装配层移除原模板左下 #chap 镜头编号与右下 #src 来源提示，不写入导出页或成片；来源仍保存在 shot.source 与产物元数据。此裁剪只改变项目装配，上游原件与 SOURCE.json 的 SHA256 保持不变；不修改已有视频。
