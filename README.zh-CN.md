# mainspring

**发条供力、擒纵控速——自主运转、精密受控。**

一个 core 只依赖 `pydantic + httpx` 的 Python Agent 框架。MCP、workflow 编排、会话后端、OTel、
沙箱、编码工具全部是可装卸的外挂：装上就有，卸掉核心照常跑。

[English](README.md) | 简体中文

[![CI](https://github.com/chyong/mainspring/actions/workflows/ci.yml/badge.svg)](https://github.com/chyong/mainspring/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/mainspring-agent.svg)](https://pypi.org/project/mainspring-agent/)
[![Python](https://img.shields.io/pypi/pyversions/mainspring-agent.svg)](https://pypi.org/project/mainspring-agent/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

![mainspring-coder 终端演示:工具调用、diff、审批确认,最后测试通过](docs/assets/coder-demo.gif)

## 它解决什么

| 约束 | 落地方式 |
|---|---|
| **依赖只有两项** | `pip install mainspring-agent` 只装 `pydantic` 与 `httpx`；厂商 SDK 一律不引，全部直连 HTTP。 |
| **换模型不改代码** | 13 种方言：一份 OpenAI 兼容基类 + Anthropic / Gemini 原生实现。改 `provider` 与 `model` 两行，`Agent` 不动；能力缺失要么提前报错，要么显式降级，不和厂商 500 硬碰。 |
| **管控是声明式的** | 轮数 / token / 墙钟 / 无进展四类预算、工具白名单、输入输出护栏、人工审批（挂起 → 裁决 → 恢复）都是 `Agent` 上的声明位，不是散落在业务代码里的 if。 |
| **隔离是被强制的** | `import-linter` 契约保证 core 不 import 任何外挂、外挂之间互不 import；CI 逐个卸载外挂后核心套件仍然全绿。 |
| **可观测、可回放** | 每一步都发 `RunEvent`；内置 `ConsoleSink`，OTel 外挂把同一串事件变成 span 树；录制的 JSONL 能回放成完全相同的事件序列。 |

## 安装

```bash
pip install mainspring-agent
```

导入名仍是 `mainspring`——PyPI 上 `mainspring` 这个发行名已被另一个项目占用，所以发行名加了
`-agent` 后缀。

按需安装外挂：

```bash
pip install "mainspring-agent[config]"   # YAML 配置装载（pyyaml）
pip install mainspring-coding-tools      # 14 个编码工具 + 终端 REPL
pip install mainspring-mcp               # MCP client（stdio + Streamable HTTP）
pip install mainspring-otel              # OpenTelemetry 导出 + 回放 CLI
```

## 30 秒跑通（零 API key）

需要 Python ≥ 3.11 和本机 [Ollama](https://ollama.com/)：

```bash
ollama pull qwen3:14b
```

```python
from mainspring import Agent, Runner, tool
from mainspring.providers.ollama import create_model

@tool
def add(a: int, b: int) -> int:
    """两数相加。"""
    return a + b

agent = Agent(
    name="assistant",
    instructions="能用工具就用工具，回答简洁。",
    model=create_model("qwen3:14b"),   # 本机模型，零成本
    tools=[add],
)

result = Runner().run_sync(agent, "用 add 算 2 + 3，然后回答。")
print(result.status, result.finish_reason, result.message.text_content())
```

换云端模型只改两行：

```python
from mainspring.providers.deepseek import create_model

model = create_model("deepseek-chat")   # 读取环境变量 DEEPSEEK_API_KEY
```

密钥只经环境变量进入，不写 YAML、不进事件、不进 trace。

## 终端编码助手

```bash
pip install mainspring-coding-tools
mainspring-coder --root .
```

工具卡片、diff、写文件与执行命令前的 `y/n` 审批全在终端里。三个起步命令：`/new` 开新会话、
`/resume` 恢复中断的运行、`/model <name>` 切换模型。只读工具不问，有副作用的操作必问。

## HTTP 服务与 Web UI

应用层按制品交付、不发 PyPI，因此从仓库运行：

```bash
git clone https://github.com/chyong/mainspring
cd mainspring
uv sync
uv run uvicorn mainspring_server.app:app --port 8900
```

服务端提供 AG-UI 事件流（SSE）与会话 / 审批 REST；React 前端与 Tauri 桌面壳在 `apps/` 下。

## 仓库结构

```text
core/                  # 框架本体（目录名 core，导入名 mainspring）
extras/                # 11 个独立外挂：mcp / workflow / session-{sqlite,redis,postgres} /
                       # otel / memory / sandbox / coding-tools / eval-online / langfuse
apps/                  # 应用层：mainspring-server（HTTP）/ web（React）/ desktop（Tauri）
examples/              # 可直接运行的示例，默认零 API 零网络
docs/                  # mkdocs 文档站
mainspring.yaml        # 配置层：模型 / 存储 / 预算
```

## 一个例子：装配只改 YAML

```yaml
model:
  provider: deepseek
  model: deepseek-chat

run:
  max_turns: 20
  token_budget: 200000
  wall_clock: 300s
  no_progress_steps: 5
```

模型、预算、会话后端、追踪 sink 都走 `mainspring.yaml`。装配代码里只留业务：

```python
from mainspring.config import build_agent, build_runner, load_config_file

config = load_config_file("mainspring.yaml")
agent = build_agent(config, tools=[add])
result = build_runner(config).run_sync(agent, "用 add 算 2 + 3，然后回答。")
```

## 性能

框架开销与模型延迟分开量（本机 `qwen3:14b`，2026-10-31）：

| 场景 | 端到端 p50 | 框架开销 p50 |
|---|---|---|
| 单步 run（零延迟合成模型） | 0.044 ms | 0.039 ms |
| 工具步（1 次工具调用） | 0.315 ms | 0.301 ms |
| 回放客服工单（Hook + 2 工具 + 结构化输出） | 0.958 ms | — |
| 真机 run（`qwen3:14b`） | 18,334 ms | **1.41 ms**（< 0.01%） |

单次 run 的 `tracemalloc` 峰值 25.2 KB。复现：`uv run python benchmarks/bench_run.py`（零 API 零网络）。

## 文档

- [快速开始](docs/quickstart.md)：从零到一个能用的 agent
- [六层总览](docs/concepts/index.md)：理解框架结构
- [工具设计纪律](docs/guides/tool-design.md)：写一个模型真的会调用的工具
- [HITL 与审批](docs/guides/hitl.md)：给危险操作加人工确认
- [多模型切换与降级](docs/guides/model-switching.md)
- [API 参考](docs/api/index.md)

本地预览：`uv sync --group docs && uv run mkdocs serve`。

## 开发

```bash
uv sync            # 一次装齐 workspace、外挂与开发工具
uv run pytest      # 700+ 用例
```

每次提交必须过的门禁：

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy                       # strict：core + server
uv run lint-imports               # 依赖方向契约
uv run pytest                     # 覆盖率门槛 85%（core 当前 100%）
```

CI 全程禁网、零 API key：模型调用走录制夹具回放；六个产品示例默认也能离线跑通。

细节见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 状态

`v0.1.0`。框架、外挂、CLI、server、Web 端均可用。已知缺口：八家云厂商的真机冒烟仍需在有 key
的环境复跑；本机 Ollama 路径与全部零密钥回放路径已验证。

变更明细见 [CHANGELOG.md](CHANGELOG.md)，兼容策略见 [发版文档](docs/release.md)。

## 贡献

欢迎 issue 与 PR。动手前请读 [CONTRIBUTING.md](CONTRIBUTING.md) 与
[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)；安全问题请走 [SECURITY.md](SECURITY.md)，不要开公开
issue。

## License

MIT，见 [LICENSE](LICENSE)。
