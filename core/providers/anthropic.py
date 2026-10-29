"""Anthropic 原生方言(SDK 懒加载,实现由 T3-1 落地,L 级硬骨头)。

要点:thinking blocks ↔ Message.thinking 双向转换;system 数组化与 cache_control 打点;
cache_creation / cache_read 用量四字段映射(§2.1);Bedrock / Vertex 双 Provider 同卡交付。
anthropic SDK 仅在本模块内懒加载,不进 core 依赖。
"""
