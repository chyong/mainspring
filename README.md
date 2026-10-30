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

M-1 工程化准备 + M0 能跑 + M1 能管 已完成(2026-10-30;执行看板见 [agent-framework-implementation-plan.md](agent-framework-implementation-plan.md),变更明细见 [CHANGELOG.md](CHANGELOG.md)):

- [x] M-1:T0-1 monorepo 骨架 / T0-2 质量门禁 CI / T0-3 公开 API 预算守卫 / T0-4 命名与 ADR / T0-5 本地验证环境
- [x] M0:词汇表 v1 / ChatModel / Provider / OpenAI 兼容基类 / 工具系统 / Runner 循环 / Session 与 Tracing / run_sync / quickstart / 红线守卫 / 配置装载(T1-1 ~ T1-11)
- [x] M1:Hook 三态与白名单 / 输入输出护栏并行 fail-fast / 预算四件套 / TokenCounter / SQLite 会话后端与断点续跑 / HITL 审批挂起恢复 / 录制回放与 CI 禁网 / 错误分类表与并发限流(T2-1 ~ T2-10)

门禁:358 用例全绿、core 覆盖率 100%、ruff + mypy strict + import-linter 零告警;CI 全程无外部 API 调用(全局禁网 + 本地录制夹具回放);quickstart 与 M1 两个示例均在本机 Ollama(零 API key)真机跑通。

M1 的红线是**循环体冻结**:Hook / 护栏 / 预算 / HITL / 限流全部经 `Agent` 声明位与事件接入,`Runner._loop` 结构未变。

已知待补:云端三家(DeepSeek / Qwen / GLM 或 OpenAI)真机冒烟与「换三家只改 yaml」实调用,需有 API key 的环境复跑(见看板审计记录)。

下一阶段 M2(能换)待启动。

## 示例

```bash
uv run python examples/quickstart.py           # 3 个工具的最小闭环(T1-9)
uv run python examples/guardrail_injection.py  # 不可信工具 + 提示注入护栏(T2-3)
uv run python examples/hitl_approval.py        # 审批挂起 → 裁决 → 恢复(T2-7);--deny 演示拒绝
uv run python examples/audit_whitelist.py      # 白名单 + 审计 + 预算收口(T2-2 / T2-4)
uv run python examples/prompt_cache.py         # 前缀稳定 vs 漂移:缓存省 59.4% vs 0%(T3-8)
```

## 开发

```bash
uv sync    # 一键装齐(Python >= 3.11;uv 自动管理虚拟环境与 Python 版本)
```

真机冒烟(有 key 就跑云端,没 key 只跑本机 Ollama;结果表能直接落 docs):

```bash
uv run python scripts/smoke_reasoning.py                      # thinking 矩阵(T3-9)
uv run python scripts/smoke_reasoning.py --write docs/reasoning-matrix.md
```

## License

MIT
