# 快速开始(5 分钟)

目标:从零到一个带工具、能回答的 agent,并知道下一步该改哪个文件。

> **实测记录(2026-10-31,Windows / Python 3.13 / 本机 Ollama qwen3:14b):**
> `examples/quickstart.py` 一次运行完成两轮工具调用 + 终答,首次冷启动 **34.6 秒**,
> 复跑 **22.9 秒**(含模型推理;不含首次依赖安装)。这是「从零到跑通 ≤5 分钟」的本机计时
> 证据;未接触者实测并入 v0.1.0 发布验收(T5-4)复跑。

## 1. 准备环境

需要 Python ≥ 3.11 与 [uv](https://docs.astral.sh/uv/)。零 API key 路径还需要本机
[Ollama](https://ollama.com/):

```bash
ollama pull qwen3:14b     # 约 9 GB;已有其它模型就改 mainspring.yaml 的 model
```

首次安装依赖(仓库根目录):

```bash
uv sync
```

## 2. 运行

```bash
uv run python examples/quickstart.py
```

预期输出(模型措辞可能不同,结构一致):

```text
status=finished finish_reason=stop
2 + 3 的结果是 5,"mainspring" 的字符数是 10。
```

## 3. 读懂这 30 行

[`examples/quickstart.py`](https://github.com/mainspring-dev/mainspring/blob/main/examples/quickstart.py)
只做四件事:

1. `@tool` 把普通函数变成工具——**参数类型注解就是 JSON Schema**,docstring 就是给模型看的说明;
2. `load_config_file("mainspring.yaml")` 读配置(模型 / 预算 / 会话 / 追踪);
3. `build_agent(config, tools=[...])` 把声明与工具装配成 `Agent`;
4. `build_runner(config).run_sync(...)` 同步执行,返回 `RunResult`。

改行为基本只改两处:

| 想改 | 改哪里 |
|---|---|
| 模型 / 厂商 / 端点 | `mainspring.yaml` 的 `model` 段 |
| 预算 / 会话 / 追踪 | `mainspring.yaml` 的 `run` / `session` / `tracing` 段 |
| 工具 / 指令 / 护栏 / 审批 | 代码里的 `Agent` 声明位(见 [L4 策略层](concepts/l4-policies.md)) |

## 4. 换成云端模型(可选)

只改 `mainspring.yaml` 两行,再设一个环境变量:

```yaml
model:
  provider: deepseek
  model: deepseek-chat
```

```bash
# PowerShell: $env:DEEPSEEK_API_KEY = "..."
export DEEPSEEK_API_KEY="sk-..."
uv run python examples/quickstart.py
```

密钥只经环境变量进入,永不写入 yaml 与事件序列化。各厂商的 `provider` 名称与默认端点见
[多模型切换与降级](guides/model-switching.md)。

## 5. 出问题先看这两处

- **`ConfigError: 缺少环境变量 ...`** — yaml 里用了 `${VAR}` 但变量没设;
- **连接被拒 / 404** — Ollama 没启动或模型没拉取;本机端点用 `127.0.0.1` 而不是 `localhost`
  (部分 Windows 环境的 IPv6 解析会让连接失败)。

## 下一步

- 理解框架结构:[六层总览](concepts/index.md)
- 写一个模型真的会用的工具:[工具设计纪律](guides/tool-design.md)
- 给危险操作加人工审批:[HITL 与审批](guides/hitl.md)
- 看完整示例:`examples/hitl_approval.py`、`examples/guardrail_injection.py`、
  `examples/full_stack_demo.py`(MCP + workflow + OTel 联合演示)

---

# 产品端:三条上手路径

框架 API 之外,mainspring 有三个开箱即用的产品端。它们共享同一份内核装配,
换模型 / 后端 / 预算仍然只改 `mainspring.yaml`。

## A. CLI 三命令起步(终端编码助手)

```bash
uv run python examples/coding_cli.py
```

REPL 内三个起步命令(`/help` 看全量,`/quit` 退出):

| 命令 | 作用 |
|---|---|
| `/new` | 开新会话(工具卡片 + diff + 审批 y/n 全在终端里) |
| `/resume` | 恢复中断的运行(崩溃 / 超时后接着跑) |
| `/model <name>` | 切换模型(走 yaml 同款方言层) |

> **回放记录(2026-11-11,Windows / qwen3:14b):** 启动即出 `mainspring-coder`
> 提示符,`/quit` 干净退出。REPL 零业务逻辑——只渲染事件与转发输入,
> 装配面在 `examples/coding_cli.py`。
>
> bash 工具的沙箱引擎由装配层注入(默认 `--engine subprocess`,①防误伤档;
> `bwrap` / `seatbelt` 为强隔离档,`local` 保留本机直跑旧行为)。coding-tools
> 自身不 import sandbox(extras 独立契约),不注入时回落到 `LocalEngine`。

## B. server 一键起(HTTP 协议面)

```bash
uv run python -m mainspring_server --port 8900
curl http://127.0.0.1:8900/healthz        # {"status":"ok",...}
```

一键即起:AG-UI 事件流(SSE)+ 会话与审批 REST,协议冻结见
[ADR-016](adr/ADR-016-agui-protocol.md)。常用装配开关:

```bash
# server 自持 UI(把 web 构建产物直接发出来,桌面壳 / 无前端开发场景)
uv run python -m mainspring_server --port 8900 --web-dist apps/web/dist
# 单机 Bearer 鉴权(缺省关,令牌只经环境变量;静态 UI 仍可加载,页面顶部填令牌)
MAINTSPRING_AUTH_TOKEN=xxx uv run python -m mainspring_server --port 8900
# 跨会话长期记忆(需 mainspring-memory 外挂)
uv run python -m mainspring_server --port 8900 --memory-db mainspring-memory.db
```

> **回放记录(2026-11-11):** 起服 + `/healthz` 探活一次通过;完整动线
> (工具卡片 → 审批 → 断线续读 → 恢复)由 `scripts/demo_product_flow.py`
> 机器回放,mock 与本机 Ollama 双模式全绿。

## C. web 连接(浏览器端)

```bash
cd apps/web
npm install
npm run dev      # http://localhost:5173,vite 把 /runs /sessions 代理到 127.0.0.1:8900
```

浏览器端零业务逻辑:工具卡片 / diff 视图 / 审批交互 / 会话侧栏全部经协议渲染。
注意:本机若有代理环境变量(`http_proxy` 全大小写),vite 代理与直连都会被劫持,
先清掉再起(`unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY`)。

## 产品端共同红线

- 前端 / 壳 / REPL 零业务逻辑与零密钥:模型、工具、审批语义全部在内核与 server;
- 一切经协议(AG-UI + REST,ADR-016 冻结);会话恢复走快照而非重放;
- 发布口径见仓库 README「应用交付与版本策略」。
