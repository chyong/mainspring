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
