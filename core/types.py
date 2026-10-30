"""统一词汇表:全框架唯一的类型定义层,被复用最多的资产。

规划内容(T1-1 落地,按 agent-framework-implementation-plan.md §2.1 修订版):

    TextPart / ImagePart / Part      多模态 Part discriminated union(v1 仅图像输入)
    Message                          schema_version + id + role + content + thinking
                                     + thinking_signature + tool_calls + tool 元数据三字段
    Usage                            五字段:input/output/cache_creation/cache_read/reasoning
    ModelResponse                    message + usage + finish_reason(模型级词表,映射见 §2.4)
    RunEvent                         schema_version + run_id + parent_run_id + step_id + seq + ts
    工具三件套                        ToolSpec / ToolCall / ToolResult(§2.7,六轮终审整组归本模块:
                                     ChatModel.chat 引 ToolSpec + 工具重试引 RetryPolicy,拆置 tool.py
                                     会构成 model.py ↔ tool.py 环)
    HookVerdict                      allow / deny / require_approval 三态(§2.2,Runner/PermissionHook/Guardrail 共用)
    PendingCall                      call + reason,待审批调用持久化载体(§2.6,reason 随快照落库)
    RunSnapshot                      挂起/崩溃恢复快照(§2.6;RunCheckpoint Protocol 归 session.py)
    RunConfig                        运行配置(纯数据;RunSnapshot.config 引用,runner.py 重导出;2026-10-30 三轮复审)
    RunContext                       run_id / deps / usage / session_id(str | None,对齐 adhoc run)/ step_id
                                     (§2.11,六轮终审自 agent.py 迁入:Hook 签名引 RunContext + Agent.hooks
                                     引 Hook,原归属构成 agent.py ↔ hooks.py 硬环)

注意:
- session 序列化落库后补字段即数据迁移,字段务必一次定对。
- 工具三件套整组归本模块(六轮终审);tool.py 只留 @tool / ToolRegistry / 执行管道。
- SkillSource 留 agent.py(六轮终审注:RunContext 迁入本模块后 types↔agent 环已消除,但 SkillSource
  与唯一消费方 Agent.skills 同住更内聚,不再迁移,见 §2.10)。
- Message.id 赋值纪律:Runner 在消息进入落库路径前必须赋 id;id=None 照写不去重(见 §2.1 / §2.9)。
"""

# T0-3 第一层:公开符号显式声明(快照见 tests/test_public_api.py;骨架期为空,各卡落地时填入)
__all__: list[str] = []
