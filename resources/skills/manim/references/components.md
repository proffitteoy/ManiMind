# Manim 场景组件与用法

这些是供现有 worker 复用的 skill 示例和轻量函数。生成/修复请求会读取 components.py；只将用到的函数与原生 Manim 导入写入当前场景文件，不导入 MF_Tools/manim_dsa，也不安装插件或更换渲染器。只保留一个 Scene 类，组件函数不创建新的制作流程。

## 选型

| 要解释的动作 | 可用片段 | 注意事项 |
| --- | --- | --- |
| 移项、展开、约分时追踪符号 | transform_glyphs | 明确单字符串 MathTex 的字形对应，完整列出映射 |
| 展示数组索引与数值交换 | indexed_array / swap_array_values | 数值移动，索引留在原位置 |
| 展示有向关系与路径 | directed_graph / highlight_path | 调用者提供节点、位置、方向与路径，不计算或证明图算法 |
| 显示变量名并改变其值 | variable_box / set_variable_value | 对照 manim-dsa MVariable，保持变量框与名称，只替换数值 |
| 栈及后进先出操作 | stack / push_stack / pop_stack | 对照 manim-dsa MStack，初始列表从栈底到栈顶，容量显式给定 |
| 图的边权标签 | graph_weights | 对照 manim-dsa MGraph.weighted；权重由调用者给出，0也会显示 |
| 参数对应的实时数字 | tracker_number | 对照 MF-Tools DN，跟随同一个原生ValueTracker，数字用Text而非逐帧TeX |
| 参数滑块 | tracker_slider | 对照 MF-Tools VT_Slider，本版本由tracker驱动滑块，不反向覆盖tracker |
| 点云与逐点生成 | point_cloud / reveal_cloud | 使用给定坐标，保持点的顺序与身份；采样规则由当前数学任务给出 |
| 指定连边或按距离连边 | connect_cloud | 无向边去重，阈值为当前场景坐标中的欧氏距离，使用≤闭条件 |
| 三角形填面 | fill_cloud_triangles | 只填已有三条边的非共线三点；可自动找三团或显式指定 |
| 点的邻域圆 | cloud_neighborhoods | 半径显式给定，适用于平行xy平面的点；不把圆误称为三维球 |
| 点、边、面连续生长 | grow_cloud_complex | 新点云的Rips二维骨架，边与面共用同一尺度；不计算持续同调 |

coordinator 在已有 worker_instructions 记录所需片段、初态/末态及对应旁白。简单整式变化可直接用原生 TransformMatchingTex；GL 使用对应后端原生 API。这些示例只覆盖 CE。

组件选择须满足 `worker_instructions.visual_elements` 的对象、原句、操作与结论，并用 `math_object_id` 对应数学构造。符号移动不证明等式成立；数组交换必须保持索引位置；路径高亮只能沿给定有向边。locator 使用实际 Python 对象名，便于从帧中问题回到定义和动画语句。不要仅为使用组件增加无含义的框、箭头或计数。

## 点云、连边与填面

```python
cloud = point_cloud([(-1, -1), (1, -1), (1, 1), (-1, 1)])
reveal_cloud(self, cloud, run_time=1)
connect_cloud(self, cloud, threshold=2.0, run_time=1)  # 四边形成环
fill_cloud_triangles(self, cloud)                     # 还没有三团，不填面
connect_cloud(self, cloud, edges=[(0, 2)], run_time=0.6)
fill_cloud_triangles(self, cloud, [(0, 1, 2), (0, 2, 3)], run_time=0.8)

# 连续过程使用另一批未连边/填面/加圆的点；三条边齐备时才出现对应面。
growing = point_cloud([(0, 1.1), (0.95, 0.55), (0.95, -0.55),
                       (0, -1.1), (-0.95, -0.55), (-0.95, 0.55)]).shift(LEFT*2)
reveal_cloud(self, growing, run_time=1)
grow_cloud_complex(self, growing, 2.0, run_time=4)
```

点云返回原生VDict：`points`按输入顺序保存点；`edges`以排序二元索引、`faces`以排序三元索引访问；`balls`保存当前邻域圆。`connect_cloud`在threshold与edges中恰选一个，只添加新边；重复调用不会重画已有边。`fill_cloud_triangles`依据实际边集合，缺边的显式面会报错；共线面自动枚举时略过，显式指定时明确拒绝。两个函数先验证本次请求，再提交几何。点坐标须有限且互异，不暗中抖动或重新采样。

面积退化检查采用相对于两边长度的浮点容差，极近共线（夹角正弦不超过约1e-12）的面也不显示；不会因坐标整体变小而一律丢弃小三角形。它是可视化数值检查，不替代精确组合或数学证明。

连续生长固定同一批点，ε从0线性增加到max_distance：距离≤ε连边，三边齐备填面；显示圆的半径是ε/2。这是Rips二维骨架，不以三圆共同相交判面，不宣称Čech复形、高维单形或条形码。三维点可画边和面，但生长时须用 `show_balls=False`；圆只用于xy平面示意。可先整体平移/等比缩放点云，再按当前场景单位选择阈值；单独移动某个点后应重建边、面与邻域，不能把旧几何当成仍然有效。

这些新增原生函数由项目原创，沿用现有色板和渲染入口。依赖为标准库combinations/dist/isfinite与原生Manim对象；`grow_cloud_complex`在显示圆时依赖`cloud_neighborhoods`。几何状态只存在当前cloud，写入者为上述动作函数，消费者为当前场景渲染；移除cloud即结束，不写长期/会话状态。面枚举适合小点云，大点云应先选边或显式给出所需三角形。所有play计入镜头实测时长。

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

2026-12-01 扩充对照已下载的 MF-Tools 1.4.10 和 manim-dsa 0.4.0 原库，选取它们已有的同类对象与操作，沿用本文件原来的原生函数片段方式。后续按用户要求加入6个原创点云动作，当前共19个函数。

```python
variable = variable_box('i', 0).shift(LEFT*4 + UP)
items = stack([3, 7], capacity=4).shift(RIGHT*2 + UP*0.3)
self.add(variable, items)
set_variable_value(self, variable, 1, run_time=0.5)
push_stack(self, items, 9, run_time=0.8)
popped = pop_stack(self, items, run_time=0.8)

parameter = ValueTracker(0)
slider = tracker_slider(parameter, 0, 2).shift(DOWN)
number = tracker_number(parameter).next_to(slider, RIGHT)
self.add(slider, number)
self.play(parameter.animate.set_value(2), run_time=2)

weights = graph_weights(graph, {('A', 'B'): 0, ('B', 'C'): 3})
self.add(weights)  # 边移动时，标签跟随原生边的位置
```

`variable` 的 `box/value/label`、`stack_` 的 `container/slots/items` 均为原生对象。`slots` 是透明几何锚点，随整个栈移动/缩放，数量定义当前场景容量；`items` 是实际可见项。入栈返回新项，出栈返回已经移出的项，保持后进先出；满栈/空栈明确报错。先将整个栈加入场景，再调用操作；不要在中途改变容量或单独移动锚点。`graph_weights` 返回独立标签组，图删边/替换边时须重建对应标签；本片段不负责求权重或寻路。

数字、滑块和边权使用原生 updater，随场景对象存活，消费者是当前场景渲染；不写项目或会话状态。结束联动可调用对应对象 `clear_updaters()`，移除对象后不继续消费；更换tracker、边对象或范围时重新创建。滑块只在显示上夹紧到范围内，不改写参数的数学值。函数内部的play计入镜头实测时长。

新增函数用原来的暖纸/深墨/金色边框/红色焦点，沿用共享字体；请按镜头布局使用，不额外套成全屏卡片。只复制用到的函数和导入：变量、栈、边权及参数函数各自可用；点云连续生长的依赖按前节一并复制。

transform_glyphs 从 MF-Tools 1.4.10 的字形映射逻辑裁成一个函数，保留原 MIT 署名与许可证，去掉自动后端、SVG 全局修补、其他工具和整个插件导入。数组与图函数是参考 manim-dsa 交互示例编写的原生 Manim 片段，未复制其运行库。下载原件、许可声明及当前文件 SHA 见 SOURCE.json、licenses/。只借鉴组件，不引入上游安装器、编排或渲染路径。
