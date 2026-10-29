"""mainspring-otel:OTel 导出外挂(实现由 T4-4 落地)。

run / llm / tool / guardrail 事件映射为 span 树(run_id + step_id 关联,§2.4);
价格表(csv)+ 成本汇总;回放 CLI(按 run_id 重放事件流);
密钥与敏感字段默认不进 span / payload(redaction 默认开启)。
"""
