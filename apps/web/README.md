# mainspring-web

前端骨架(T12-1):React 19 + TypeScript + Vite,协议直连 server 的 AG-UI SSE + REST,零 API key、零内核 import。

## 启动(两条终端)

```bash
# 1. server(仓库根):读 mainspring.yaml 装配(本机 Ollama,零 API 成本)
uv run python -m mainspring_server --port 8900

# 2. 前端(本目录):dev 代理把 /runs /sessions /healthz 转发到 127.0.0.1:8900
npm run dev        # http://localhost:5173
```

server 地址可用 `MAINTSPRING_SERVER_URL` 环境变量覆盖;鉴权见仓库 README server 章节。

## 结构

- `src/agui.ts` — AG-UI 1.0 协议客户端:wire 类型对齐 server `agui.py`(ADR-016 冻结);
  POST /runs → SSE 订阅,`?cursor=` 断线续读,终态收流不重连;会话 REST(T11-4)
  与历史快照端点(T12-4)的类型与封装。T22 起 `UploadedFile` 带解析结果
  (`kind` / `readable` / `text_path` / `reason` 等),  `attachmentNote` 纯函数决定
  消息头指向哪个路径:优先 `text_path`(server 解析出的 UTF-8 副本),不可解析的
  附件不进消息头——模型读它只会拿到乱码,白烧一轮工具调用。超过 20000 字符的
  大附件再追加一句「先 grep 定位、通读按 next_start_line 读到 total_lines」:
  实测只靠工具描述时,本地 14B 模型会从第 1 行线性读、读两段就下结论。
- `src/useChat.ts` — 事件 → 聊天条目:TEXT_MESSAGE_* 按 messageId 聚合流式渲染,
  TOOL_CALL_* 按 toolCallId 聚合;CUSTOM(approval)事件 T12-3 接手;T12-4 增补
  `itemsFromHistory`(快照重建)/ `extractTodos`(三态清单)/ `computeUsage`
  (预算口径 = input + output + cache_creation + cache_read)三个纯函数。
  T19 起 `itemsFromHistory(messages, approvals)` 还从历史快照投影审批卡:记录来自
  server 的 apps 层日志(不是 AG-UI 事件),带 `run_id` 让恢复态的「批准 / 拒绝」
  回到正确 run;仍 pending 的详情照旧拉 `GET /runs/{id}/pending`。
- `src/App.tsx` — 聊天页:侧栏(会话列表/新建/恢复/删除)+ 发送 / 流式气泡 / 工具条目 /
  审批卡片 / todo 面板 / 用量徽标。T20 起 assistant 气泡交给 `Markdown` 渲染,
  流式与恢复态同一条路径。T22 起附件发送前先 `POST /uploads`,按响应里的
  `readable` / `reason` 提示不可解析的附件,消息头只带可读文本副本的路径。
- `src/Markdown.tsx` — T20 助手文本渲染层(`react-markdown` + `remark-gfm`):
  GFM 表格 / 任务列表 / 删除线、围栏代码块、外链新窗口。刻意不装
  `rehype-raw`,原始 HTML 按文本转义,危险协议由默认 `urlTransform` 清空;
  宽表格单独套一层横向滚动。用户消息 / 工具结果 / 审批理由**不**走这里。
- `src/SessionSidebar.tsx`、`src/TodoPanel.tsx` — T12-4 侧栏与三态面板;
  T17 起侧栏只展示 `SessionSummary.title`(server 首轮用户问题前缀),
  `session_id` 只作选择 / 删除的键,缺 title 降级「新会话」。
  侧栏的「N 条」取自 `SessionSummary.message_count`:T18 起由 server 的 apps 层
  会话索引维护(写路径标脏、终态后单会话重算),`GET /sessions` 不再逐会话读
  全量历史;响应形状未变,前端零改动。**不要**为凑列表信息在前端逐个拉 history。
- `src/index.css` — Tailwind v4 + shadcn/ui 设计令牌(light);`components.json`
  是 shadcn CLI 配置,后续 `npx shadcn@latest add <name>` 直接把组件源码生成到
  `src/components/ui/`;`@/` 别名由 `vite.config.ts` 与 `tsconfig.json` 同步声明。
  T20 追加 `.markdown-body` 最小排版(preflight 清掉了默认样式)与
  `.streaming-caret` 伪元素光标;等宽字体族抽成 `--font-code` 与工具卡共用。
- `src/components/ui/*` — shadcn 组件源码(button / badge / input / textarea /
  card / alert / switch),业务组件只做组合,不再写散装样式。
- `scripts/record_*.py` — fixture 录制(TestModel 驱动真工具实跑,经 server 路径采集),
  `src/testdata/*.json` 为录制产物,vitest 回放做结构回归。

## 红线

- 前端无 API key、无任何 model/tool 逻辑:一切经 AG-UI + REST,业务判断零行。
- 依赖装在本目录 `package-lock.json`,不进 Python workspace。T20 新增的
  `react-markdown` / `remark-gfm` 只在浏览器侧,生产依赖 `npm audit --omit=dev`
  零漏洞(dev 侧 vitest / tinypool 告警为 T16 起的既有基线)。
- 会话恢复走「快照而非重放」:经 GET /sessions/{id}/history 的持久化投影重建条目,
  不重放事件流(重放会再执行工具,副作用风险设计层面禁死)。T19 的 `approvals`
  是同一快照里的 additive 字段:审批卡**只从持久化记录重建**,不从 SSE buffer /
  进程内状态推导;切会话、刷新页面、server 重启都必须能看到一致的三态记录。
  恢复态裁决没有 SSE 订阅者,成功后按快照重拉一次同步续跑结果,不要改成订阅
  旧 run 的事件流(会与快照重复出条目)。
- **只有助手文本渲染 Markdown**:用户消息是原文、工具结果是代码 / diff / 日志、
  审批理由是短句,改成 markdown 会破坏语义(例如把 diff 的 `+` 当列表);
  恢复态与流式态必须共用 `Markdown`,不要另写一套「只在终态解析」的分支。
- **结构回归锚点**:`bubble` / `tool-card done` / `diff-line diff-add` /
  `sidebar-item active` 等旧语义 class 一律保留——vitest 的 SSR 断言锁的是结构,
  换视觉时只改 Tailwind 类与组件,不要顺手删这些类名。
- **侧栏不展示会话 ID**:可见文案(含 `title` tooltip)一律取自 `title`,
  不回退到 `session_id`;老 server 无此字段时显示占位,不做前端二次推导。
