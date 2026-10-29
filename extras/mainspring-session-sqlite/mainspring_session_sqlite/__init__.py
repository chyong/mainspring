"""mainspring-session-sqlite:SQLite 会话后端(实现由 T2-6 落地)。

实现 core 的 SessionStore + RunCheckpoint Protocol(§2.6 / §2.9):
kill 进程 → 重启 resume 同一 run,从最后快照继续;消息快照 + step_id + pending 三要素落库;
进程 SIGTERM 时 in-flight run 执行最后一次 save_step 后退出。
"""
