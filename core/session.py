"""会话与检查点:Session / SessionStore / RunCheckpoint。

规划内容:

    T1-7  Session 运行时句柄(session_id + SessionStore 引用)+
          SessionStore Protocol(load / append / delete,§2.9)+ MemoryStore;
          同一 session_id 并发 run 抛 SessionBusy(v1 单进程语义)
          source of truth:run 中以 RunSnapshot 为执行权威;run 结束/挂起时
          消息统一 append 回 Session,Session 历史是跨 run 的唯一权威
    T2-6  RunCheckpoint Protocol(§2.6;RunSnapshot 本体归 types.py)——断点续跑与 HITL 审批
          共用同一底座;SQLite 实现在 extras/mainspring-session-sqlite
"""

# T0-3 第一层:公开符号显式声明(快照见 tests/test_public_api.py;骨架期为空,各卡落地时填入)
__all__: list[str] = []
