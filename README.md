# mainspring

> 发条供力、擒纵控速——自主运转、精密受控的自研 Python Agent 框架。

core 仅依赖 `pydantic + httpx`;多模型接入靠 provider 方言层(OpenAI 兼容系一份基类 + Anthropic / Gemini 原生方言);编排、MCP、会话后端、OTel 全部外挂化,可整体移除。

## 产品端(三个开箱即用)

| 端 | 一句话 | 上手 |
|---|---|---|
| CLI | 终端编码助手:工具卡片 + diff + 审批,`/new` `/resume` `/model` 三命令起步 | `uv run python examples/coding_cli.py` |
| server | HTTP 协议面:AG-UI 事件流 + 会话/审批 REST,一键起服 | `uv run python -m mainspring_server --port 8900` |
| web / desktop | 浏览器端(vite dev)与桌面壳(Tauri,server 自持 UI),前端零业务逻辑 | `apps/web`、`apps/desktop`,见 quickstart 产品端三章 |

三条路径共同红线:零业务逻辑 / 零密钥 / 一切经协议(AG-UI + REST,ADR-016);
quickstart 有逐步回放记录;发布口径见下文「应用交付与版本策略」。

## 仓库结构

```text
core/                  # 核心包(目录名 core,导入名 mainspring):types / model / tool / agent / runner / session / hooks / tracing + providers/
extras/                # 九个独立发版外挂:mcp / workflow / session-{sqlite,redis,postgres} / otel / memory / sandbox / coding-tools
mainspring.yaml        # 配置切换层:换模型 / 存储 / 预算只改此文件
apps/                  # 应用层(M10 起):mainspring-server(HTTP 协议面)/ web(React)/ desktop(Tauri 壳)
```

## 状态

M-1 工程化准备 + M0 能跑 + M1 能管 + M2 能换 + M3 能长 + M4 打磨发版 已完成(2026-10-30 ~ 2026-10-31,`v0.1.0` 已打 tag;执行看板见 [agent-framework-implementation-plan.md](agent-framework-implementation-plan.md),变更明细见 [CHANGELOG.md](CHANGELOG.md)):

- [x] M-1:T0-1 monorepo 骨架 / T0-2 质量门禁 CI / T0-3 公开 API 预算守卫 / T0-4 命名与 ADR / T0-5 本地验证环境
- [x] M0:词汇表 v1 / ChatModel / Provider / OpenAI 兼容基类 / 工具系统 / Runner 循环 / Session 与 Tracing / run_sync / quickstart / 红线守卫 / 配置装载(T1-1 ~ T1-11)
- [x] M1:Hook 三态与白名单 / 输入输出护栏并行 fail-fast / 预算四件套 / TokenCounter / SQLite 会话后端与断点续跑 / HITL 审批挂起恢复 / 录制回放与 CI 禁网 / 错误分类表与并发限流(T2-1 ~ T2-10)
- [x] M2:Anthropic 与 Gemini 原生方言 / 主备降级链 / 结构化输出三策略 / 流式聚合 / 并行工具 / 上下文压缩 / prompt cache 与用量口径 / reasoning 矩阵 / 评测 harness / 国内五家薄配置(T3-1 ~ T3-12)
- [x] M3:MCP 工具源 / workflow 编排 / SQLite + Redis + Postgres 三会话后端 / OTel 事件转 span 与回放 / 外挂隔离 CI 矩阵 / 全外挂联合演示(T4-1 ~ T4-6)
- [x] M4:mkdocs 文档站与自动 API 参考 / 三个场景示例(回放 + 真机 + 重录) / 版本与弃用策略 + 发布 workflow / 轻量性能基准 / v0.1.0 发布验收(T5-1 ~ T5-5)

门禁:734 用例全绿、core 覆盖率 100%、ruff + mypy strict + import-linter(3 契约)零告警;CI 全程无外部 API 调用(全局禁网 + 本地录制夹具回放);quickstart / M1 两个示例 / prompt cache 与长会话示例均零 API key 可跑;文档站 `mkdocs build --strict` 与 API 参考漂移检查进 CI。

M1 的红线是**循环体冻结**:Hook / 护栏 / 预算 / HITL / 限流全部经 `Agent` 声明位与事件接入,`Runner._loop` 结构未变。
M2 的红线是**Profile 能力降级全覆盖**:每一项能力标志都有「配错了会怎样」的用例——硬需求缺
(`supports_tools` / `supports_vision`)在发请求前抛 `UnsupportedCapability`,软需求缺
(并行工具 / reasoning)降级并留 warning;三方言跑同一份业务代码,工具参数与回答逐字一致。

M3 的红线是**外挂零反向依赖**:core 不 import 任何外挂,外挂之间也互不 import(import-linter
3 契约),CI 逐格卸载外挂后核心套件仍全绿;MCP 只做「装了就有」,卸载即消失。
M4 的红线是**公开 API = 文档**:顶层 20 符号与 16 个模块 `__all__` 有快照守卫,
`docs/api` 由注解生成并逐字比对,漂移即红。

已知待补:云端真机冒烟(DeepSeek / Qwen / GLM / OpenAI / Anthropic / Gemini / 豆包 / 混元 /
MiniMax)需有 API key 的环境复跑,`docs/reasoning-matrix.md` 的待补表逐行记录了各自
「为什么值得单独跑」;本机已把 Ollama 与零密钥目标跑通。

v0.1.0 已于 2026-10-31 本地打 tag(未推送);剩余云端真机冒烟(需 API key 的 8 项)清单见执行看板。

## 文档

文档站用 mkdocs 构建,API 参考由模块 `__all__` 自动生成(与公开 API 快照同源):

```bash
uv sync --group docs
uv run --no-sync mkdocs serve          # 本地预览 http://127.0.0.1:8000
uv run --no-sync mkdocs build --strict # CI 同款严格构建
uv run --no-sync python scripts/gen_api_docs.py --check  # API 参考漂移检查
```

## 示例

```bash
uv run python examples/quickstart.py           # 3 个工具的最小闭环(T1-9)
uv run python examples/guardrail_injection.py  # 不可信工具 + 提示注入护栏(T2-3)
uv run python examples/hitl_approval.py        # 审批挂起 → 裁决 → 恢复(T2-7);--deny 演示拒绝
uv run python examples/audit_whitelist.py      # 白名单 + 审计 + 预算收口(T2-2 / T2-4)
uv run python examples/prompt_cache.py         # 前缀稳定 vs 漂移:缓存省 59.4% vs 0%(T3-8)
uv run python examples/long_session.py         # 20 轮长会话:不压缩 5046 token → 压缩后 835(T3-7 / T3-11)
uv run python examples/fallback_failover.py    # 主备降级:5xx 自动切换 / invalid_request 直接上抛(T3-3)
uv run python examples/full_stack_demo.py      # MCP + workflow + OTel + JSONL 回放联合演示(T4-6)
```

三个完整场景示例(T5-2)默认走**录制回放**,零 API 零网络;`--mode live` 真机跑,
`--mode record` 重录夹具。各带一篇 README,可直接复用为脚手架:

```bash
uv run python examples/support_triage.py       # 客服工单:结构化输出 + 工具白名单
uv run python examples/deep_research.py        # 深度研究:子 agent 委托 + 长会话压缩
uv run python examples/data_qa.py              # 数据问答:只读查询 + HITL 审批
```

文档:[客服工单](examples/support_triage.md) / [深度研究](examples/deep_research.md) /
[数据问答](examples/data_qa.md)。

## 性能

框架开销在毫秒以下,真实模型延迟才是大头(本机 `qwen3:14b` 实测,2026-10-31):

| 场景 | 端到端 p50 | 框架开销 p50 |
|---|---|---|
| 单步 run(零延迟合成模型) | 0.044 ms | 0.039 ms |
| 工具步(1 次工具调用) | 0.315 ms | 0.301 ms |
| 回放客服工单(Hook + 2 工具 + 结构化输出) | 0.958 ms | — |
| 真机 run(`qwen3:14b`) | 18,334 ms | **1.41 ms**(< 0.01%) |

单次 run 的 `tracemalloc` 峰值 25.2 KB。口径与复现:

```bash
uv run python benchmarks/bench_run.py              # 零 API 零网络,CI 同款
uv run python benchmarks/bench_run.py --mode live   # 本机 Ollama 真机
```

方法与完整数字见 [性能基准](docs/benchmarks.md)。

## 开发

```bash
uv sync    # 一键装齐(Python >= 3.11;uv 自动管理虚拟环境与 Python 版本)
```

真机冒烟(有 key 就跑云端,没 key 只跑本机 Ollama;结果表能直接落 docs):

```bash
uv run python scripts/smoke_reasoning.py                      # thinking 矩阵(T3-9)
uv run python scripts/smoke_reasoning.py --write docs/reasoning-matrix.md
uv run python scripts/smoke_mcp.py                            # 社区 MCP server 端到端(filesystem / fetch,T4-1)
uv run python scripts/smoke_otel_jaeger.py                    # OTel → Jaeger 真机验收(T4-4)
uv run python evals/run_eval.py --mode replay                  # 评测:功能集 + 对抗集(零 API,T3-10)
```

## Server(apps 层)

`apps/mainspring-server` 是把内核暴露为 HTTP 服务的应用层(不随 core 发版):AG-UI 事件流(SSE)+ 会话 REST + 审批端点,协议冻结见 `docs/adr/ADR-016-agui-protocol.md`。

```bash
uv run uvicorn mainspring_server.app:app --port 8900   # 骨架 ASGI:healthz 活,其余 501 占位
```

装配态(注入 runner / agent / deps)由宿主脚本调 `create_app(...)` 构造后交 uvicorn;装配对象与后端全部经参数注入,server 自身零业务逻辑。

单机鉴权(本地回环默认可关):

```bash
MAINTSPRING_AUTH_TOKEN=your-token uv run uvicorn mainspring_server.app:app --port 8900
# 设置即启用 Bearer:协议面(/runs、/sessions)要求 Authorization: Bearer <token>,
# 缺失或不符 401;/healthz、OpenAPI 文档与静态 UI 放行,浏览器端在页面顶部输入令牌即可
```

令牌只经环境变量进进程,仓库零硬编码(守卫用例扫描);CORS 仅开发模式由装配显式注入(`create_app(cors_origins=["http://localhost:5173"])`),生产不默认放开。

跨会话长期记忆(T12-5,可选,需安装 `mainspring-memory` 外挂):

```bash
uv run python -m mainspring_server --port 8900 --memory-db mainspring-memory.db
# remember 工具进工具表(受审批/管控),召回片段注入 system 常量区;
# 注入发生在请求视图组装期,Session 原文不落记忆内容(快照零污染)
```

## 应用交付与版本策略(T13-2)

- **外挂发 PyPI**:core + 全部 extras 随 `v*` tag 走 Release workflow(可信发布
  OIDC,不存 PyPI token);构建用显式包清单,应用不进渠道。
- **应用按制品交付,不发 PyPI**:`mainspring-server`(Python wheel)/ `apps/web`
  (npm 静态产物)/ `apps/desktop`(Tauri 产物,需 Rust 工具链)。一键脚本:
  `bash scripts/build_apps.sh`(尾部自动做发布物密钥扫描,缺工具链环节如实跳过)。
- **版本解耦**:应用各自 0.x 自增,协议面(ADR-016)跨包冻结——内核协议破坏性
  变更才要求应用同步升版。发布不自动 push,tag 由人工推(纪律不变)。
- **API key 管理**:模型 / 云服务密钥只经环境变量注入(`mainspring.yaml` 用
  `${VAR}` 插值),仓库与发布物零硬编码;`scripts/scan_release_secrets.py` 对
  发布物做密钥形状扫描兜底。

## License

MIT
