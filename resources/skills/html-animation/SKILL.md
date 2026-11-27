---
name: manimind-card-wall
description: 为 ManiMind 规划或制作固定卡片墙样式的 HTML 镜头，用于关系图、流程、数据图和概念说明。读取已确认旁白、实测时长及镜头表；制作时返回 css、markup、cue_code 三个 JSON 字符串字段，由程序装配原模板。
---

# 卡片墙 HTML 动画

使用用户指定的 AI_Animation `shot-4-5_卡片墙越攒越好用.html`。原件在 `assets/template.html`，来源和 SHA256 在 `SOURCE.json`，项目适配见 [ADAPTATION.md](ADAPTATION.md)。`UPSTREAM-SKILL.md` 供溯源，其中的主题轮换、人物出场和音效要求不适用于当前项目。

## 先读当前任务

读取仓库 `configs/visual-style.json`，以及当前镜头、已确认旁白、实测音轨时长和 `visual_references`。

- 规划时按当前配方输出镜头表，连续覆盖实测时长。每镜 15–45 秒，整段不足 15 秒时用一镜。说明图形怎样表现原句，给真实来源或标明“示意”。
- 制作时只实现分配的一镜。镜头时长为 `end_seconds - start_seconds`，动画从本镜零点开始。
- 缺少可信时长或对象含义时指出具体缺项。已确认文字和声音只读，画面跟随音轨，不为动画改稿、拉伸音轨或另行配音。

## 先画清关系，再安排运动

1. 确定要看清的对象和关系。例如说明两组点的距离，就画点、连线与距离标注，不把整句旁白拆成文字卡。
2. 先设计元素充分显示时的布局，检查图形和标签。图形区域至少占画面的 55%；面积测量不能代替内容检查。
3. 沿用暖纸桌面、金边卡片、奶油色内页、彩色属性槽和贴纸。标题 ZCOOL KuaiLe，西文 Baloo 2，少量批注 Long Cang，正文 Microsoft YaHei；程序本地加载字体。
4. 按对应旁白让对象出现、移动、比较或收拢。相邻镜头继承仍有用的对象，最后状态保持到本镜结束。

原片商标、人物、论文截图、文案和计数不自动成为新片内容。连续几何与严格推导按已批准的媒介分工交给 Manim，不在 HTML 中重写数学结论。

## 内容结构与文字

`markup` 包含 `#head` 和 `#chart.cardFrame`；`#chart` 的第一个子元素为 `.cardInner`，其中放当前图形和少量短标签。

| 组件 | 用途 |
| --- | --- |
| `.cardHead` / `.cardName` | 当前对象的编号和名称 |
| `.attr` | 属性槽：`aQ` 蓝、`aM` 紫、`aC` 绿、`aW` 红 |
| `.cardTags` / `.ctag` | 类别贴纸 |
| `.mini` / `.strip` / `.ln` | 小卡、色条和摘要线 |
| `.slot` / `.sc` | 收纳位置与收纳卡片 |

有些组件默认隐藏或缩小。静止显示时使用相应的 `fill/stick/on` 状态；运动由 `tws` 写入样式，导出时 CSS transition 关闭。

每帧最多 70 个阅读单位，包括标题、全部标签和程序追加的来源角注；单条短标签最多 26 单位。先给来源留空间，不缩小字号来塞满文字。长解释放在旁白。

## 输出与时间控制

制作镜头时只返回合法 JSON，字段为 `css`、`markup`、`cue_code`，值均为字符串。不加 Markdown，不输出整页 HTML。

- 每个 CSS 选择器以 `#shot-content ` 开头，包括逗号后的选择器。只设置本镜内容，不改全局字体、模板或时钟。
- 保留 ID 为 `stage/cam/hud/introZ/chap/src/shot-content`；自有 ID 加镜头前缀。
- 不写 `:root`、`html`、`body`、`@` 规则、`url(...)`、外链或 `<script>`。直接嵌入 SVG，无需 `xmlns`。
- DOM 查询只用 `$`、`$$`。不用 `window/globalThis/document/performance/eval/Function`、网络、计时器或 `requestAnimationFrame`。
- 不读写 `tick/DUR/t0/paused/cues/__timelines`，局部变量也避开这些名字。
- 用 `on(ms, callback)` 和 `tws.push({t,d,e:eo,f:p=>{...}})`。`t/d` 均为毫秒，缓动还可用 `ei/eio`；没有 `cnt/after`，不另建 GSAP 时间线。

下面只演示合法结构。实际任务替换文字、图形和对应原句，动作应在当前镜头时长内完成：

```json
{
  "css": "#shot-content #s1-point { fill: #D0453E; }",
  "markup": "<div id='head'><div class='h1'>投影</div></div><div id='chart' class='cardFrame'><div class='cardInner'><svg viewBox='0 0 1600 600'><path d='M100 450H1400' stroke='#211F1C' stroke-width='8'/><circle id='s1-point' cx='500' cy='150' r='24'/></svg></div></div>",
  "cue_code": "/* 口播：把这个点投影到直线上。 */ on(0,()=>tws.push({t:0,d:700,e:eo,f:p=>$('#s1-point').setAttribute('cy',150+300*p)}));"
}
```

程序复制原模板，再装入三个字段，不把模板全文交给模型重写。审核使用浏览器错误报告、实际 MP4 四关键帧、逐秒 OCR、色板和当前文件指纹。只报告实际取得的结果，AI 草案不能代替人工观看。
