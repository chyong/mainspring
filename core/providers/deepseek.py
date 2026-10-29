"""DeepSeek 薄配置(OpenAI 兼容方言,实现由 T1-4 填充)。

仅 base_url 与默认模型差异;deepseek-reasoner 的 reasoning_content
→ Message.thinking / Usage.reasoning_tokens 映射进 T1-4 / T3-12 夹具。
"""
