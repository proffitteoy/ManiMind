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
2. 先设计元素充分显示时的布局，检查图形和标签。建议图形区域占画面的 55% 以上；面积测量只作诊断。
3. 沿用暖纸桌面、金边卡片、奶油色内页、彩色属性槽和贴纸。标题 ZCOOL KuaiLe，西文 Baloo 2，少量批注 Long Cang，正文 Microsoft YaHei；程序本地加载字体。
4. 按对应旁白让对象出现、移动、比较或收拢。相邻镜头继承仍有用的对象，最后状态保持到本镜结束。

原片商标、人物、论文截图、文案和计数不自动成为新片内容。连续几何与严格推导按已批准的媒介分工交给 Manim，不在 HTML 中重写数学结论。

## 内容结构与文字

`markup` 包含 `#head` 和 `#chart` 内容区域。分镜的 `composition` 决定实际场景，不能一律套大金框；只有 `card` 使用 `#chart.cardFrame > .cardInner`。其余场景的 `#chart` 保持开放，组件分别排布。

| composition | 实际必需组件 | 场景组织 |
| --- | --- | --- |
| card | `.cardFrame`、`.cardInner` | 单个对象的图形和属性 |
| workbench | `.mini` | 开放桌面：对象沿操作路径变化、对比或汇聚 |
| filter | `.mini`、`.tpl-filter`、`.fbtn` | 同一批对象接受筛选，命中与未命中呈不同状态 |
| document | `.tpl-doc`、`.oli` | 对象汇聚成文档，逐项形成结果；可配便笺或手写 |
| wall | `.tpl-wall`、`.slot`、`.sc` | 对象逐个归入集合，保留分类与位置关系 |
| diagram | 开放图解 | 图形直接在纸面展开，适合关系图、点云和坐标图 |

程序校验选型与实际组件，不符合时返回worker修复。相同对象仍需连续；根据解释任务改变布局，而非机械轮换样式。

| 组件 | 用途 |
| --- | --- |
| `.cardHead` / `.cardName` | 当前对象的编号和名称 |
| `.attr` | 属性槽：`aQ` 蓝、`aM` 紫、`aC` 绿、`aW` 红 |
| `.cardTags` / `.ctag` | 类别贴纸 |
| `.mini` / `.strip` / `.ln` | 小卡、色条和摘要线 |
| `.slot` / `.sc` | 收纳位置与收纳卡片 |

有些组件默认隐藏或缩小。静止显示时使用相应的 `fill/stick/on` 状态；运动由 `tws` 写入样式，导出时 CSS transition 关闭。

`visual_references.references.component_css` 携带从原模板提取的实际组件 CSS。先查看默认尺寸、opacity 和 transform，再选择内容组合；只改字号、颜色和一条 SVG 路径会浪费模板提供的叙事动作。

### 同一上游素材库的补充物件

`references/components.css` 选取 AI_Animation 同系列已有的笔记本、胶带便签、路线站点、步骤印章，按当前卡片墙的色板、字体和字幕区裁剪。它随 `component_css` 自动装配；仅补物件，不引入原片其他主题、人物、文案、舞台或播放器。来源与具体裁剪见 SOURCE.json/ADAPTATION.md。矩阵、投影、曲线、点云等数学演示优先交给 Manim，不为这些图再造 HTML 组件。

| 物件 | 类名与结构 | 适合的动作 |
| --- | --- | --- |
| 双页笔记本 | `.lib-notebook > .lib-page + .lib-page.lib-page-right`，内部叠 `.lib-spine`、`.lib-rings` | 左页已有信息，右页展开笔记或条件；用tws改变右页rotateY与opacity |
| 胶带便签 | `.lib-note` 内含 `.lib-tape`、`.lib-note-title`、`.lib-note-text`；可加 `.lib-note-green/red` | 把重点贴在对象旁边，再随对象一起收拢；不是旁白全文卡 |
| 路线站点 | `.lib-route` 内SVG `.lib-route-line` 和绝对定位的 `.lib-station`；站点含 `.lib-station-dot` 与 `.lib-station-label` | 对象或阅读进度沿路线推进，站点逐个打开；说明内容承接，不冒充数学轨迹 |
| 步骤印章 | `.lib-stamp > .lib-stamp-box` 内 `.lib-stamp-title`、`.lib-stamp-detail`；可加 `.lib-stamp-green/red` | 某一步完成才盖章；短词表示实际状态，不随意添加评分或认证 |
| 文件夹与散页 | `.lib-folder`内`.lib-folder-paper`、`.lib-folder-tab`、`.lib-folder-front` | 文件抽出、归档、汇聚；散页可放当前项目标题或实际缩略图 |
| 牛皮纸档案袋 | `.lib-dossier`内`.lib-dossier-back`、`.lib-dossier-paper`、`.lib-dossier-front`和`.lib-dossier-flap` | 封口翻开，内页先从上方抽出；完全离袋后再移旁展开 |
| 翻面明信片 | `.lib-postcard > .lib-postcard-rotor`内两个`.lib-postcard-face`，背面加`.lib-postcard-back` | 正面提出问题，转到背面展示回应；tws改变rotor的rotateY |
| 横向比较天平 | `.lib-balance`内pillar/base/beam与两个`.lib-pan`，右盘加`.lib-pan-right`；盘内chain/dish/load/label均加lib-前缀 | 梁倾斜与左右盘高度同时变化；仅表示定性比较，不冒充定量秤重 |
| 齿轮组 | `.lib-gears`内SVG `.lib-gear-large/medium/small`，齿/轮体/轴心用`.tooth/.body/.body2/.hub` | 同一时钟驱动相邻轮反向转动，表示步骤协作；不作机械仿真 |
| 逐步点亮进度链 | `.lib-progress`内`.lib-progress-node`与`.lib-progress-link > i`；节点含dot/label并加lib-progress-前缀，完成加`.lib-progress-done` | 完成一个真实步骤才点亮节点，再用tws展开到下一步的连线 |

例如便签的markup片段：`<aside id="s1-note" class="lib-note"><i class="lib-tape"></i><b class="lib-note-title">待核对条件</b><p class="lib-note-text">范围是否一致？</p></aside>`。用本镜CSS安排位置；用 `on(0,()=>tws.push({t:0,d:600,e:eo,f:p=>{$('#s1-note').style.opacity=p;$('#s1-note').style.transform='translateY('+(-40*(1-p))+'px) rotate(-3deg)';}}));` 贴入。除 `#head/#chart` 外自有ID仍加镜头前缀，所有补间都按实测音轨安排。

新物件不替代原 `composition` 契约：笔记、便签、印章可配合既有 `.mini` 做workbench；文档仍用 `.tpl-doc/.oli`，卡墙仍用 `.tpl-wall/.slot/.sc`。默认笔记本1200×560、路线1500×500、便签350px宽、印章196px；放在1792×660内容区内，不机械把每种物件同时塞进一镜。笔记本的右页与所有新物件默认可见，隐藏初态在本镜cue中显式设置。

补充物件默认尺寸：文件夹460×330、档案袋380×470、明信片1100×520、天平840×370、齿轮组460×340；进度链按节点数展开。自有ID仍加本镜前缀；抽页、翻面、转齿轮、梁和盘的联动全部写入cue/tws，不添加CSS自播放或新时间轴。新的图型无需换主题，数学点云/连边/填面由Manim承担。当前新增物件共10类，源码与来源在references/components.css和SOURCE.json。

### 档案袋：先向上抽出，再移旁展开

袋前片遮住尚在袋内的纸。开封后保持纸的横坐标不变，向上抽到纸的底边越过袋口，之后才横移和放大。不可直接从侧面穿过袋前片。下面是6秒的完整插槽示例，制作时按本镜实测时长重排事件，并替换为本镜ID、标题和来源内容。

```json
{
  "css": "#shot-content #s1-dossier{position:absolute;left:230px;top:300px;transform:scale(.7);transform-origin:top left}#shot-content #s1-page{transform-origin:top left}",
  "markup": "<div id=\"head\"><div class=\"h1\">档案袋 · 从上方抽出内页</div></div><div id=\"chart\"><section id=\"s1-dossier\" class=\"lib-dossier\"><div class=\"lib-dossier-back\"></div><article id=\"s1-page\" class=\"lib-dossier-paper\"><b style=\"font-family:ZCOOL KuaiLe;font-size:34px\">问题与条件</b><p style=\"margin-top:24px\">关键定义<br>证明使用的假设<br>结论适用范围</p></article><div class=\"lib-dossier-front\"><div class=\"lib-dossier-title\">研究档案</div><div class=\"lib-dossier-caption\">SOURCE NOTES</div></div><div id=\"s1-flap\" class=\"lib-dossier-flap\"></div></section></div>",
  "cue_code": "on(300,()=>tws.push({t:300,d:1000,e:eio,f:p=>$('#s1-flap').style.transform='rotateX('+(-168*p)+'deg)'}));\non(1300,()=>$('#s1-flap').style.zIndex=0);\non(1500,()=>tws.push({t:1500,d:1200,e:eo,f:p=>$('#s1-page').style.transform='translate(0px,'+(-430*p)+'px)'}));\non(2900,()=>{$('#s1-page').style.zIndex=4;tws.push({t:2900,d:900,e:eio,f:p=>$('#s1-page').style.transform='translate('+(1050*p)+'px,-430px)'});});\non(3900,()=>tws.push({t:3900,d:1200,e:eio,f:p=>$('#s1-page').style.transform='translate(1050px,'+(-430+245*p)+'px) rotate('+(2*p)+'deg) scale('+(1+(1/.7-1)*p)+')'}));"
}
```

示例将袋子缩放到0.7并放低，为上方完整抽页留出空间；纸在抽出阶段保持z-index=1，袋前片保持2。完全离袋后纸才升到4，依次横移、下移和放大；不要同时侧移和上抽。保持底部字幕区和主标题区域留白。

### 按内容选择组件与动作

| 需要讲清的变化 | 可用组合 | 对应动作 |
| --- | --- | --- |
| 一个对象有哪些信息 | `.cardHead`、`.cardArt`、`.attr.aQ/aM/aC/aW`、`.ctag` | 对象卡先入场，随原句填入属性槽，贴上类别贴纸；图形占主体。 |
| 样本怎样分组或筛选 | 多张 `.mini`、`.strip`、`.fbtn` | 当前条件按钮压下，命中卡突出，其他卡淡去；保留同一批对象。 |
| 多个输入怎样组成结果 | `.mini` 与 `.slot/.sc` | 输入卡沿路径移动、汇聚到收纳位，展开所得结构；不要只画静态盒子加箭头。 |
| 对象或方法的比较 | 两张对象卡、属性槽、类别色 | 同一属性先后填入并对齐比较；没有数值证据时只呈现定性关系。 |
| 一条流程怎样执行 | 物件卡、槽位、局部 SVG 图解 | 对象从输入位移动到处理位并改变，再收纳结果；SVG 负责真实对象形态。 |
| 已得到什么结果 | `.oli`、小卡汇聚与少量重点贴纸 | 回收前面已经出现的对象，突出本片得到的关系，避免另加一屏长文字总结。 |

原片的固定ID样式已自动提取并装配为组件类：`#filter → .tpl-filter`、`#doc → .tpl-doc`、`#wall → .tpl-wall`、`#sticky → .tpl-sticky`、`#goldZone → .tpl-goldZone`、`#goldw → .tpl-goldw`、`#pen → .tpl-pen`，标题、计数器、飞纸、星爆、主卡和印章同样以`tpl-原ID`调用。后代与状态规则同步转换，例如`.tpl-doc .dh`、`.tpl-wall.show .slot::before`。只需给节点自己的ID加本镜前缀，不必复制整段CSS或保留原片ID。

原尺寸与绝对位置面向原片，需要在本镜CSS中重新排布；默认内容区为1792×660，位于画面(64,166)，底部240px留给字幕。`.mini` 原尺寸只有116×156，标签随任务重新布局；`.attr/.ctag/.mini/.oli/.slot/.sc` 的隐藏状态必须在cue中显式控制。导出关闭transition和keyframes后，opacity、transform、位置、宽度、扫光与wash的scaleX应由`tws`补间，切class只设终态。原片图片、人物、数字和音效不自动带入。

先说明本镜选择的组件怎样帮助理解原句，再写动作。相邻镜头可延续对象，并按内容改变构图与操作；不为“多样性”强塞无关组件，也不把所有镜头做成大金框里几行字。画面底部预留独立字幕区，不把正文标签与来源塞进字幕区域。

画面不显示左下镜头编号、右下来源角注或制作提示，也不要在内容层重建这些提示。来源只写入镜头计划的 source 字段及产物元数据。每帧以最多 70 个阅读单位、单条短标签最多 26 单位为设计建议；长解释放在旁白，文字密度仅作非阻断诊断。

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

程序复制原模板，再装入三个字段，不把模板全文交给模型重写。审核使用浏览器错误报告、实际 MP4 四关键帧、逐秒 OCR、色板和当前文件指纹。只报告实际取得的结果，这些记录只反映实际执行与测量，不形成 AI 画面否决。
