# 视频生产架构实施与验收

本轮目标是降低单镜头请求工作量，并让已批准的独立镜头持续补位、可靠提交。
保留 LangGraph、SQLite 请求账本和现有渲染器。用户继续决定画面和最终交付。

## 基线与边界

- 开发基线：`f6ac5c934ced3aa2d94b1a428b3c7a4f00a6e0d6`，即方案指定的恢复提交。
- 主目录的其他未提交工作保持原样；本轮使用独立 worktree。
- 既有拉普拉斯视频的脚本、录音、批准、请求账本和媒体仅作只读基线，不用于新压测。
- 计量分别标注 `transport`、`turn`、`exec`；缺少观测的字段保留为空。
- 模型性能和费用目标属于待测假设。离线调度结果不作为供应商吞吐证据。

## 完成判据

批准和冻结范围内的独立镜头能够按完成顺序保存回执并提交，随后立即补位。
恢复后不漏交、不重复提交，旧执行者不能覆盖新的媒体或指针。
各项目与进程共用请求准入，未知结果不自动重发、不填零费用。
镜头累计预算不因换会话、模型、候选、执行代次或进程重启而重置。
HTML 合法语法可用，既有版本仍按原契约核验；高层候选评估保留真实图像证据。
完整离线测试、并发/崩溃/恢复测试及固定任务集的确定性实验共同验收。
持续会话与额外角色只有独立实验支持时才启用。

## 实施清单

- [x] 读取当前源码、方案、仓库规范和技能原则。
- [x] 冻结流量基线，补齐分层计时、调用计数和 usage 去重；固定依赖完整基线 1597 passed、15 skipped。
- [x] 增加镜头 lineage 累计预算、无进展检测与失败范围分类。
- [x] 修复 HTML DOM/CSS 解析、版本契约及历史产物兼容。
- [x] 实现应用级共享请求准入、统一退避与未知操作占额。
- [x] 实现批准范围内的滚动队列、完成回执、提交日志、恢复游标和代次隔离。
- [x] 接入候选评估、细节读取、结束提交的高层工具。
- [x] 接入紧凑 ShotState、协议会话周期、宿主外壳与常用对象/动作。
- [x] 提供固定 8/32 集、调度对照及独立候选协议消融；真实模型收益尚无实测。
- [x] 评估条件实验的准入条件；未达到证据门槛的持续会话、阶段 Worker、额外 Reviewer 均不默认启用。
- [x] 检查所有调用方、测试、文档和实际实现差异，按逻辑功能分提交。

## 当前所有权与实现选择

现有请求入口是 `execution_control.execute_request`，HTTP 与 CLI 都经过该入口；
工具循环由 `agent_harness` 执行，本地资源由 `performance.RenderScheduler` 管理。
制作范围由 `production_control` 冻结，`stages/dispatch` 执行镜头，
`production_graph` 保存业务检查点，`runtime_store` 保存兼容视图。

工作台和 API 从同一次 Graph 快照取得制作状态、检查点 ID 和版本。
提交命令时重新核对这组值。人工选择只由命令的 `action` 指定。
资料研究、路线和讲稿阶段会冻结 Humanizer 适配器及 `SOURCE.json` 的哈希。
后两阶段还会冻结研究阶段生成的 `humanizer-evidence.json`。

协调者写入正式状态。Worker 在隔离目录中写入候选、媒体和完成回执。

## 验证记录

实际命令、结果与决策逐项追加到 `.audit/production-architecture-20261207.tsv`。
当前宿主不提供跨厂商审查能力，不能把同模型独立审查称为跨厂商验收。

## 分层测量与只读基线

```bash
python -m manimind.main traffic-report runtime/projects/my-project --session-dir runtime/sessions/my-session --output build/my-baseline.json
```

命令直接以只读事务读取请求账本，不加载制作计划、不创建项目或批准。
快照包含逻辑账本 SHA256、attempt ID 和工具事件文件哈希，供同一任务集的实验核对。
同一响应只按账本 attempt 结算一次，不重复累加 trace 或响应复用的累计 usage。
一次 `execute_request` 的重试共享 request_call_id，账本 attempt 仍分别计数。
排队取消或超时后，已确认未发送的记录保留尝试 ID 和等待时间，
不计入发送、用量和待结算次数。发送后经人工对账确认为未执行的请求仍保留原发送记录。
语音接口按字符报告的用量单独统计。计量格式异常时保留有效响应，用量与费用记为未知。

`observation_level` 区分外层 CLI `exec`、模型 `turn` 和 HTTP `transport`。
历史没有该字段的记录标为 legacy_unlabelled，不猜测底层网络次数。
CLI 分别记录进程准备、进程运行、首个 assistant 消息事件以及已完成 turn 的 usage。
相同 thread/turn 的重复完成事件不重复累加；原生 MCP 枚举单独计数。
HTTP 记录响应头、首字节、完整 JSON 解析。空白保活不是有效输出。
当前非流式 HTTP 不提供首 token；CLI 也不能观察供应商真实网络发送时刻，两者保留空值。
从进程事件推得的首有效输出前耗时不命名为供应商排队时间。

每次镜头调用增加 invocation_started/invocation_finished，记录自身持续时间。
异常工具也记录执行区间结束；结果未知时保留 started 回执，仍需核对，不能自动重放。
硬退出仍可能没有终态，报告明确列缺失数，不补零、不用最后观测冒充结束。

上次拉普拉斯制作只读快照核对到 1039 条请求、135 次镜头执行、1055 次生产工具启动。
旧日志尚无新 invocation 终态，因此此命令的旧 agent 耗时为空；先前报告的 120 个 trace
耗时另行保留，不通过不确定关联把它补入新口径。
Windows worktree 测试须将当前 worktree/src 显式放入 PYTHONPATH，再追加现有依赖目录，
否则子进程可能通过 editable 安装导入另一个工作区。

## 应用级共享请求准入

所有 `execute_request` 调用默认共用应用级总池，包含生成、审核及 CLI 外层操作。
Windows 默认数据库为 `%LOCALAPPDATA%/ManiMind/request-admission.sqlite3`，
其他平台使用 `$LOCALAPPDATA` 或 `~/.local/share/ManiMind`。
`MANIMIND_REQUEST_ADMISSION_PATH` 可显式指定多个进程共用的文件。
不得为每个项目另设该路径，否则无法约束同一应用的总容量。

默认在途总量是 3，`exec`、`turn` 和 `transport` 不各自分配 3 个位置。
每个 lease 保存自身可观测单位；CLI 位置仍是外层操作，不是供应商 HTTP 并发。
没有账户配置时全部请求保守共用总池，路线健康按端点和模型区分。
不同 key 是否属于同一账户不能推断；账户、网关和共享模型组需使用非秘密别名显式配置。
别名只用于内存中生成 scope 摘要，容量库不保存 API key 或完整路线配置。

数据库旁同名 `.json` 为应用级政策，也可用 `MANIMIND_REQUEST_ADMISSION_POLICY` 指定。
例如先保持总池 3，再统一调整具体路线的子限额：

```json
{
  "enabled": true,
  "max_total_in_flight": 3,
  "max_in_flight": 3,
  "requests_per_minute": null,
  "tokens_per_minute": null,
  "max_wait_seconds": 600,
  "retry_backoff_seconds": 1,
  "routes": {
    "https://provider.example/v1/chat/completions|worker|model-a": "account-a",
    "https://provider.example/v1/chat/completions|review|model-a": "account-a"
  },
  "groups": {
    "account-a": {
      "account_scope": "main-api-account",
      "gateway_scope": "provider-gateway",
      "model_group": "shared-model-limit",
      "unit": "transport",
      "max_in_flight": 2,
      "requests_per_minute": 30
    }
  }
}
```

`routes` 键严格对应账本中的 `endpoint|route|model`，审核和生成可映射同一 scope。
分组子限额始终受应用总池约束。请求速率按可观测外层准入次数作 60 秒滚动窗口限制；
token 速率使用本应用已配置的请求上界保留，完成后再以实际 usage 结算。
未完成或结果未知的上界继续保留。没有输出上界或图片 token 上界时，
不能启用 token 速率约束后仍声称已满足上界；当前 CLI 不支持输出 cap，
因此此类配置会明确阻塞。它不等价于观测到了 CLI 内部 HTTP token 速率。

等待共享位置时不持有项目账本或共享库事务。停止信号会取消等待；
等待超时或尚未进入发送函数即取消时，attempt 标为 `not_executed`，
`new_sends=0` 并解除该次费用保留，原费用字段不虚构为零。
普通等待最多持续配置中的秒数。结果未知占额填满池时立即报告
`shared_capacity_unresolved`，附 store 和 lease 引用，要求核对相应项目请求。
进程死亡只会把位置标为未知，租约时间经过也不会自动释放。

Worker 先在项目中预登记候选 lease 引用，再申请位置，正式获得后绑定实际 lease。
因此申请成功到项目绑定之间崩溃也能对账。反向边界中，项目结果已落账但共享释放
尚未完成时，下次准入依据持久结果补做释放。明确成功、截断、失效响应或拒绝
均释放在途位置；未知结果继续保留。异常退出不构成请求未执行的证据。

HTTP `Retry-After` 支持秒数和有效 HTTP 日期，在相同 scope 上统一保留退避窗口。
临时限流和明确的模型过载只使用现有的有限重试；余额/硬额度及认证问题阻塞路线，
协议错误不进入普通网络重试。文本和语音接口均按响应内容区分余额不足与临时限流，避免因额度耗尽重发请求。

查看及明确恢复路线：

```bash
python -m manimind.main request-admission-status
python -m manimind.main request-admission-reset SCOPE_ID --evidence "已核实账户或路线配置恢复"
```

这些命令也支持 `--store PATH`。状态读取不创建数据库；重置记录依据，
只解除路线阻塞和退避，不释放未知执行的位置，不发送请求。
原请求的 `response_received` 或 `not_executed` 对账会释放对应位置。
`retry_authorized` 需要 `accept_duplicate_cost=true`，默认保留原位置。
如需同时释放并发名额，可在命令或终端导入的对账文件中加入 `release_shared_capacity=true`，或以后单独提交
`resolution=release_capacity`、`accept_duplicate_cost=true` 和依据。
独立容量决策不把原结果认定为已知，不改写费用，也不修改已有执行对账。
位置使用 `released_unknown` 标记，token 上界仍继续保留；解除并发保留不等于
证明供应商结束。容量对账另存引用，不覆盖原执行或费用依据。

显式 `enabled=false` 可用于旧部署选择；重新启用仍会看见以前的未知保留。
历史版本没有创建 lease 的请求不能事后推断为已被此总池管理。
测试用 `tests/conftest.py` 为每个用例指定独立临时 store，跨进程用例主动共用同一地址。
旧项目准入验证器在自己的 scratch 目录使用容量 16 的真实共享库，
容纳其刻意保留的多个独立未知案例，仍验证全部禁止重发与破坏变体，
不会向用户实际全局库留下测试占额。

## 滚动队列与恢复

默认 `MANIMIND_DISPATCH_MODE=rolling`，`MANIMIND_ACTIVE_SHOTS=6`。
批准周期先冻结完整允许集，队列只领取允许集中的任务。共享模型总池仍为 3，
本地 RenderScheduler 保持一个重任务槽；等待模型不持有渲染槽，等待渲染不持有模型槽。
WIP 同时限制正在生成、渲染或排队的镜头，避免下游无限积压。
显式设置 `MANIMIND_BATCH_SIZE`、`MANIMIND_DISPATCH_MODE=batch` 或逐步审阅模式时，
继续保留用户选择的批次或样片审批边界。
对已有实测时长的锁定镜头，自动检查、人工批准和恢复补录采用相同标准。
实测时长无效或与分镜相差超过 1 秒时，先修正镜头再继续。

`shot-queue.sqlite3` 保存当前任务租约与单调提交序号。Worker 在
`attempts/<task>/<epoch>/<generation-operation>/` 内写产物和原子 `completion.json`。
协调者核对允许范围、完整租约、角色、镜头身份、输入版本和文件 SHA，再幂等写入 journal，
随后更新输出键、任务状态和 review.evidence。一个结果提交后才补入下一个镜头；
最终返回值仍按分镜顺序排列。

Graph 恢复时先读取检查点，再重放尚未摄取的有效 journal。
`shot_commit_cursor` 与 `task_results` 进入同一个 Graph 检查点。
正常完成也通过同一重放入口物化输出，每个新提交只写一次正式产物；当前会话接收短期输出，完成回执保留原会话来源。
待摄取媒体缺失或变更时，只读状态保留未完成与阻塞原因，允许明确退回该镜头；实际恢复仍拒绝坏回执，返修创建新版本和代次。
提交后视图写失败可以重建；完成回执和已提交候选可以在外层 adapter 缓存缺失时恢复。
连续多次重启也会验证原代次精确文件授权，在新代次复制已绑定文件，保留旧 QA 的原始路径和哈希。
旧 Worker 的迟到提交被拒绝，旧目录写入不能覆盖新代次媒体。

可选工具缓存需要有效的文件清单及匹配的哈希。缓存损坏时重新生成，
诊断文件 `latest-cache-inputs.json` 不参与复用。正式完成回执和提交日志仍须核验。
缓存复用的只读授权与返工父源分别保存。返工优先使用当前有效回执中的源码，
不会因可选缓存清理而回退到历史候选。首次迁移的 canonical 源码由协调者冻结哈希。
模型或工具操作结果未知时，仍需按回执核对。同一 HTML 子镜头即使换了依赖也不能重发，
同一父镜头下的其他独立子镜头可以继续。
镜头级失败持久为 blocked/cancelled，其他独立 ready 镜头继续；
明确 continue 才消费一次重试授权，重开项目本身不重置阻塞。

## 累计预算与分层计时补充

`execution-policy.json.shot_budget.default/targets` 可配置镜头计数和费用上限。
同一个 project/shot lineage 跨会话、路由、候选、恢复和 Reviewer 保留。
`model_decisions`、`outer_calls`、`exec_calls`、`transport_attempts`、`candidate_evaluations`
分别计数；同一次 execute_request 的有限传输重试共用一个 outer call，真实尝试分别占额。
排队取消保留外层调用记录，但退还未发生的 exec/transport 和 operation send 预留。
已经发送后经人工标记 not_executed 的历史费用仍待独立账单结算，不借此填零。
ShotState 含当前累计值、配置上限和可计算的剩余额度；无配置或未知历史保持明确缺失。
无进展检测只认阶段推进或已知约束集合严格减少。

本地整稿语音额外记录 TTS 模型加载、输入准备、推理、落盘以及 ASR 解码、加载、
惰性转写迭代和证据落盘。既有字幕、编码等 progress_operation 同样记录区间耗时。
traffic-report 的 local_operations 按实际操作统计成功、失败、缺少终态与 P50/P95；
不把不同并发操作耗时之和解释为总墙钟，不用旧日志补造新字段。

## 固定集与离线实验

```bash
python scripts/benchmark-production.py freeze build/traffic-analysis-20261207 --output build/frozen-shots.json
python scripts/benchmark-production.py replay build/frozen-shots.json --output build/dev-replay.json
python scripts/benchmark-production.py replay build/frozen-shots.json --split holdout --output build/holdout-replay.json
```

输入是已核对报告的 requests.csv、tool_calls.csv、invocations.csv，只读冻结各文件 SHA。
两个 backend 各取累计请求最多和最少的两镜，固定为 8 镜开发集；其余 32 镜保留。
集合在调参前固定，失败和观测缺失保留在分母，不用成功样本替代。
这次开发集为 s05、s06、s08、s10、s24、s36、s37、s39。

重放 A/B 保持相同任务顺序、WIP=3、模型准入=3、本地重槽=1，
只改变批次及提交屏障；B2 单独扩大 WIP，C 固定 WIP=8 比较准入 3/4/6/8。
独立参考例子的 12、2、2、2、2、2、2、2、2 在同样三槽下为 16→12，
真实 dispatcher 的 Event 测试另行验证完成即提交、单写者和补位行为。
历史时长重放没有上游饱和模型，且 5 镜有部分区间缺失；输出只表示已观测操作的调度重放，
不据此选择供应商并发或声称真实项目加速。

候选协议消融运行同一个 HtmlWorkerAdapter，保持同一源码、渲染和图片证据：
离线受控模型的旧工具路径为 5 次模型请求，新路径为 2 次。
这证明减少了该固定路径的机械往返，不证明真实 token、费用或画面质量改善。
D/E 及真实成本、完成率、数学正确性、视觉质量、人工返修率保留为模型实测与人工验收字段，
不从固定时长重放推算。现有 benchmark-render.py 可继续对固定源码做无模型渲染对照。

## 条件实验决策

| 实验 | 已核对证据 | 当前决策与采用门槛 |
|---|---|---|
| 持续 Codex 会话 | 本机 0.174.0-alpha.17 离线导出 schema；TurnStartParams 有 outputSchema，usage 通知含 threadId/turnId；既有 CLI 重复 turn usage 去重测试通过 | 保留现有 exec 路线。需要独立的单镜 thread/单活动 turn、逐轮 schema、恢复事件去重、未知 turn 对账和真实延迟/usage 对照后再启用 |
| 阶段化 Worker | 同资源预算的 WIP 重放与真实滚动派发已拆开；尚无完整真实 trace 证明线程等待是瓶颈 | 保留同步镜头 Worker。只有等待占线程限制合格吞吐时，才把长操作改成可恢复阶段任务 |
| 专家并行 | 同候选真实帧约束、Reviewer 原镜头 lineage 预算及共享池已有测试；没有独立质量提升样本 | 不增加固定 Reviewer。只在明确内容复杂或无进展时做一次受预算约束的只读实验；采用需降低人工返修且有净收益 |

三项均没有真实净收益证据，因此没有新增默认角色或切换实验路线。
本轮没有发起付费模型、真实整稿语音压测或更高供应商并发测试。

## 最终验收（2026-12-07）

被测源码提交为 `7c52a1e286bed4d4e2051630cb9e642c3ee1887f`，后续只追加验收文档与审计。
`build/architecture-verification/final-source-bindings.json` 记录 150 个源码、脚本和测试文件的 SHA，
完整回归结束后逐项核对无变化。

| 检查 | 结果 | 日志 |
|---|---|---|
| 固定依赖的原始离线基线 | 1597 passed、15 skipped | baseline-pinned-env.log |
| 最终全量离线回归 | 1757 passed、15 skipped、2 个第三方弃用警告；597.28 秒 | full-accepted.log |
| 控制台交互及派发契约 | 86 passed | ui-dispatch-final.log |
| 候选、队列、预算及恢复专项 | 166 passed | validated-generation-final.log |
| 最后版真实 Chrome / FFmpeg / OCR 与短暂重叠定位 | 2 passed；49.04 秒；模型使用固定夹具 | real-media-final.log |

日志均位于 `build/architecture-verification/`。全量中的跳过项包括可选本地媒体崩溃环境、
Windows Job Object 专项、额外真实渲染与官方 DeepSeek 集成；其中上述两项本地渲染另行显式运行。
未把这些跳过项目算作通过，也未将现有模拟模型质量检查当成人工内容批准。
原主目录、真实视频项目的脚本、录音、批准和媒体未被本轮写入。
