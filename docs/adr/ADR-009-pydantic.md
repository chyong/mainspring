# ADR-009:类型与校验 —— Pydantic,否掉零依赖 dataclass

- 状态:已接受(2026-10-29)
- 背景:types.py 词汇表需要校验、JSON Schema 生成与序列化;自写或引库各有成本。
- 决策:core 边界数据过 Pydantic;否掉零依赖 dataclass——schema 生成、参数校验、结构化输出重试若自写一遍,成本高于引入 Pydantic。
- 后果:types.py 全家桶(Part union / Message / Usage / RunEvent 等)获得校验与 JSON Schema 能力;依赖锁定 pydantic(T0-1 红线,core 仅 pydantic + httpx)。
