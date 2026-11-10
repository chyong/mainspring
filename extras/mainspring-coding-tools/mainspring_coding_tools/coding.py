"""todo 会话任务清单(T10-5)与编码 Agent 装配工厂(T10-7)。

**todo 是会话内任务态,不是跨会话用户态**——后者归 mainspring-memory。
清单经 ``RunContext.deps`` 流转(遵守 core 的 deps 不变量:不进模型上下文、
不随快照持久化到模型可见层),工具只做读写与状态迁移
(pending → in_progress → completed),非法迁移显式拒绝。清单变更发
``RunEvent`` 追踪事件供前端进度面板监听;事件面是 Literal 定稿的,
复用既有类型而不是新增事件种类。

**装配件两处复用**:``build_coding_agent(model, tools, policy)`` 是 CLI(T10-8)
与 server(T11-1 起)唯一的装配入口,一处装配两端复用:

- 编码 persona 系统提示词单独文件管理(产品资产,不是代码注释),经
  ``StaticSkill`` / ``SystemFragmentSource`` 注入 system 常量区,
  不改 ``Agent`` 本体,不碰 core;
- 工具使用规范(先读后改 / edit 优先于整体重写 / todo 驱动 / diff 自查)
  与提示词版本一起进快照测试,改动须过 TestModel 回放用例;
- 预算默认档位(max_turns / token_budget 建议值)在工厂内定,
  CLI 与 server 不各写一份。

用法示例(T10-7 之后)::

    from mainspring_coding_tools import build_coding_agent, build_coding_tools

    agent = build_coding_agent(model, tools=build_coding_tools(policy), policy=policy)
    result = await Runner().run(agent, "把 foo 重命名成 bar 并跑测试")
"""
