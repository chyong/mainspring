# L2 模型方言:一份请求,十三种翻译

`core/model.py` 定义抽象 `ChatModel`;`core/providers/` 把同一份请求翻译成各厂商协议。
**上层业务代码永远只看到 `ChatModel`**,provider 类型零泄漏(T1-10 守卫测试)。

## 三种方言,覆盖十三家

| 方言 | provider 取值 | 说明 |
|---|---|---|
| OpenAI 兼容(共享 `_openai_compat.py` 基类) | `openai` / `deepseek` / `qwen` / `moonshot` / `glm` / `ollama` / `volcengine`(豆包) / `hunyuan`(混元) / `minimax` / `baichuan` / `stepfun`(阶跃) | 换厂商只改 `provider` + `model` |
| Anthropic 原生 | `anthropic` | thinking 签名、cache_control 自动打点 |
| Gemini 原生 | `gemini` | `thoughtSignature`、原生 JSON schema |

方言专有参数(top_k / num_ctx / Bedrock region)走 `Provider.extra`,**不进 `ModelSettings`**——
后者只收跨厂商公共分母。

## Profile 是能力降级的唯一依据

```python
ModelProfile(
    model="gpt-4o-mini",
    context_window=128_000,
    max_output_tokens=16_384,
    supports_tools=True,
    supports_parallel_tool_calls=True,
    supports_json="json_schema",       # "json_schema" / "json_object" / None
    supports_reasoning=False,
    supports_prompt_cache=True,
    supports_vision=True,
)
```

两条判定规则,在发请求前执行(不是撞错后补救):

- **硬需求缺失**(`supports_tools` 但 agent 带了工具、`supports_vision` 但消息里有图片)
  → 抛 `UnsupportedCapability`,明确告诉你「这个模型做不了这件事」;
- **软需求缺失**(并行工具 / reasoning)→ 降级为串行 / 不发 reasoning 参数,并留 warning。

结构化输出的三档策略也由这里分派:

| `supports_json` | 策略 |
|---|---|
| `"json_schema"` | 原生 `response_format` |
| `"json_object"` | prompt 注入 schema + 校验失败反馈重试 |
| `None` | 合成 `final_answer` 工具,从工具调用折叠出结果 |

## 包装器:组合优于继承

`FallbackModel` / `ConcurrencyLimitedModel` / `RecordingModel` / `StructuredOutputModel` 全是
包装器,可任意叠加,`profile` 与 `settings` 透传:

```python
from mainspring.model import ConcurrencyLimitedModel, FallbackModel

model = FallbackModel(
    ConcurrencyLimitedModel(primary, max_concurrency=8),
    ConcurrencyLimitedModel(backup, max_concurrency=4),
    cooldown=30.0,
)
```

- **重试在降级之前**:内层 `call_with_retry` 用尽退避后才轮到换模型;
- **只降可降的错误**:判据是 `DEGRADABLE_ERROR_TYPES`;`invalid_request` / `content_filter`
  原样上抛——换一家只是把同一个 400 拿去别处再撞一次;
- **冷却窗口**:失败段冷却 `cooldown` 秒,窗口内跳过但记一条 `reason="cooldown"` 的降级记录;
  全部段都在冷却时按序照试(fail-open);
- **流式**:首字节前失败可降级,开始推流后失败一律上抛(ADR-003)。

每次降级都会在 trace 里留下 `model_fallback` 事件(`from_model` / `to_model` / `error_type`),
顺序固定在 `llm_call` 之前。

## 换模型时要记得的三件事

1. `ModelSettings.max_output_tokens` 对 thinking 模型**必须包含思考预算**——给 1024 时
   qwen3 这类模型会把预算全花在思考上,可见回答为空;
2. 思考内容默认不回传后续轮(`replay_thinking=False`);Anthropic / Gemini 例外,它们的
   工具链协议要求回传带签名的思考块(由方言自动处理);
3. 云端端点通常需要 `api_key`,本机 Ollama 零 key;端点写 `127.0.0.1`,别写 `localhost`
   (部分 Windows 环境的 IPv6 解析会连不上)。

更多实操见[多模型切换与降级](../guides/model-switching.md)。
