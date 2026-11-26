# ManiMind 执行适配

上游 SKILL.md、references 与 assets/template.html 按 SOURCE.json 固定版本原样保留。本文是本项目调用契约，优先于上游关于播放器、素材、审批和外部依赖的默认操作。

- 用户已授权统一 Swiss 风格与直接制作。coordinator 在实测音频后输出镜头分配表，不再重复申请分镜批准；原有 reviewer 与最终人工审核仍必须执行。
- 一段声音可拆多个 HTML 镜头，每镜15至45秒。整段不足15秒时允许单镜覆盖实测时长，不补静音、不改旁白。起止时间连续覆盖该段 WAV。
- 本包正式支持内建图表与按需 diagram-design 类型文档。archify 未接入执行器、lieflat 未安装且为 NC 许可，均不允许声称已调用；用内建等价图型。数学几何/点云扩充为 builtin:geometry/scatter，仍须给出内容匹配理由。
- 全片风格已经选择，diagram-design 的首次风格设置使用 configs/visual-style.json，不再发起网站品牌问卷。B类只适用于确有拟真界面的镜头，不能靠分类绕过统一风格。
- HTML worker 只返回 JSON 插槽 css/markup/cue_code。程序复制上游模板后仅替换画面、cue、标题、角注、DUR。禁止输出整页、改写 tokens/组件/底盘。CSS 每个选择器以 `#shot-content ` 开始。markup 含 #head（eyebrow+h1）和 #chart（主体图形区≥55%）。
- cue_code 使用上游 on(毫秒,callback)、tws、eo、cnt、after；$与$$分别在本镜可改画面层内选择单个/多个元素，不允许直接使用document/window访问底盘。每个 cue 注释写相对秒数与本段真实口播原句。动画用 tws 的 e+f 字段更新姿态；禁止 setTimeout、外链、CSS 自播放或重写时钟。开场/中段/高潮/结束均应可见、有意义。
- export-bridge.js 只在本项目渲染中装配：隐藏播放器、HUD，关闭音效和 CSS 自动过渡，改用确定性时钟推进原 cue/tws 引擎；倒退 seek 须重载页面。每镜独立 HTML，原底盘和模板文件不改写。离线字体用本机字体统一回退，标题与角注字号按共享visual-style.json追加导出覆盖，不改上游组件原件。不复制鱼、GIF、片头或其他成片素材。
- 检查实际 MP4 的至少四关键时点并保留逐秒 OCR/色板报告；浏览器 pageerror/console.error 为零，实测 #chart 分配区域≥55%。区域面积只证明版面分配，不证明图形画满或审美。reviewer 逐镜提供 system/flatness/hierarchy/chart_match 四问的具体证据，缺失或失败阻断审阅视频和批准。index 总览列章节、镜头、时长、图型及A/B。
- 所有返修通过 worker 同契约重生成，失败保留回执，最多两次；不改 QA 阈值、不手改影片源码或报告冒充通过。
