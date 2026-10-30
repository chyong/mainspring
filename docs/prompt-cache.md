# 组装纪律:常量前置(T3-8)

Prompt cache 是这套框架里**唯一一个「代码全对但一分钱没省」**的优化项。它不靠 API 参数生效,只认一件事:**请求前缀是否逐字节一致**。框架能做的只有三件——打点、读数、把纪律写下来并用用例钉住。这份文档就是第三件。

## 各家的机制差异

| 厂商 | 机制 | 需要请求参数 | 命中数读自 |
|---|---|---|---|
| Anthropic | 显式断点(最多 4 个) | `cache_control: ephemeral` | `cache_creation_input_tokens` / `cache_read_input_tokens` |
| OpenAI | 前缀隐式缓存 | 无 | `prompt_tokens_details.cached_tokens` |
| DeepSeek | 硬盘前缀缓存 | 无 | `prompt_cache_hit_tokens`(配 `prompt_cache_miss_tokens`) |
| Qwen(DashScope) | 前缀隐式缓存 | 无 | `prompt_tokens_details.cached_tokens` |
| Gemini | 隐式缓存 | 无 | `cachedContentTokenCount` |

隐式缓存由服务端自动完成,框架不做任何事;Anthropic 需要断点,由 `supports_prompt_cache` + `cache_hint` 两个开关共同决定是否打:

- `ModelProfile.supports_prompt_cache=False` → 不打点(能力标志驱动降级,不靠运行时撞错);
- `ModelSettings.cache_hint=False` → 单次调用也不打点(临时比对不同 prompt 时可关)。

断点打在两段常量区的尾部:`system` 尾块 + `tools` 尾块。这是两段独立的常量区,各打一个断点才能各自命中;打在 messages 上是浪费——那是易变区,只会挤占断点额度。

## 用量口径统一

命中数要跨厂商可比,先得把分母统一。**`Usage.input_tokens` 只统计「未命中缓存」的输入。**

| 厂商 | 原生口径 | 进 Usage 前 |
|---|---|---|
| Anthropic | `input_tokens` 本就不含 cache_read / cache_creation | 不折减 |
| OpenAI 系 | `prompt_tokens` **含**命中部分 | `input = prompt_tokens - cached_tokens` |
| DeepSeek | `prompt_tokens = hit + miss` | `input = miss` |
| Gemini | `promptTokenCount` **含** `cachedContentTokenCount` | `input = prompt - cached` |

不统一的代价有两处:`budget_tokens` 会把同一批 token 计两遍(预算提前触发),`cache_hit_rate` 分母虚高(命中率偏低)。折减在方言层做(`Usage.from_prompt_total`),脏数据(命中数超过总量、负数)一律夹到合法区间——宁可少记缓存,也不让预算算错。

## 纪律:常量前置

一条不变量:**固定的内容在前,易变的内容在后。**

```
[ system(固定) ][ tools(固定) ] [ messages: 越早越稳定,越新越易变 ]
└───────── 可缓存前缀 ─────────┘ └──────── 每步都在长 ────────┘
```

框架已经守住的部分(`tests/test_cache.py` 钉住):

1. system 恒在 `messages[0]`,同一 run 内逐字节不变(`_build_system` 每次 run 只算一次);
2. tools 顺序 = 注册顺序,每步原样下发,不重排;
3. 会话只向后追加,后一步的消息列表以前一步为严格前缀。

需要使用者自己守的部分:

| 别这么写 | 后果 | 改成 |
|---|---|---|
| `instructions` 里拼时间戳 / run_id / 用户名 | 每次调用都是新前缀,命中率归零,且**不报任何错** | 易变内容挪到最新一条 user 消息里 |
| 每次 run 重建 tools 列表且顺序不稳定 | tools 段指纹变化,断点失效 | 工具注册顺序固定 |
| 按 A/B 需求临时拼不同 system | 命中率按 system 变体数摊薄 | 变体部分放消息尾部 |
| 期待压缩后还能命中 | 压缩重写了历史消息,前缀必然变一次 | 这是压缩的隐性成本,压缩后重新预热 |

`examples/prompt_cache.py` 把这条纪律量化了:同样 5 次调用、同样的 prompt,前缀稳定省 59.4%,前缀漂移省 0.0%。

## 怎么自检

```python
result = await Runner().run(agent, "问题")
result.usage.cache_read_tokens   # 命中 token 数
result.usage.cache_hit_rate      # 命中率(0~1),跨厂商可比
```

逐次调用看 `llm_call` 事件的 `payload["usage"]`。命中率为 0 时按这个顺序查:

1. Profile 有没有声明 `supports_prompt_cache`(Anthropic 不打点就永远不会命中);
2. 前缀里有没有掺进易变内容(最常见);
3. prompt 是不是太短——多数厂商有最小缓存长度(DeepSeek 以 64 token 为单位,Gemini 隐式缓存门槛约 6144 token);
4. 是不是刚压缩过 / 换过模型——缓存按模型隔离,换模型即冷启动。

## 成本算式

```
cost = 未命中输入 × 未命中单价 + 命中输入 × 命中单价 + 输出 × 输出单价
```

命中价通常是未命中价的 1/10(DeepSeek 官方口径),所以命中率每涨 10 个百分点,输入成本就降约 9%。价格随厂商调整频繁,框架不内置价格表——`Usage` 只负责把三栏 token 分清楚,定价交给使用方。
