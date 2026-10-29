"""统一词汇表:全框架唯一的类型定义层,被复用最多的资产。

规划内容(T1-1 落地,按 agent-framework-implementation-plan.md §2.1 修订版):

    TextPart / ImagePart / Part      多模态 Part discriminated union(v1 仅图像输入)
    Message                          role + content + thinking + tool_calls
    Usage                            五字段:input/output/cache_creation/cache_read/reasoning
    ModelResponse                    message + usage + finish_reason
    RunEvent                         schema_version + run_id + parent_run_id + step_id
    ToolCall / ToolResult / ToolSpec 工具三件套(§2.7)
    HookVerdict                      allow / deny / require_approval 三态(§2.2)
    SkillSource                      渐进披露知识源预留接口(ADR-005,§2.10)

注意:session 序列化落库后补字段即数据迁移,字段务必一次定对。
"""
