# ADR-002:长期记忆不进 core,以外挂交付

- 状态:已接受(2026-10-29;2026-11-04 修订)
- 背景:跨会话记忆是常见诉求,但检索、淘汰、治理复杂度高;core 目标是「能跑、能管、能换」。
- 决策:长期记忆不进 core。原稿「仅留 MemoryStore Protocol 占位(session 层旁)」系命名漂移——
  `core/session.py` 的 `MemoryStore` 实为进程内 SessionStore 实现,与长期记忆无关;core 不设
  记忆 Protocol 占位,记忆全量外挂化。
- 修订(2026-11-04):以独立外挂 `mainspring-memory` 交付(执行步骤见看板 M5):召回走现成
  `SkillSource` 装配点(`Agent.skills`,resolve 时检索注入 system 常量区),写入走显式
  `remember` 工具与调用方 API;core 零改动,外挂可整体移除。装配点与包装类名后于同日
  M6 正名(ADR-005 修订决议):召回装配点现为 `SystemFragmentSource`(`Agent.system_sources`),
  记忆包装类名现为 `MemoryRecall`——机制与领域分层,本 ADR 的「复用装配点、不新增 core
  Protocol」决策不变。
- 后果:core 零记忆负担;记忆注入对调用方全显式(声明 `MemoryRecall` 才生效);v2 若要自动
  抽取 / 向量检索 / 记忆治理,另立 ADR。
