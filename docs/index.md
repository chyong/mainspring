# mainspring

> 发条供力、擒纵控速——自主运转、精密受控的自研 Python Agent 框架。

core 只依赖 `pydantic + httpx`;模型接入靠 provider 方言层(OpenAI 兼容系一份基类 +
Anthropic / Gemini 原生方言);编排、MCP、会话后端、OTel 全部外挂化,可整体移除。

## 它解决什么

- **换模型不改代码**:同一个 `Agent`,换厂商只改 `mainspring.yaml` 的 `provider` / `model` 两行;
  能力差异(工具、视觉、并行、reasoning、结构化输出)由 `ModelProfile` 降级或明确报错,不撞厂商 500。
- **运行可控**:预算四件套(轮数 / token / 墙钟 / 无进展)、工具级权限白名单、输入输出护栏、
  HITL 审批挂起与恢复,全部是可勾选的声明位,不是散落在业务代码里的 if。
- **可观测、可回放**:每一步发 `RunEvent`(run / llm / tool / hook / guardrail / fallback),内置
  `ConsoleSink`,外挂 OTel 直接建 span 树;JSONL 可回放成同一串事件。
- **轻量**:core 依赖只有两项,外挂装不装都不影响核心;六个外挂之间互不 import,可逐个卸载。

## 30 秒看一眼

```python
from mainspring import Runner, tool
from mainspring.config import build_agent, build_runner, load_config_file

@tool
def add(a: int, b: int) -> int:
    """两数相加。"""
    return a + b

config = load_config_file("mainspring.yaml")
agent = build_agent(config, tools=[add])
result = build_runner(config).run_sync(agent, "用 add 算 2 + 3,然后回答。")
print(result.status, result.finish_reason, result.message.text_content())
```

## 文档地图

| 你想… | 去哪 |
|---|---|
| 5 分钟跑通第一个 agent | [快速开始](quickstart.md) |
| 理解框架的六个层次 | [概念指南:六层总览](concepts/index.md) |
| 写一个模型愿意正确调用的工具 | [专题:工具设计纪律](guides/tool-design.md) |
| 让人审批危险操作 | [专题:HITL 与审批](guides/hitl.md) |
| 主备模型 + 降级 | [专题:多模型切换与降级](guides/model-switching.md) |
| 查某个类 / 函数的类型签名 | [API 参考](api/index.md) |

## 仓库结构

```text
core/                  # 核心包(目录名 core,导入名 mainspring)
extras/                # 六个独立发版外挂:mcp / workflow / session-{sqlite,redis,postgres} / otel
mainspring.yaml        # 配置切换层:换模型 / 存储 / 预算只改此文件
docs/                  # 文档站(本页所在目录)
examples/              # 可直接运行的示例
```

## 当前状态

M-1 ~ M3 已完成:v0.1.0 发布前处于打磨阶段。详细进度见仓库内
`agent-framework-implementation-plan.md`,变更明细见 `CHANGELOG.md`。

质量门禁(每次提交必过):ruff / mypy strict(core)/ import-linter(3 契约)/
pytest + core 覆盖率 100%。CI 全程零网络、零外部 API 调用。
