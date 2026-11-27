# ManiMind 卡片墙接入约定

用户于2026-11-25指定AI_Animation的shot-4-5卡片墙为唯一风格，并要求删除其他风格。此指令覆盖上游风格轮换与旧Swiss约定。

- assets/template.html是所选HTML的原始字节副本，绑定SOURCE.json的SHA256。装配只替换画面、原片专用cue、DUR、标题和来源，保留此页CSS组件、播放器与cue/tws引擎。
- 导出关闭片头/HUD、WebAudio与外链字体。项目fonts/复制到每镜输出并纳入证据绑定；CSS自播放关闭，所有运动由确定性cue/tws驱动。
- #head及#chart.cardFrame内的.cardInner是内容契约；图形区≥55%。HTML/SVG/Manim共用visual-style.json，不重新选主题，不用HTML替代严格数学。
- 原片商标、人物、论文缩略图、300张计数和文案不默认带入新片；仅作为原样板参考保留其必要文件。
- 为兼容已有任务/会话，内部保留swiss_shots/swiss_production/swiss_shot_checks与swiss_production.py历史名称，不代表Swiss美术。回执额外绑定style_id，旧风格不能放行。
- AI审核、人工停点和音频门禁继续使用既有执行器；不另建流水线、不代替人工批准。模板/字体/规则/媒体变化后重验对应产物。

字体来自Google Fonts的ZCOOL KuaiLe、Baloo 2和Long Cang，均为OFL 1.1，文本保存在fonts/；不安装系统字体。所选样板的来源、裁剪及许可见SOURCE.json和LICENSE。

2026-11-27 使用本地 skill-creator 整理 SKILL.md：明确规划与制作的输入输出，增加可解析的JSON插槽例子，说明秒/毫秒、逐镜时长、来源角注和CSS作用域。此项只改项目说明；上游模板、字体、导出桥接与许可保持原有版本，未宣称新增渲染验证。实际角色提示词按具体配方加载本skill。
