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
  POST /runs → SSE 订阅,`?cursor=` 断线续读,终态收流不重连。
- `src/useChat.ts` — 事件 → 聊天条目:TEXT_MESSAGE_* 按 messageId 聚合流式渲染,
  TOOL_CALL_* 按 toolCallId 聚合;CUSTOM(approval)事件 T12-3 接手,本卡忽略不丢。
- `src/App.tsx` — 基础聊天页:发送 / 流式气泡 / 工具条目 / 错误提示 / 断开订阅。

## 红线

- 前端无 API key、无任何 model/tool 逻辑:一切经 AG-UI + REST,业务判断零行。
- 依赖装在本目录 `package-lock.json`,不进 Python workspace。
