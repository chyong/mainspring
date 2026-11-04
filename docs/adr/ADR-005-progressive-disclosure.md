# ADR-005:渐进披露 / 知识注入 —— v1 预留接口、不实现加载

- 状态:已接受(2026-10-29;2026-11-04 修订决议,执行待看板 M6)
- 背景:Skills 式知识机制流行,但「元数据 → 正文 → 资源」三级渐进加载与命中匹配策略复杂。
- 决策:v1 预留 SkillSource 接口 + Agent.skills 字段 + Runner 装配点(system 常量区 = instructions + 命中片段,按声明序落尾部,见计划 §2.10);不实现任何加载逻辑。
- 修订决议(2026-11-04):M5 记忆外挂借道后暴露「命名窄于机制」——该协议的契约实为
  「run 开始时按上下文动态产出注入 system 常量区的片段源」(keep_system 永不压缩、空列表
  非错误、声明序拼接),与 skill 领域无关;叫 `SkillSource` 让记忆只能借名进场,读代码
  必生「记忆为什么是 skill」之惑。决议正名(机制与领域分层,执行见看板 M6 / T7-1~T7-3):
  `SkillSource` → `SystemFragmentSource`、`Agent.skills` → `Agent.system_sources`;
  `StaticSkill` 保留领域名(core 参照实现,它本来就是 skill,名实相符);外挂记忆包装
  `MemorySkill` → `MemoryRecall`——领域包装不带机制领域名,「Skill」后缀是借名残留,
  与协议正名一并摘除。不留旧名别名——v0.1.0 tag 本地未推送、无外部使用者,兼容层
  只会制造两套真相。
- 后果:SKILL.md 解析与三级加载留 mainspring-skills 外挂,接入零改 core(正名后它只是
  `SystemFragmentSource` 的又一个领域包装,接口面不变);公开 API 顶层符号数不变(20,
  `SkillSource` 出、`SystemFragmentSource` 进);发版时 core 0.1.0 → 0.2.0(破坏性改名)。
