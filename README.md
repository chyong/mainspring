# mainspring

> 发条供力、擒纵控速——自主运转、精密受控的自研 Python Agent 框架。

core 仅依赖 `pydantic + httpx`;多模型接入靠 provider 方言层(OpenAI 兼容系一份基类 + Anthropic / Gemini 原生方言);编排、MCP、会话后端、OTel 全部外挂化,可整体移除。

## 仓库结构

```text
core/                  # 核心包(目录名 core,导入名 mainspring):types / model / tool / agent / runner / session / hooks / tracing + providers/
extras/                # 六个独立发版外挂:mcp / workflow / session-{sqlite,redis,postgres} / otel
mainspring.yaml        # 配置切换层:换模型 / 存储 / 预算只改此文件
```

## 状态

M-1 工程化准备进行中(执行看板见 [agent-framework-implementation-plan.md](agent-framework-implementation-plan.md)):

- [x] T0-1 monorepo 骨架(uv workspace 单仓多包,core 与 extras 独立可发版)
- [ ] T0-2 质量门禁 CI
- [ ] T0-3 公开 API 预算守卫
- [ ] T0-4 命名定稿与 ADR 决策集
- [ ] T0-5 本地验证环境(docker compose + Ollama)

## 开发

```bash
uv sync    # 一键装齐(Python >= 3.11;uv 自动管理虚拟环境与 Python 版本)
```

## License

MIT
