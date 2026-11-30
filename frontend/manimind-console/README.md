# ManiMind Console

`frontend/manimind-console/` 是 ManiMind 控制台前端（Next.js 16 + React 19 + Tailwind CSS 4）。

## 页面路由

- `/live`：真实 API 接线页（默认首页会重定向到这里）
- `/mock`：原有 mock 骨架页

## 本地启动

1. 启动后端 API（建议在仓库根目录）：

```powershell
python -m uvicorn backend.main:app --reload
```

2. 启动前端：

```powershell
cd frontend/manimind-console
npm ci
npm run dev
```

## Live 模式使用

`/live` 页面及侧栏使用真实 API：

1. 总览、任务、输入、执行、审核、产物和能力页读取各自 API；制作进度优先读取 Graph 的 `production.phase`，完成状态统一显示 `done`。
   制作阶段依次为研究、讲稿、音频、分镜、渲染、字幕准备（`captions`）、最终审核和交付。
2. 执行和审核页只展示 `production.available_actions` 允许的制作操作；所有推进、批准和退回通过 `/production/commands`，保留各个人工审核关卡。
3. 事件消费 `project_events` / `session_events` 中的 `event` 字段；指定 session 时展示该会话事件。

默认参数：

- `project_id=max-function-review-demo`
- `session_id=manual-session`

可通过 query 覆盖，例如：

`/live?project_id=stage1-golden-path&session_id=manual-session`

所有项目页面和侧栏共享选择，导航保留这两个参数。制作命令按项目读取已保存计划，不从 URL 接受 manifest 路径。未指定项目时采用 `NEXT_PUBLIC_MANIMIND_PROJECT_ID`，默认 `max-function-review-demo`。

API 地址统一由 `src/lib/live-api.ts` 定义：服务端优先 `NEXT_PUBLIC_MANIMIND_API_BASE_URL`，其次 `MANIMIND_API_BASE_URL`，默认 `http://127.0.0.1:8000`。浏览器配置了 public 地址时直连该地址，否则使用 Next 的同源 `/api` 代理。`/outputs` 代理使用相同后端地址。public 变量在构建时写入浏览器代码，修改后需要重新构建。

## 制作状态

命令携带 `checkpoint_id` 和 `target_version`。开始编辑后冻结这次操作的版本；轮询发现变化或请求返回 409 时保留输入、展示前后版本并暂停提交。用户点击“已核对最新版本，保留输入继续”后，仍需再次明确点击操作；不会自动重试。若原待对账请求已消失，不会把旧响应或依据自动提交给另一条请求。新音频版本重新要求完整试听确认；集中实测时间导入不撤销录音批准。未提交输入仅保存在当前页面，离开或刷新页面后失效。

执行中的“继续”请求尚未返回时，取消按钮仍可发送独立的 `/production/commands` 请求。取消使用最新读取版本，不提交或清除用户草稿；旧推进请求的迟到响应不能覆盖取消结果。取消表示已请求停止，实际停止仍由执行器处理，后续状态通过轮询更新。

制作命令的 `payload` 只提供操作参数；`plan`、`action`、`checkpoint_id`、`target_version`、`session_id` 和 `source_manifest` 是保留键，放入 `payload` 会在读取项目之前返回 422。

## 创建项目与输入资料

新建页通过 `POST /api/projects/create-with-inputs` 一次提交 `project` JSON 表单字段和重复的 `files` 文件字段；`project.documents` 按相同顺序提供角色、标题及消费角色。文件名只能是当前项目内的普通名称，`manifest.json` 由后端维护，不能上传或删除。

后端先读取并验证整次请求，再独占创建 `runtime/projects/<id>/` 作为创建 claim，写入新建的 `runtime/inputs/<id>/`；原子发布 `configs/<id>.json` 后项目才可启动。不同进程竞争同一 ID 时只有一个创建者成功。已有项目或输入草稿发生冲突时保留原数据，普通项目的输入编辑接口仍可使用。原有 JSON `/api/projects/create` 保留给先前已上传资料的调用方，新建页不再使用分步上传协议。

正常异常只回滚本请求新建的文件和空目录，不递归删除目录。进程硬退出或清理失败可能留下未发布目录；后续创建会报告 `project_creation_incomplete` 或 `project_inputs_already_exist`，需人工检查遗留内容，不能把失败当成创建成功。普通输入编辑与创建之间没有跨文件事务；编辑者仍应避免在另一个客户端创建相同 ID 时同时修改资料。

## 验证

在仓库根目录执行 `python -m pytest tests/test_web_api_contract.py -q` 可把实际事件/Graph API 响应交给前端 TypeScript 消费函数核验；需要 API 依赖和 Node.js 22+，缺少 Node 时这部分测试会明确跳过。

前端目录执行 `npx tsc --noEmit` 和 `npm run build`。
