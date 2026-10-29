"""Agent 声明与运行上下文。

规划内容(T1-6 落地):

    Agent        name / instructions(静态或按 context 动态生成)/ model / tools /
                 skills / output_type / guardrails / max_turns
    RunContext   deps(用户身份/租户/DB 连接等,不进模型上下文)+ usage(累计用量)+ session_id
    SkillSource 装配点:system 常量区 = instructions + 各 skill.resolve 命中片段
                 (按声明序,落在常量区尾部;ADR-005,§2.10)
"""
