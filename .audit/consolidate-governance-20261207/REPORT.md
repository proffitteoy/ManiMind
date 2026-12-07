# PR 整合与代码治理验收

本轮把线上 #71–#75 汇入一个新草稿 PR，源 PR 保持开放。主工作区原有未提交变更、私有输入、批准、录音和成片不进入本分支。

## 来源与范围

固定主分支 `4e943d0d12854308a73ae951f616e713666ba4d0`，整合基线 `f5282f46c09880666c9c363b6d7107dcb0436115`。五个固定 head 已逐个通过 `git merge-base --is-ancestor <head> HEAD`，详细 SHA 见 [sources.json](sources.json)。#75 已包含 #71，按依赖只摄取一次；其余分支各保留一个整合提交及原功能提交。

| 来源 | 内容 | 整合处理 |
| --- | --- | --- |
| #71、#75 | 制作恢复、滚动候选、共享准入和预算 | 保留父子历史，先合入 #75 |
| #72 | 后台观测、启动与阶段状态 | 两种异步等待检查均保留 |
| #73 | 固定 Humanizer revision 与统计摘要 | 保留 `8bcc144c6ed3708404f433830b72d21d3ab306d9` |
| #74 | 布局检查、字幕和媒体发布 | Manim 时长与布局检查都保留，字幕回归合并 |

整合基线包含 81 个变更文件，+8485/-439。全仓清点涵盖 62 个 `src/manimind` Python 模块、12 个 backend 模块、8 个 scripts Python 文件和 63 个测试 Python 文件；另查 JS/PowerShell、配置、CI 和文档。[inventory.csv](inventory.csv) 保存自有文件的基线与治理后哈希；目录清点和回归覆盖不等于每行人工审查。

第三方字体、模板、论文和固定 Humanizer 包核对来源、版本与许可，保留上游实现；生成媒体、运行数据库和用户私有素材排除。所有实验使用独立 worktree 和独立 `.venv`，临时 DB 来自 pytest，不读写用户制作账本。

## 执行方法

使用治理 MCP 的 `how → figure-it-out → thermos → verify-this`。先形成 [计划](PLAN.md)，一个只读角色追踪源码与状态，另外两个只读角色分别检查正确性与维护性；主代理逐项复现、最小修复并审查结果。[decisions.tsv](decisions.tsv) 记录实际选择。Laziness Protocol 使清理复用现有恢复与合同入口；Prove It Works 使每个问题都有修改前失败与修改后行为结果。

方法来自固定库 `cd782a692488c5f65a49ab3f4f3ff29ce0199fd45896fb2f77830c19383b962a`，原文 SHA 及 MCP 检查点随回执保存。本机没有跨厂商模型，也没有导出的完整本次会话原始记录，[show-me-your-work 原文](https://github.com/cursor/plugins/blob/913efebac5e15f9dfb53407b24473275efa72d26/pstack/skills/show-me-your-work/SKILL.md)要求“spawn a subagent on another vendor's model than the one that did the work”，完整审计因此保持 blocked；同模型的独立角色不称为跨厂商复核。MCP 报告校验是 caller_reported，不是独立行为认证。

## 状态与职责

CLI、Textual 和 backend API 都经 `production_control.command` 校验 checkpoint/version，再由 `production_graph` 执行研究、叙事、讲稿、音频、分镜、镜头、字幕、最终审阅和交付。

| 状态 | 唯一归属 |
| --- | --- |
| 阶段、任务结果、人工批准与返修版本 | Graph 的 `production-state.sqlite3`；JSON 为兼容投影 |
| 请求、未知结果与镜头累计预算 | 项目 `request-ledger.sqlite3` |
| 跨项目供应商容量 | 应用 `request-admission.sqlite3`，进程退出不自动释放未知请求 |
| 镜头租约、代次与正式提交 | `shot-queue.sqlite3`；worker 私有目录产出回执，协调者统一物化 |
| 显示与进度 | 控制台缓存及事件为可丢弃观察，命令重新核对权威状态 |
| 媒体验证与人工内容决定 | 技术回执绑定文件；最终内容与交付批准归用户 |

## 六方面覆盖与保留依据

| 方面 | 已调查内容 | 处理结果与边界 |
| --- | --- | --- |
| 代码架构 | 主入口、Graph、角色、模型、worker、队列、字幕和交付调用链；全部自有模块归组 | 合同收敛至 contract_store，正式物化收敛至 shot_queue；大闭包不按行数机械拆分 |
| 历史冗余 | executor/stage_orchestrator、旧 JSON、streaming_audio、visual_preparation 的调用者与测试 | 有调用者的兼容入口保留；删除三次物化、阶段 schema 旁路与重复观察路径 |
| 工程配置 | Python/Node 依赖、Humanizer 固定版本、CI、启动器、检测器和输入输出目录 | Manim 检测脚本加入统一 policy 依赖；测试使用独立环境与临时媒体目录 |
| 可靠性 | 权限、租约、unknown 准入、候选预算、缓存绑定、故障重放与原子合成 | 修复坏回执阻断返修、混合版本放宽及无效 usage 漏计；保留输出归属门禁 |
| 测试验证 | 新旧行为对照、真实 SQLite、并发/崩溃、真实 Manim/Chrome/FFmpeg、全量离线 | 不以测试数量代替真实模型或视频质量；完整结果见下表 |
| 文档示例 | READMEs、贡献指南、配置与命令、console/架构文档、历史复盘及许可 | 更新当前索引、唯一物化/返修及检测器失效语义；历史复盘保持当时结论 |

边界守卫 `audit-agent-text.py` 的 stage 反向依赖规则仅约束 storyboard/dispatch；其通过不表示所有 stage 都完全禁止 controller 导入。未发现可无损整文件删除的其他兼容模块。62 个业务模块不是逐行无缺陷证明。

## 问题闭环

| 项目 / 根因 | 修改前证据 | 修改与验收入口 |
| --- | --- | --- |
| P2：滚动派发直接写输出、publish、restore 三次物化 | 唯一 publish 次数断言失败 | `dispatch` 只 commit→restore，保留 complete_task；当前会话短期输出正确；`test_real_dispatcher_publishes_fast_result_and_refills_from_the_coordinator`、崩溃与失败恢复测试 |
| P2：损坏待摄取媒体使状态/return 入口抛错 | missing/changed 两个真实 Graph 变体均失败 | 只读恢复投影 pending 与原因，严格恢复仍拒绝；真实 return 进入 repair 和新 generation；`test_damaged_uningested_commit_keeps_status_and_explicit_repair_available` |
| P2：v2 单镜记录进入 v1 历史模板兼容 | 常规 v2 的 7 个变体及混合聚合的 7 个变体未被拒绝 | 按每条记录冻结 contract 执行精确检查，纯 v1 历史布局继续兼容；`test_template_compatibility_is_limited_to_v1` |
| P2：完整 HTML schema 只在阶段提示注入，实际机器合同仍为任意对象 | 截获 generate_json_for_role 的 contract 断言失败 | `contract_store` 复用 shot_plan_contract，prompt 和模型参数同源，删除阶段拼接；`test_html_shot_schema_reaches_the_model_and_prompt_from_one_contract` |
| P2：usage 有整数但 valid=False 被当已知 | 同一 SQLite 回执的镜头/总量未知次数不一致 | 统一有效性判定；`test_invalid_token_usage_remains_unknown_in_shot_summary` |
| P2：Manim 检测器不在缓存观察依赖中 | 只改 detector 时 status 调用数仍为 1 | 统一 policy_files 纳入检测器，缓存应重算；`test_manim_detector_change_invalidates_display_observation` |
| 修复复查：去重后原输出归属检查不能丢失 | 未拥有的 narration.script 可以写出，拒绝断言失败 | 门禁放入唯一 publish，正常与恢复共用；`test_journal_materialization_preserves_worker_output_ownership` |
| 验证：SQLite 文件已创建不等于 schema 就绪 | 本地全量唯一失败 no such table: attempts | 删除文件轮询，等待真实 on_queued 事件；85项准入/对账复验通过，原事务/取消/额度断言保留 |
| 整合测试：旧 compose 夹具与新 contract 参数冲突；Manim 找到全局插件环境 | 首轮 23 failed，其中 12 为夹具签名、11 为全局 Manim 环境 | 测试改用真实 v1/v2 合同；隔离环境 PATH 首位为 `.venv/Scripts`；字幕测试 media_dir 指向 tmp_path |

## 验证结果

原始日志保存在本地忽略目录 `runtime/cache/consolidate-governance-20261207/`。不提交包含本机路径的完整运行日志；以下命令及命名测试可在源码重跑。各轮集合重叠，数量不能相加。

| 检查 | 实际结果 |
| --- | --- |
| 整合基线定向回归 | 23 failed，269 passed，4 skipped；保留失败原因 |
| 治理反例基线 | 10 failed，41 passed；另恢复/机器合同 3 failed，输出归属 1 failed，混合回执 7 failed/17 passed |
| 中间治理回归 | 316 passed，4 skipped；最终两处复查补丁另验 |
| 最终定向回归 | 101 passed，56.00 秒；`final-focused.log` |
| 全量离线回归 | 1887 passed、14 skipped、1 failed，685.25 秒；唯一失败为SQLite建表前测试轮询的竞态，已在下行复验 |
| 准入测试同步修正后 | 85 passed，17.30 秒；实际等待 on_queued 事件，保留事务/取消/预留归还断言；业务源码不变 |
| 指令与架构边界 | 最终版 `python scripts/audit-agent-text.py` 通过 |
| 真实本地 Chrome/FFmpeg 布局诊断 | 最终版 `node scripts/check-html-layout.cjs` 通过；`layout-final.log` |
| 本地 Manim CE 几何/字幕 | 11 个几何场景及字幕定向集合已运行，最终全量再次覆盖 |
| git diff --check | 治理差异与整体相对 main 差异均通过 |
| PowerShell / CLI 示例 | 启动器语法通过；README 的 work-plan --all 实际运行退出 0 |
| 汇总 PR 的 CI | 发布后运行，实时结果见该 PR 的 Checks；本地结果不代替 CI |
| 源 PR OPEN | 发布前再次核对 #71–#75 全部开放、固定head与main均未漂移；发布后再次只读核对 |

完整离线回归的被测提交为 `eb905bdc3769e397cd18625a459738ca7ea60706`。之后业务源码保持不变，仅修正准入测试同步并补充文档与审计。

统一测试环境为 Windows、Python 3.12.0rc3、Node 24.11.1、Manim 0.20.1，独立 `.venv` 按 pyproject 安装。Humanizer 来源为固定 Git SHA，不借用主工作区运行库。离线开关 `MANIMIND_RUN_RENDER_SMOKE=0` 和 `MANIMIND_RUN_LIVE_SKILL_SMOKE=0`；显式真实本地媒体检查另报。

14 项跳过包含 8 项显式真实媒体崩溃、2 项 Windows Job Object 崩溃、3 项额外真实 Chrome/FFmpeg/OCR 与 1 项官方 DeepSeek 集成。

## 仍未验证

未发起真实供应商模型、TTS、整片生产、生产部署或内容批准，未证明真实吞吐、费用或画面质量改善。完整本次会话原始记录审计和跨厂商复核不可用，治理 MCP 的该项能力缺口保持未完成；不能把结构回执当全面无缺陷证明。本地全量曾出现的竞态失败完整保留，不把定向复验改写成全量重跑通过；远程全量与平台结果以 PR checks 为准。
