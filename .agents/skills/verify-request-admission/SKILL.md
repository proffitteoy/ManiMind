---
name: verify-request-admission
description: Recheck ManiMind request-ledger admission after changes to unknown-result guards, response caching, billing reconciliation or send persistence.
---

# 请求账本防重复发送验证

性质：一个请求范围已有未处置的 `sent` / `unknown` 尝试时，重复调用、重开会话、改变载荷或依赖、只登记费用，均不能新增发送。有效的精确响应缓存可以零发送复用。错误会让用户为同一未确认工作再次付费。

同步提交：`380b6682706ed2d73e8588125251e431820e0469`。覆盖 `src/manimind/execution_control.py` 的 `request_task`、`_execute_request_once`、`reconcile_request`；模型位于 `docs/verification/RequestAdmission.lean`，实际行为与破坏变体验证入口为 `scripts/verify-request-admission.py`。这些符号变化后先核对以下映射，再更新同步提交。

2026-11-30 维护结论为 in sync：从 `35560b6` 到 `71e4989fa188cd9223ac53c742ea7b1fffe371af`，被覆盖文件的变化仅为公共进程执行与回收，不改变模型的发送准入步骤；模型及性质未放宽。本地 Lean 六个定理、公理核验、真实 SQLite 行为与移除两处未知结果阻断的破坏变体均已重跑。HTTP 拒绝重定向仍沿原失败路径保留 unknown。远程执行权限与本地性质证明分开记录。

2026-12-01 维护结论为 in sync：本轮增加缓存诊断、价格来源、计算/结算区分与未知用量统计；发送前持久化、精确响应复用顺序、两个未知结果阻断及仅费用对账不解锁执行的语义不变。已核对上表映射，六个本机Lean定理/公理、真实SQLite、32次重开阻断和破坏变体均通过；报告位于 runtime/engineering/harness-optimization-20261201/request-admission/。不含真实供应商或远程服务验证。

2026-12-02 交付核对：同步指针更新为重放后的等效功能提交；当前 execution_control.py 的 SHA256 仍为 `9d48b0c41f743010327f2a58209ccf737c6a6cc9bcc07d36ef318fa86d08c5f4`，与上述报告一致。后续仅修改Windows退出测试及文档，没有改变被覆盖的准入实现，未重复运行专项。

2026-12-02 开放 PR 整合复核：当前 `execution_control.py` 的 SHA256 为 `6db5e6e595fc8f2f40857a5c8ab1808d4065490c1dc92b7a7349a4b86f37218f`。核对合并后的发送前持久化、两个未决阻断、缓存与仅费用结算映射后，本机六个 Lean 定理/公理核验、8 种未决组合的 32 次重开、缓存/并发/处置及破坏变体均通过，原实现恢复检查通过。证据位于 `runtime/analysis/pr-consolidation-governance-20261202/request-admission/`，网络模型发送为零；不代表远程 Lean 或供应商行为验证。

## 一条命令重跑

在仓库根目录及已有项目 Python 环境执行：

```powershell
python scripts/verify-request-admission.py
```

需要 Python 3.11+、已安装项目依赖，以及 `elan` 中的 `leanprover/lean4:v4.36.0`。不下载工具链、不调用模型、不访问供应商，也不触发媒体生成。工件默认保存在 `runtime/engineering/request-admission/`；可用 `--output-dir` 指定其他工程证据目录。命令失败时检查同目录 `lean.log`、`behavior.log`、`mutation.log` 和 `restored.log`，不要只看汇总 JSON。

## 实现映射与原子步骤

| Lean 对象 | 真实实现 |
| --- | --- |
| `Ledger.sends` | 账本中已获准开始的发送数；发送前事务写入 attempt 并增加 operations.sends |
| `Ledger.unresolved` | 同 operation 或已判为重叠范围的 attempt 处于 `sent` / `unknown`；模型假定范围判定正确 |
| `request true` | 精确 `succeeded` 响应在哈希校验后返回，`new_sends=0`；不进入发送路径 |
| `request false` | `BEGIN IMMEDIATE` 内先查缓存和未决尝试，通过其余准入后写 `sent` 并 `commit()`，然后调用 transport |
| `responseUnknown` | 传输异常将已记录的 `sent` 标为 `unknown`；两者都继续阻断后续发送 |
| `settleCost` | `reconcile_request(..., resolution='settle_cost')` 只改费用证据，保留未决执行状态 |
| `executionResolved` | 原在途请求得到明确结果，或操作者提交有效执行处置；不是普通“继续”或费用结算 |
| `UnresolvedEvent` 序列 | 未发生执行处置前，任意长度的重复请求、结果未知和费用结算；定理证明账本发送数不变 |

模型的一次 request 是 SQLite 准入事务，不包含网络请求。网络期间其他调用能看到已提交的 `sent`。模型不将“数据库写入和供应商执行”当成一个原子步骤。它也不保证供应商恰好执行一次；明确接受重复费用的人工重试可能再次执行。

## 实际执行与能失败的检查

脚本编译 Lean 并逐一审计六个具名定理，只接受 `propext`、`Classical.choice`、`Quot.sound` 标准公理，缺项、重复记录、`sorryAx` 或额外公理均失败。随后调用真实 Python 执行函数及 SQLite，在 8 个 `sent/unknown × 载荷变化 × 依赖变化` 组合中各重开 4 次请求，并检查精确缓存、两种明确人工执行处置、只结算费用和并发准入。

每个真实 send 回调从另一个 SQLite 连接读取已提交的 `sent`，验证先落账再开始传输。供应商由本地回调代替，属于合成行为证据。

脚本将产品 Python 包复制到临时工程目录，移除其中两个未决发送阻断点，再运行同一行为检查。预期出现 `unresolved attempt caused a new send`。副本退出并删除后，原产品字节必须保持一致，同一检查必须恢复通过。仅出现语法错误、缺依赖或其他失败不算有效破坏证据。

## 边界与维护

Lean 对任意自然数发送次数、任意长度的模型事件序列证明不变量；它没有直接证明 Python。实际 Python 检查覆盖上述有限组合，不覆盖所有输入、跨进程崩溃窗口、shot/partition 重叠解析、数据库/响应文件跨介质原子性、费用正确性或供应商行为。配额、停止与其他准入限制在模型中省略，它们只会进一步拒绝发送。

若真实 Python 检查失败，保留反例并区分产品缺陷与模型映射漂移，不弱化性质让报告变绿。修改预期行为后，先核对所有消费者和未决费用保护，再同步模型、行为检查和本文件；重新执行破坏变体并更新同步提交。可按服务的 `pstack/maintain-formal-verification-skill` 方法维护后续漂移。

远程治理服务可提交同一 Lean 文件和 `ManiMind.RequestAdmission` 下六个定理给 `governance_verify_lean(action='check')`，版本为 Lean 4.36.0。只有服务实际返回 `checked` 才记录远程通过；本机命令不会推断远程状态。Lean 4.34.1 图表端点属于另一版本配置，不能替代该编译及公理核验。
