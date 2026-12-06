# mainspring

mainspring 是一个开源的 Python Agent 框架，core 的运行时依赖只有两个包：`pydantic` 与 `httpx`。
MCP、workflow 编排、会话后端、OpenTelemetry、沙箱、编码工具都作为独立包发布，卸掉之后 core
照常工作。

[English](README.md) | 简体中文

[![CI](https://github.com/chyong/mainspring/actions/workflows/ci.yml/badge.svg)](https://github.com/chyong/mainspring/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/mainspring-agent.svg)](https://pypi.org/project/mainspring-agent/)
[![Python](https://img.shields.io/pypi/pyversions/mainspring-agent.svg)](https://pypi.org/project/mainspring-agent/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

![mainspring-coder 终端演示:工具调用、diff、审批确认,最后测试通过](docs/assets/coder-demo.gif)

## 项目状态

当前版本 `v0.1.1`，处于开发者预览阶段。框架、外挂、CLI、server 与 Web 端都已可用，但设计仍在
收敛，次要版本之间可能发生 API 变化。

已知缺口：八家云厂商的真机冒烟仍需在有 key 的环境复跑；本机 Ollama 路径与全部零密钥回放路径
已验证。变更见[发行说明](https://github.com/chyong/mainspring/releases)，兼容策略见[发版文档](docs/release.md)。

## 设计约束

core 被刻意保持得很小，五条约束决定了什么能进来：

| 约束 | 落地方式 |
|---|---|
| **依赖只有两项** | `pip install mainspring-agent` 只装 `pydantic` 与 `httpx`。不引任何厂商 SDK，全部直连 HTTP。 |
| **换模型不改代码** | 13 种方言：一份 OpenAI 兼容基类加 Anthropic / Gemini 原生实现。只改 `provider` 与 `model`，`Agent` 不动。能力不支持时在请求前失败，而不是留到厂商侧报错。 |
| **管控是声明式的** | 轮数、token、墙钟、无进展四类预算，工具白名单，输入输出护栏，人工审批（挂起 → 裁决 → 恢复）都是 `Agent` 上的声明位，不是散落在业务代码里的 if。 |
| **隔离是被强制的** | `import-linter` 契约禁止 core import 任何外挂，也禁止外挂互相 import。CI 逐个卸载外挂后核心套件仍然全绿。 |
| **可观测、可回放** | 每一步都发 `RunEvent`。内置 `ConsoleSink`，OTel 外挂把同一串事件变成 span 树；录制的 JSONL 能回放成完全相同的事件序列。 |

## 运行

### 从 PyPI 安装

```bash
pip install mainspring-agent
```

导入名是 `mainspring`；发行名用 `mainspring-agent`，因为 `mainspring` 这个 PyPI 名字已被另一个
项目占用。

外挂按需安装：

```bash
pip install "mainspring-agent[config]"   # YAML 配置装载（pyyaml）
pip install mainspring-coding-tools      # 14 个编码工具与终端 REPL
pip install mainspring-mcp               # MCP client（stdio 与 Streamable HTTP）
pip install mainspring-otel              # OpenTelemetry 导出与回放 CLI
```

### 零 API key 跑通

需要 Python 3.11 及以上，以及本机 [Ollama](https://ollama.com/)：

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

换云端模型时，agent 代码不变，只改导入与模型名：

```python
from mainspring.providers.deepseek import create_model

model = create_model("deepseek-chat")   # 读取环境变量 DEEPSEEK_API_KEY
```

密钥只经环境变量进入，不写 YAML、不进事件、不进 trace。

### 终端编码助手

```bash
pip install mainspring-coding-tools
mainspring-coder --root .
```

写文件或执行命令前会显示工具卡片、diff 与 `y/n` 审批。只读工具不问，有副作用的操作必问。三个
起步命令：`/new`、`/resume`、`/model <name>`。

### 从源码运行 server 与 Web UI

应用层按制品交付、不发 PyPI，因此从仓库运行：

```bash
git clone https://github.com/chyong/mainspring
cd mainspring
uv sync
uv run uvicorn mainspring_server.app:app --port 8900
```

服务端提供 AG-UI 事件流（SSE），以及会话与审批的 REST 接口。React 前端与 Tauri 桌面壳在
`apps/` 下。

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

模型、预算、会话后端、追踪 sink 都走 `mainspring.yaml`，业务代码只留业务：

```python
from mainspring.config import build_agent, build_runner, load_config_file

config = load_config_file("mainspring.yaml")
agent = build_agent(config, tools=[add])
result = build_runner(config).run_sync(agent, "用 add 算 2 + 3，然后回答。")
```

## 性能

框架开销与模型延迟分开测量（本机 `qwen3:14b`，2026-10-31）：

| 场景 | 端到端 p50 | 框架开销 p50 |
|---|---|---|
| 单步 run（零延迟合成模型） | 0.044 ms | 0.039 ms |
| 工具步（1 次工具调用） | 0.315 ms | 0.301 ms |
| 回放客服工单（Hook + 2 工具 + 结构化输出） | 0.958 ms | — |
| 真机 run（`qwen3:14b`） | 18,334 ms | **1.41 ms**（< 0.01%） |

单次 run 的 `tracemalloc` 峰值 25.2 KB。复现：`uv run python benchmarks/bench_run.py`，零 API
零网络。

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

每次提交必须通过的门禁：

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy                       # strict：core 与 server
uv run lint-imports               # 依赖方向契约
uv run pytest                     # 覆盖率门槛 85%（core 当前 100%）
```

CI 全程禁网、零 API key，模型调用走录制夹具回放；示例默认也能离线跑通。细节见
[CONTRIBUTING.md](CONTRIBUTING.md)。

## 社区与支持

- 问题、想法与缺陷：[GitHub Discussions](https://github.com/chyong/mainspring/discussions) 与 [Issues](https://github.com/chyong/mainspring/issues)。
- 安全报告：按 [SECURITY.md](SECURITY.md) 私下提交，不要开公开 issue。
- 参与贡献：先读 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。

## 引用

```bibtex
@misc{mainspring2026,
  title={mainspring: A two-dependency Python agent framework},
  author={mainspring contributors},
  year={2026},
  publisher={GitHub},
  howpublished={\url{https://github.com/chyong/mainspring}}
}
```

## License

MIT，见 [LICENSE](LICENSE)。
