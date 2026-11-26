---
name: manimind-card-wall
description: 固定使用用户指定的AI_Animation卡片墙样板，生成音频驱动的图解和数学视频。
---

# 唯一卡片墙风格

用户指定 video-shot-demos/assets/examples/doubao-paper-detective/shot-4-5_卡片墙越攒越好用.html。原件固定在assets/template.html，来源与SHA256见SOURCE.json。其他风格不再选型或轮换。UPSTREAM-SKILL.md仅供溯源，其风格轮换、角色强制出场和音效要求被本项目约定覆盖。

## 视觉与组件

- 暖纸桌面、轻纸纹、黑色标题缎带、金边集换卡、奶油色卡内页、圆角彩色属性槽、贴纸标签、卡片汇聚收纳。禁止退回Swiss、黑板或霓虹科技。
- 统一读取configs/visual-style.json；项目内字体ZCOOL KuaiLe（标题）、Baloo 2（西文）、Long Cang（少量批注），正文Microsoft YaHei。
- 母版保留所选样板的CSS组件和播放器/cue/tws；按程序复制，不把整份HTML喂给模型重写。
- HTML markup必须有#head（eyebrow/h1）及#chart.cardFrame，卡内内容放.cardInner。复用.cardHead/.cardName/.attr/.cardTags/.ctag/.mini/.slot/.sc/.strip/.ln；类别槽aQ蓝、aM紫、aC绿、aW红。
- 卡内可承载SVG图形、点云、数据图、流程；不要求每句都变成文字卡。图形区域≥55%，最多70阅读单位，不照搬旁白或缩字强塞。
- SVG/Manim共用暖纸、深墨、金边圆角、标题缎带和类别色。连续几何、参数变化、数学推导交Manim；HTML负责关系、流程、整理和总结。
- Manim设置config.background_color='#F0E5C8'；用RoundedRectangle制作奶油色内容区和金边，用深色Rectangle与浅色标题构成缎带。用with register_font(项目内字体路径)创建ZCOOL KuaiLe的Text，保持字形一致。
- 原片的品牌、人物、论文、文字及计数不自动复制。数据有来源，教学图注明示意。

## 音频与镜头

组件结构示例（文字与数据替换为当前项目，尺寸与字号按主画布放大）：

```html
<div id="head"><div class="eyebrow">构造 · 示意</div><div class="h1">当前问题</div></div>
<div id="chart" class="cardFrame"><div class="cardInner">
  <div class="cardHead"><span class="no">当前对象</span></div>
  <div class="cardName">短名称</div>
  <div class="attr aQ fill"><div class="wash"></div><span class="lab">问题</span><div class="txt">短标注</div></div>
  <svg viewBox="0 0 1600 500"><!-- 当前图形 --></svg>
  <div class="cardTags"><span class="ctag t1 stick">类别</span></div>
</div></div>
```

`mini`是小卡，含彩色`strip`和摘要线`ln`；`slot`内的`sc`组成收纳墙。原组件默认可能隐藏或缩放，使用fill/stick/on等类表示落定状态；入场、贴入和聚拢的中间帧用tws写入style，不依赖已禁用的CSS transition。

- 只读已认可旁白、实测WAV和当前镜头，禁止改脚本、拉伸配音。
- 连续覆盖实测时长；每镜15–45秒，整段不足15秒可单镜，跨镜继承对象和符号。
- 只返回JSON字符串字段css、markup、cue_code。CSS选择器以#shot-content 开头，不改全局、底盘、字体或时间线。
- cue用on(ms,callback)、tws.push({t,d,e:eo,f:p=>{...}})，也可ei/eio。原样板没有cnt/after，不假定存在。相对本镜零点，注释引用口播原句。
- 用$、$$查询本镜节点；禁document/window、网络、计时器、eval和CSS自播放。弹出、旋转、贴入、聚拢由tws逐帧驱动。

## 审核

浏览器零错误、实际MP4四关键帧/逐秒OCR/色板与模板/插槽/媒体/字体指纹进入既有审核链。逐镜四问检查风格组件、材质与可读性、层级、内容匹配；不得将旧Swiss的“禁渐变和阴影”用于本风格。AI草案不能代替人工批准。
