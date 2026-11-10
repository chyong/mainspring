"""mainspring-coding-tools:编码智能体工具外挂(M9,ADR-002 同款「能力走外挂」)。

core 提供「能不能跑 / 该不该跑」(Runner + Hook + Guardrail + HITL),本外挂提供
「拿什么干活」:一组可直接进 ``Agent.tools`` 的编码工具 + 一个可配置的安全总闸。
core 零改动,外挂可整体卸载;与既有 extras 同规格(workspace 成员 / import-linter
登记 / 显式装配),不新增第三方运行时依赖,工具实现全 stdlib。

模块归属(T10-1 定骨架,后续卡逐格填实现):

    files.py    读 / 写工具:read_file、write_file、edit_file(T10-2 / T10-3)
    search.py   只读检索:glob、grep(T10-2)
    shell.py    命令执行:bash,沙箱引擎经装配层注入(T10-4)
    coding.py   todo 任务清单工具 + 编码 Agent 装配工厂(T10-5 / T10-7)
    safety.py   SafetyPolicy:项目根白名单 / 危险命令表 / 审批默认值(T10-6)

三条设计不变量(先定死,后补必返工):

1. **工具结果一律结构化 payload**:路径、命中列表、unified diff、退出码、截断标志
   都是一等数据;文本只是投影。M11 前端的 diff / 卡片渲染直接消费它,禁止用裸
   print 文本约定当接口。``@tool`` 会把 dict / BaseModel 序列化成 JSON 文本回填,
   所以 payload 的形状就是跨进程协议,改格式必须联动前端评审。
2. **写 / 执行默认 require_approval**:不另起审批机制,直接经 core 的
   ``Hook.pre_tool_use`` 三态裁决 + Runner 的 pending 快照;读类默认放行,
   开关可经 yaml 配置。任何安全组件异常一律降级 deny(fail-closed)。
3. **沙箱 / 记忆等外挂不互 import**:import-linter 的 independence 契约禁止
   extras 之间产生依赖箭头,需要复用 M7~M8 沙箱资产时走**装配层注入**
   (同 core.config.backends 的间接装配口径),由 CLI / server 把引擎实例送进来。

用法示例(骨架期不产出符号,以下为 T10-7 之后的形态)::

    from mainspring import Agent
    from mainspring_coding_tools import build_coding_agent

    agent = build_coding_agent(model, tools=build_coding_tools(policy))
    # agent.instructions / system_sources / hooks 已按 policy 装配完毕
"""
