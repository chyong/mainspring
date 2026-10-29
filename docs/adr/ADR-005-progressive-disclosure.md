# ADR-005:渐进披露 / 知识注入 —— v1 预留接口、不实现加载

- 状态:已接受(2026-10-29)
- 背景:Skills 式知识机制流行,但「元数据 → 正文 → 资源」三级渐进加载与命中匹配策略复杂。
- 决策:v1 预留 SkillSource 接口 + Agent.skills 字段 + Runner 装配点(system 常量区 = instructions + 命中片段,按声明序落尾部,见计划 §2.10);不实现任何加载逻辑。
- 后果:SKILL.md 解析与三级加载留 mainspring-skills 外挂,接入零改 core;公开 API 仅 +2 符号(SkillSource / StaticSkill),在 ≤20 预算内。
