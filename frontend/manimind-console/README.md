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
npm install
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

## 验证

在仓库根目录执行 `python -m pytest tests/test_web_api_contract.py -q` 可把实际事件/Graph API 响应交给前端 TypeScript 消费函数核验；需要 API 依赖和 Node.js 22+，缺少 Node 时这部分测试会明确跳过。

前端目录执行 `npx tsc --noEmit` 和 `npm run build`。
