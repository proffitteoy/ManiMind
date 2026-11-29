# 英文数学口播对照表

转换与独立审核共用。保留中英文正文，数学表达式统一用英文读法；字母按英语读音，不写汉字音译。以下为结构示例，不是静态替换字典，不授权省略公式、改稿或跳过API审核。

## 来源与适配范围

- 原中文表实际参考：[MathCAT 中文（繁体）SimpleSpeak_Rules.yaml](https://github.com/daisy/MathCAT/blob/main/Rules/Languages/zh/tw/SimpleSpeak_Rules.yaml)，2026-11-28，Git blob `af8eed96947d4bcfda819fb5d4af769da3ea5bbc`。仅保留其分式、根式及幂需明确作用域的结构经验；该中文文件不作为英文措辞来源。
- 方法参照：[Speech Rule Engine](https://github.com/Speech-Rule-Engine/speech-rule-engine)按语义树生成数学读法。这里只借鉴结构化处理，不引入或复制引擎实现，不声称执行了SRE或MathCAT英文规则。
- 2026-11-29按用户要求改为英文读法。下表英文措辞、实空间、区间和同调等均为ManiMind原创项目适配，替换原中文口播例子是为了避免给中英配音继续发送汉字音译规则。仍需当前数学语境和独立审核。

## 结构、推荐读法与易错点

| 书面式 / 结构 | 推荐英文口播 | 核对重点 |
| --- | --- | --- |
| `a/b`、`\frac{a}{b}` | a divided by b | 分子在前、分母在后，不能颠倒。 |
| `(a+b)/c` | the sum of a and b divided by c | 整个和为分子，不能读成a plus b divided by c。 |
| `a/(b+c)` | a divided by the sum of b and c | 整个和为分母，嵌套分式明确内外范围。 |
| `a²`、`a³`、`a^n` | a squared; a cubed; a to the power of n | 区分幂与乘法、上下标，复合指数明确范围。 |
| `sqrt(a+b)`、`\sqrt{a+b}` | the square root of the sum of a and b | 根号覆盖整个和。 |
| `x_i`、`x₁` | x sub i; x sub one | 下标不读成乘法或幂，不残留下标字形。 |
| `x'`、`f'(t)` | x prime; the derivative of f at t | 仅在求导语境成立时用derivative，否则保留prime身份。 |
| `sin t`、`cos t` | sine of t; cosine of t | 按英文数学函数读，不使用汉字音译。 |
| `sin² t` 与 `sin(t²)` | the square of sine of t; sine of the square of t | 前者函数值平方，后者自变量平方；上下文可能有歧义时明确说the square of t。 |
| `f^{-1}(x)` | the inverse of f evaluated at x | 仅在反函数语境成立；否则核对是否为倒数或其他记号。 |
| `a≥b`、`a≤b`、`a≠b` | a is greater than or equal to b; a is less than or equal to b; a is not equal to b | 保留比较方向、等号与否定。 |
| `a∈A`、`A⊆B`、`A∪B`、`A∩B` | a is an element of capital A; capital A is a subset of capital B; capital A union capital B; capital A intersection capital B | 大小写对象需要消歧，不补定义。 |
| `sum_{i=1}^n a_i`、`\sum_{i=1}^{n}a_i` | the sum of a sub i for i from one to n | 保留求和变量、项和上下限。 |
| `\int_a^b f(x) dx` | the integral from a to b of f of x with respect to x | 保留上下限与积分变量，复杂项明确范围。 |
| `3×3`、`3.14`、`15%`、`−2` | three times three; three point one four; fifteen percent; negative two | 数值按语境，连字符不自动是负号。普通正文数字可原样保留。 |

## 本项目语境适配

| 书面式 | 推荐英文口播 | 适用条件 |
| --- | --- | --- |
| `R⁹`、`\mathbb{R}^9` | nine dimensional real space | 当前对象为实向量空间，保留数域及维数。 |
| `(b,d)` / `[b,d)` | from b to d, excluding both endpoints / from b to d, including b and excluding d | 已确认为区间；若为坐标对，应读坐标。不重复区间外已出现的名称。 |
| `H_1`、`H1` | first homology; H sub one | 只有原稿已定义为同调时才使用语义读法，否则保留符号身份。 |
| `β₁` 与 `Betti-2` | beta sub one; Betti two | beta符号与Betti名称不同，命名连字符不读负号。 |
| `N−(d−1)τ` | N minus the product of the quantity d minus one and tau | 最外层为减法，乘积整体是被减去的对象。 |
| `N≥(d−1)τ` | N is greater than or equal to the product of the quantity d minus one and tau | 保留整个右侧乘积及比较方向。 |
| `x(t+(d−1)τ)` | x evaluated at t plus the product of the quantity d minus one and tau | 保留函数和完整自变量，不能只说采样值。 |
| `d≥2m+1` | d is greater than or equal to two times m plus one | 保留加一和比较方向。 |
| `τ=6T/d` | tau equals six times capital T divided by d | 与小写t区分；未定义时不推断T是周期。 |

同一公式有t/T或x/X时用lowercase/capital或原稿已定义的对象名称区分。普通英文、专名及模型名保留英文，必要缩写可写作G R U等字母拼读，不译成中文音译或重复展开定义。
