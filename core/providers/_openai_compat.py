"""OpenAI 兼容方言基类:一份实现覆盖 10+ 厂商(整个框架模型层成败所系)。

规划内容(T1-4 落地,L 级硬骨头,动手前先写 10 行设计说明):

    非流式 + SSE 流式双路径;流式 tool_call 增量聚合(id / name / args 分片拼装)
    SSE 边界:异常帧、keepalive 注释行、usage 最终帧
    reasoning 字段映射表冻结为夹具:reasoning_content(DeepSeek / Qwen / GLM / Kimi / 豆包)
    与 OpenAI o 系 reasoning_tokens 双向映射 → Message.thinking / Usage.reasoning_tokens
    硬编码依赖仅 httpx(直连 /chat/completions),SDK 不进 core 依赖

薄配置同目录:openai / deepseek / qwen / moonshot / glm / ollama,只差 base_url 与 key。
"""
