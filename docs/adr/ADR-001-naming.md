# ADR-001:框架命名定稿 mainspring

- 状态:已接受(2026-10-29)
- 复核触发:发版前(M4 之后、首次 publish 前)须重新核验 PyPI `mainspring` 与 GitHub `mainspring-agent` 是否仍可用;查重与核验均为 2026-10-29 时效证据,若期间被占则本决策链(PyPI 名 = 导入名 = 仓库名)整体重议,连带 core/ package-dir 映射、extras 派生名(mainspring-mcp / mainspring-otel / mainspring-session-*)与计划文档中 ADR-001 的引用点。
- 背景:框架需要唯一、可注册、可派生的名字;发行名(PyPI)、导入名(import)、仓库名须一致。
- 决策:定名 **mainspring**(主发条——发条供力、擒纵控速,合「自主运转、精密受控」立论);extras 自然派生 mainspring-mcp / mainspring-otel / mainspring-session-*。
- PyPI 查重(2026-10-29):mainspring 可用;agentkit / reins / jimu / jackdaw / loopkit / governor / otter / magpie / loopy / stirrup / bridle / flywheel / escapement / loom / spindle / crank / helm 共 17 个候选均已被占用。
- GitHub 核验(2026-10-29):mainspring-agent 组织名未占用(访问 404);检索未发现同名 Python LLM/Agent 框架(现有 mainspring 命中为 PRD 编排文档站与 npm 异生态包,非冲突)。
- 后果:PyPI 包名 = 导入名 = mainspring;仓库目录沿用 mainspring/,core 源码目录为 core/(setuptools package-dir 映射,见 ADR-012 与 T0-1 注意项)。
