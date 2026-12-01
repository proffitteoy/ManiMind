# Manim 场景组件与用法

这些是供现有 worker 复用的 skill 示例和轻量函数。生成/修复请求会读取 components.py；只将用到的函数与原生 Manim 导入写入当前场景文件，不导入 MF_Tools/manim_dsa，也不安装插件或更换渲染器。只保留一个 Scene 类，组件函数不创建新的制作流程。

## 选型

| 要解释的动作 | 可用片段 | 注意事项 |
| --- | --- | --- |
| 移项、展开、约分时追踪符号 | transform_glyphs | 明确单字符串 MathTex 的字形对应，完整列出映射 |
| 展示数组索引与数值交换 | indexed_array / swap_array_values | 数值移动，索引留在原位置 |
| 展示有向关系与路径 | directed_graph / highlight_path | 调用者提供节点、位置、方向与路径，不计算或证明图算法 |

coordinator 在已有 worker_instructions 记录所需片段、初态/末态及对应旁白。简单整式变化可直接用原生 TransformMatchingTex；GL 使用对应后端原生 API。这些示例只覆盖 CE。

组件选择须满足 `worker_instructions.visual_elements` 的对象、原句、操作与结论，并用 `math_object_id` 对应数学构造。符号移动不证明等式成立；数组交换必须保持索引位置；路径高亮只能沿给定有向边。locator 使用实际 Python 对象名，便于从帧中问题回到定义和动画语句。不要仅为使用组件增加无含义的框、箭头或计数。

## 公式符号追踪

```python
before = MathTex(r"x+1=2", color="#211F1C")
after = MathTex(r"x=2-1", color="#211F1C").move_to(before)
self.play(Write(before), run_time=1.0)
formula = transform_glyphs(self, before, after,
    [([0], [0]), ([1], [3]), ([2], [4]), ([3], [1]), ([4], [2])],
    run_time=1.5)
```

映射是实际排版后的字形索引，不是 TeX 字符串偏移。上例只适用于这一对单字符串公式；分数、括号、重复符号或多个 MathTex 参数需要重新检查。([], [i]) 表示出现，([i], []) 表示消失；必须显式覆盖全部字形。函数会把末态整理为 after，不留下变形后的碎片。复杂映射不确定时先用局部样片检查，不能猜测索引。

## 数组与有向路径

```python
array = indexed_array([3, 1, 2]).move_to(UP)
self.play(Create(array), run_time=1.0)
swap_array_values(self, array, 0, 1, run_time=1.0)

graph = directed_graph(["A", "B", "C"], [("A", "B"), ("B", "C")],
                       {"A": LEFT*2, "B": ORIGIN, "C": RIGHT*2}).shift(DOWN)
self.play(Create(graph), run_time=1.0)
highlight_path(self, graph, ["A", "B", "C"], run_time=0.8)
```

返回的都是现有 Manim VDict/DiGraph，不使用新的业务类型。array['values'] 是交换后顺序的数值对象，array['indices'] 固定；graph.vertices 与 graph.edges 使用原生访问方式。示例色板为暖纸上的深墨与红色焦点，实际场景按共享 visual-style.json 调整，底部留出字幕区。

函数内部 play 的 run_time 计入当前镜头总时长；不要重复计算或另外补齐固定尾停。组件不配音、不装字幕、不读取音频，也不负责导出。原 worker 用真实计算、源码和实际帧自查实现；组件库、结构校验或技术成功不证明数学/语义正确，不增加独立 AI 画面否决。内容与最终验收由用户决定。

## 来源与裁剪

transform_glyphs 从 MF-Tools 1.4.10 的字形映射逻辑裁成一个函数，保留原 MIT 署名与许可证，去掉自动后端、SVG 全局修补、其他工具和整个插件导入。数组与图函数是参考 manim-dsa 交互示例编写的原生 Manim 片段，未复制其运行库。下载原件、许可声明及当前文件 SHA 见 SOURCE.json、licenses/。只借鉴组件，不引入上游安装器、编排或渲染路径。
