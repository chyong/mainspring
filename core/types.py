"""统一词汇表:全框架唯一的类型定义层,被复用最多的资产。

规划内容(T1-1 落地,按 agent-framework-implementation-plan.md §2.1 修订版):

    TextPart / ImagePart / Part      多模态 Part discriminated union(v1 仅图像输入)
    Message                          schema_version + id + role + content + thinking
                                     + thinking_signature + tool_calls + tool 元数据三字段
    Usage                            五字段:input/output/cache_creation/cache_read/reasoning
    ModelResponse                    message + usage + finish_reason(模型级词表,映射见 §2.4)
    RunEvent                         schema_version + run_id + parent_run_id + step_id + seq + ts
    ToolCall                         §2.7 工具三件套之一,归属本模块(Message.tool_calls 引用,防循环 import)
    PendingCall                      call + reason,待审批调用持久化载体(§2.6,reason 随快照落库)
    HookVerdict                      allow / deny / require_approval 三态(§2.2)
    SkillSource                      渐进披露知识源预留接口(ADR-005,§2.10)

注意:
- session 序列化落库后补字段即数据迁移,字段务必一次定对。
- ToolSpec / ToolResult 归 tool.py(§2.7),不进本模块;本模块只收 ToolCall。
"""
