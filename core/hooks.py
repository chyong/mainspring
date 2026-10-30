"""Hook 管道:所有安全策略的唯一落点(HookVerdict 归 types.py;Guardrail 归 guardrails.py,
T2-3 新增文件,六轮终审)。

规划内容:

    T2-1  Hook Protocol(pre_tool_use / post_tool_use)+ 三态裁决(§2.2):
          deny → is_error ToolResult 回填,模型可改道重试;
          require_approval → run 挂起为 pending(T2-7);
          Hook 自身抛异常 → 按 deny 处理并记录事件,策略永不因 Hook 崩溃失效;
          post_tool_use 仅观察/审计,不裁决
    T2-2  内置权限白名单:Agent.allowed_tools + PermissionHook(精确名 + 通配符;
          2026-10-30 三轮复审更名,原 PermissionGuardrail——工具级权限走 Hook 管道,
          事件落 hook type,见 §2.4)
    T2-3  输入 / 输出 Guardrail 并行 fail-fast(与首步模型调用 asyncio.gather 并行)
"""

# T0-3 第一层:公开符号显式声明(快照见 tests/test_public_api.py;骨架期为空,各卡落地时填入)
__all__: list[str] = []
