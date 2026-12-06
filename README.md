# mainspring

**Autonomous motion, precise control.**

A Python agent framework whose core has exactly two runtime dependencies: `pydantic` and `httpx`.
Everything else — MCP, workflow graphs, session stores, OpenTelemetry, sandboxing, coding tools — is
an opt-in package you can remove without touching the core.

English | [简体中文](README.zh-CN.md)

[![CI](https://github.com/chyong/mainspring/actions/workflows/ci.yml/badge.svg)](https://github.com/chyong/mainspring/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/mainspring-agent.svg)](https://pypi.org/project/mainspring-agent/)
[![Python](https://img.shields.io/pypi/pyversions/mainspring-agent.svg)](https://pypi.org/project/mainspring-agent/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Docs](https://img.shields.io/badge/docs-online-blue.svg)](https://chyong.github.io/mainspring/)

![mainspring-coder terminal demo: tool calls, a diff, an approval prompt, and a passing test run](docs/assets/coder-demo.gif)

## Why another agent framework?

Most agent frameworks grow into platforms. mainspring is built around five constraints instead.

| Constraint | What it means |
|---|---|
| **Two dependencies** | `pip install mainspring-agent` pulls in `pydantic` and `httpx`. Provider SDKs are never imported; every vendor is spoken to over plain HTTP. |
| **One switch for models** | 13 dialects: an OpenAI-compatible base plus native Anthropic and Gemini. Change `provider` and `model`, keep the same `Agent`. Missing capabilities degrade explicitly or fail before the request — never a vendor-side 500. |
| **Control is declarative** | Turn/token/wall-clock/no-progress budgets, tool allowlists, input and output guardrails, and human-in-the-loop approve → deny → resume are all declaration slots on `Agent`, not `if` statements scattered through business code. |
| **Isolation is enforced** | `import-linter` contracts make it impossible for the core to import an extra, or for extras to import each other. CI uninstalls each extra in turn and the core suite stays green. |
| **Observable and replayable** | Every step emits a `RunEvent`. The console sink is built in; the OTel extra turns the same stream into a span tree. Recorded JSONL replays into an identical event sequence. |

## Install

```bash
pip install mainspring-agent
```

The import name stays `mainspring` — the PyPI name `mainspring` was already taken by another project.

Optional pieces are separate packages:

```bash
pip install "mainspring-agent[config]"   # YAML config loader (pyyaml)
pip install mainspring-coding-tools      # 14 coding tools + terminal REPL
pip install mainspring-mcp               # MCP client (stdio + Streamable HTTP)
pip install mainspring-otel              # OpenTelemetry export + replay CLI
```

## Quickstart — no API key

Requires Python ≥ 3.11 and [Ollama](https://ollama.com/):

```bash
ollama pull qwen3:14b
```

```python
from mainspring import Agent, Runner, tool
from mainspring.providers.ollama import create_model

@tool
def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b

agent = Agent(
    name="assistant",
    instructions="Use tools when they help. Keep answers short.",
    model=create_model("qwen3:14b"),   # local, zero cost
    tools=[add],
)

result = Runner().run_sync(agent, "What is 2 + 3?")
print(result.status, result.finish_reason, result.message.text_content())
```

To use a cloud model, swap the import and the model name — the agent code does not change:

```python
from mainspring.providers.deepseek import create_model

model = create_model("deepseek-chat")   # reads DEEPSEEK_API_KEY
```

Keys only ever enter through environment variables. They are never written to YAML files, event
payloads, or traces.

## Terminal coding agent

```bash
pip install mainspring-coding-tools
mainspring-coder --root .
```

You get tool cards, diffs, and a `y/n` approval prompt for every write or shell command. Three
commands to start: `/new` (new session), `/resume` (continue an interrupted run), `/model <name>`
(switch model). Read-only tools run without asking; side effects do not.

## HTTP server and web UI

The application layer is delivered as artifacts rather than PyPI packages, so this part runs from a
clone:

```bash
git clone https://github.com/chyong/mainspring
cd mainspring
uv sync
uv run uvicorn mainspring_server.app:app --port 8900
```

The server exposes an AG-UI event stream (SSE) plus REST endpoints for sessions and approvals.
A React web client and a Tauri desktop shell live under `apps/`.

## Repository layout

```text
core/                  # framework (directory is core/, import name is mainspring)
extras/                # 11 independent packages: mcp, workflow, session-{sqlite,redis,postgres},
                       # otel, memory, sandbox, coding-tools, eval-online, langfuse
apps/                  # application layer: mainspring-server (HTTP), web (React), desktop (Tauri)
examples/              # runnable examples, all offline-capable by default
docs/                  # mkdocs documentation site
mainspring.yaml        # config layer: model, storage, budgets
```

## Performance

Framework overhead is measured separately from model latency (local `qwen3:14b`, 2026-10-31):

| Scenario | End-to-end p50 | Framework overhead p50 |
|---|---|---|
| Single-step run (synthetic model) | 0.044 ms | 0.039 ms |
| Tool step (one tool call) | 0.315 ms | 0.301 ms |
| Replayed support-ticket run (hooks + 2 tools + structured output) | 0.958 ms | — |
| Live run (`qwen3:14b`) | 18,334 ms | **1.41 ms** (< 0.01%) |

`tracemalloc` peak per run: 25.2 KB. Reproduce with `uv run python benchmarks/bench_run.py`
(no API, no network).

## Documentation

- [Quickstart](docs/quickstart.md) — from zero to a working agent
- [Core concepts](docs/concepts/index.md) — the six layers of the framework
- [Tool design](docs/guides/tool-design.md) — writing tools a model actually calls correctly
- [HITL and approvals](docs/guides/hitl.md) — human approval for dangerous operations
- [Model switching and fallback](docs/guides/model-switching.md)
- [API reference](docs/api/index.md)

The docs site is built with mkdocs: `uv sync --group docs && uv run mkdocs serve`.

## Development

```bash
uv sync            # installs the workspace, extras, and dev tools
uv run pytest      # 700+ tests
```

Quality gates that must pass on every commit:

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy                       # strict, core + server
uv run lint-imports               # dependency-direction contracts
uv run pytest                     # coverage gate: 85% (currently 100% on core)
```

CI runs with no network access and no API keys: recorded fixtures replay the model calls. The same
property holds locally — every example runs offline by default.

More detail in [CONTRIBUTING.md](CONTRIBUTING.md).

## Status

`v0.1.0`. The framework, extensions, CLI, server, and web client are usable today. Known gap: cloud
smoke tests for eight hosted providers still need to be re-run with real API keys; the locally
reachable Ollama path and all zero-key replay paths are verified.

See [CHANGELOG.md](CHANGELOG.md) for what changed, and the [roadmap](docs/release.md) for the
compatibility policy.

## Contributing

Issues and pull requests are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) and
[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) first. Security reports go through
[SECURITY.md](SECURITY.md), not public issues.

## License

MIT — see [LICENSE](LICENSE).
