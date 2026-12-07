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
- [x] 冻结流量基线，补齐分层计时、调用计数和 usage 去重；离线总基线继续核对。
- [ ] 增加镜头 lineage 累计预算、无进展检测与失败范围分类。
- [ ] 修复 HTML DOM/CSS 解析、版本契约及历史产物兼容。
- [ ] 实现应用级共享请求准入、统一退避与未知操作占额。
- [ ] 实现批准范围内的滚动队列、完成回执、提交日志、恢复游标和代次隔离。
- [ ] 接入候选评估、细节读取、结束提交的高层工具。
- [ ] 接入紧凑 ShotState、协议会话周期、宿主外壳与常用对象/动作。
- [ ] 完成固定集消融、并发对照与端到端离线故障验收。
- [ ] 独立评估持续会话、阶段化 Worker 与按需专家并行；无收益的实验不设为默认。
- [ ] 检查所有调用方、测试、文档和实际实现差异，按逻辑功能分提交。

## 当前所有权与实现选择

现有请求入口是 `execution_control.execute_request`，HTTP 与 CLI 都经过该入口；
工具循环由 `agent_harness` 执行，本地资源由 `performance.RenderScheduler` 管理。
制作范围由 `production_control` 冻结，`stages/dispatch` 执行镜头，
`production_graph` 保存业务检查点，`runtime_store` 保存兼容视图。

两个实现方向中，采用保留现有工作流并补齐持久事件与资源准入的方案。
不新建第二套编排框架或把每个生产动作拆成额外模型角色。
正式状态由协调者写入；Worker 只写隔离候选、媒体和不可变回执。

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
协议错误不进入普通网络重试。相同 429 会根据实际错误代码区分余额与临时限流。

查看及明确恢复路线：

```bash
python -m manimind.main request-admission-status
python -m manimind.main request-admission-reset SCOPE_ID --evidence "已核实账户或路线配置恢复"
```

这些命令也支持 `--store PATH`。状态读取不创建数据库；重置记录依据，
只解除路线阻塞和退避，不释放未知执行的位置，不发送请求。
原请求的 `response_received` 或 `not_executed` 对账会释放对应位置。
`retry_authorized` 默认保留原位置；如用户还明确接受解除保守容量，
可在该决策加 `release_shared_capacity=true`，或以后单独提交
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
