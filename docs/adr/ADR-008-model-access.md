# ADR-008:模型接入 —— 嵌入式 adapter,否掉 LiteLLM 网关

- 状态:已接受(2026-10-29)
- 背景:模型接入有两条路:进程内直连的嵌入式 adapter,或经 LiteLLM 等统一网关代理。
- 决策:嵌入式 adapter 进程内直连;一份 OpenAI 兼容方言基类覆盖多数厂商(core 仅依赖 httpx)。否掉 LiteLLM 网关默认依赖:多一跳 +40ms/跳累加成尾延迟、自托管要养 Postgres/Redis、数据过第三方有合规风险。
- 后果:网关保留为一种 Provider 选项(base_url 指向网关即可),框架本身不依赖;本机 Ollama 走同一基类零成本接入。
