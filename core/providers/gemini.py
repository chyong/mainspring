"""Gemini 原生方言(SDK 懒加载,实现由 T3-2 落地,L 级硬骨头)。

要点:functionDeclarations 转换;JSON schema 兼容收缩清洗表(不支持特性逐条列出);
Vertex AI Provider 同卡交付。google-genai SDK 仅在本模块内懒加载,不进 core 依赖。
"""
