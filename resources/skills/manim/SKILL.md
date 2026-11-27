---
name: manim-animation
description: 为 ManiMind 生成或修复 Manim 数学动画场景，用于公式推导、几何构造和连续参数变化。读取已确认旁白、分镜、实测时长和指定后端，输出单个 Python 场景；配音、字幕和交付由项目编排处理。
---

# Manim 数学动画

把当前分镜的数学关系画清楚，让动画配合已录好的讲解。原文作者为 ericksun（孙自翔），本文件的来源和项目裁剪见 [README.md](README.md)。

## 输入与输出

开始前读取当前任务的 `scene_class`、`render_backend`、`storyboard_entry`、已确认旁白、公式目录、`visual_beats` 和 `visual_references.font_paths`。画布和样式遵循仓库 `configs/visual-style.json`。`storyboard_entry.duration_seconds` 是实测配音秒数；`narration` 是当前旁白，`narration_text` 仅兼容旧输入。

只返回完整 Python 代码，不加 Markdown。定义一个场景类，类名与 `scene_class` 一致。

| 后端 | 导入 | 公式与创建动画 |
| --- | --- | --- |
| `manimce` | `from manim import *` | `MathTex`、`Create` |
| `manimgl` | `from manimlib import *` | `Tex`、`ShowCreation` |

使用指定后端的原生 API，不通过更换后端处理报错。缺少可信时长或公式含义不明时回报具体缺项，不自行估时或改写数学内容。

## 制作步骤

1. 核对公式、点、连边和区域的含义，示意图也要内部一致。
2. 先设计元素充分显示时的布局，检查图形、公式和文字是否重叠。使用共享卡片墙的暖纸、金边奶油色内容区和深色标题条。
3. 按 `visual_beats` 让对象出现、变换或高亮。保留下一镜仍需使用的对象，不在每段重新清屏和开场。
4. 给动画和停留写明确时长，总和等于实测音轨时长。停留对应讲解需要，不给每个公式统一加停顿。
5. 检查结尾状态和下一镜如何承接，再交给项目渲染和审核。

### 时长示例

下面只演示 CE 时长分配；实际任务替换类名、内容和实测值，补齐共享样式。

```python
from manim import *

class ProjectionScene(Scene):
    def construct(self):
        duration = 12.5  # 当前任务给出的实测值
        equation = MathTex(r"P^2=P", color="#211F1C")
        self.play(Write(equation), run_time=2.0)
        self.wait(1.0)
        self.play(Indicate(equation), run_time=1.5)
        remaining = duration - 4.5
        if remaining < 0:
            raise ValueError("动画安排超过实测音轨时长")
        if remaining > 0:
            self.wait(remaining)
```

不足时只补剩余时间，超时就调整动作。`self.wait(max(remaining, 2))` 会在剩余不足两秒时造成超时；不采用这种写法，也不额外强加结尾两秒。

## 数学与代码检查

- 公式使用当前后端的数学排版对象，中文说明用 `Text`；不把整篇旁白放到画面上。
- 分步显示要对应讲解，不规定每个公式都先左后右。
- 初始化时创建公式；动态数值用 `DecimalNumber` 或更新已有对象。不要在 `always_redraw`、updater 或逐帧回调里创建 `Tex/MathTex`。
- 字体按输入的本地路径注册，不安装系统字体或下载素材。代码长度由实际内容决定，不为凑行数压缩代码。
- 配音、ASR、字幕与最终拼接由 ManiMind 处理；场景不调用 TTS、不装配音插件、不变速。

本目录只有说明文档，没有 `scripts/run_pipeline.py` 和 `scripts/check_environment.py`。检测与渲染使用项目现有的 `bootstrap.py`、`worker_adapters.py`，不调用缺失脚本。

修复时读取真实日志，保留类名、后端、数学含义和时长，只改造成失败的部分。代码检查通过只说明可以继续验证，实际画面和人工确认仍由既有流程完成。
