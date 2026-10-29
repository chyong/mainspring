"""Ollama 本机薄配置(OpenAI 兼容方言,实现由 T1-4 填充)。

base_url 默认 http://127.0.0.1:11434/v1(T0-5 本地验证环境),api_key 可为 None。
本机零成本冒烟:同一基类只改 base_url 接入本地模型、不配 key 跑通。
ModelProfile 对本地模型如实降级(function calling / JSON schema / reasoning 支持弱于云端)。
"""
