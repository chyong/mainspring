"""Runner:agent 运行循环 + RunConfig + 终止条件。

规划内容(T1-6 落地;M1 红线:循环体冻结,新能力走注册与事件,不改循环):

    循环:组装(含 session 历史)→ spec → model.chat/stream → finish_reason 分支 → 工具管道回填
    RunConfig:max_turns / token_budget / wall_clock / no_progress_steps
    每步发 RunEvent;流式与非流式最终结果一致;工具异常转 is_error 回填,不炸 run
    预留工具执行前检查点位置:M1 的 HITL 挂起点(§2.6 RunCheckpoint),M0 不实现——
    挂起点位置必须在本卡写对,否则 M1 加 HITL 就要动循环,红线失守。
"""

# T0-3 第一层:公开符号显式声明(快照见 tests/test_public_api.py;骨架期为空,各卡落地时填入)
__all__: list[str] = []
