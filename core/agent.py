"""Agent 声明与 SkillSource 装配点(RunContext 归 types.py,六轮终审防 agent↔hooks 环)。

规划内容(T1-6 落地):

    Agent        name / instructions(静态或按 context 动态生成)/ model / tools /
                 skills / output_type / guardrails / max_turns
    SkillSource 装配点:system 常量区 = instructions + 各 skill.resolve 命中片段
                 (按声明序,落在常量区尾部;ADR-005,§2.10)
"""

# T0-3 第一层:公开符号显式声明(快照见 tests/test_public_api.py;骨架期为空,各卡落地时填入)
__all__: list[str] = []
