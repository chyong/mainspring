# 专题:多模型切换与降级

框架的定位之一:换模型不改业务代码。切换有两层——**配置级换厂商**与**运行时主备降级**。

## 1. 配置级:改 yaml 两行

```yaml
model:
  provider: deepseek
  model: deepseek-chat
```

```bash
export DEEPSEEK_API_KEY="sk-..."
uv run python examples/quickstart.py
```

各 provider 的默认端点、密钥环境变量与能力画像内置在 `PROVIDER_SPECS` 中:

| provider | 默认端点 | 密钥环境变量 | 上下文窗口 | 备注 |
|---|---|---|---|---|
| `openai` | `api.openai.com/v1` | `OPENAI_API_KEY` | 128k | 原生 json_schema,自动前缀缓存 |
| `deepseek` | `api.deepseek.com/v1` | `DEEPSEEK_API_KEY` | 64k | 自动上下文缓存 |
| `qwen` | `dashscope.aliyuncs.com/compatible-mode/v1` | `DASHSCOPE_API_KEY` | 32k | |
| `moonshot` | `api.moonshot.cn/v1` | `MOONSHOT_API_KEY` | 32k | |
| `glm` | `open.bigmodel.cn/api/paas/v4` | `ZHIPUAI_API_KEY` | 32k | |
| `ollama` | `127.0.0.1:11434/v1` | 无需密钥 | 8k | 本机模型,零 API 成本 |
| `volcengine`(豆包) | `ark.cn-beijing.volces.com/api/v3` | `ARK_API_KEY` | 256k | 视觉 / thinking |
| `hunyuan`(混元) | `api.hunyuan.cloud.tencent.com/v1` | `HUNYUAN_API_KEY` | 32k | |
| `minimax` | `api.minimaxi.com/v1` | `MINIMAX_API_KEY` | 200k | thinking |
| `baichuan` | `api.baichuan-ai.com/v1` | `BAICHUAN_API_KEY` | 32k | |
| `stepfun`(阶跃) | `api.stepfun.com/v1` | `STEPFUN_API_KEY` | 128k | 视觉 |
| `anthropic` | `api.anthropic.com` | `ANTHROPIC_API_KEY` | 200k | 原生方言,thinking 签名 |
| `gemini` | `generativelanguage.googleapis.com` | `GOOGLE_API_KEY` / `GEMINI_API_KEY` | 1M | 原生方言,原生 json_schema |

自建端点 / 网关用 `base_url` 覆盖;方言专有参数(`top_k` / `num_ctx` / Bedrock region)走
`Provider.extra`,不写进 `ModelSettings`。

### 窗口声明要按实测覆盖

表里的窗口是**厂商级保守估计**(`ollama` 一律 8k),逐模型差异用 `model.context_window` 覆盖:

```yaml
model:
  provider: ollama
  model: qwen3:14b
  context_window: 40960     # 实测:POST /api/chat 的 prompt_eval_count 上限
```

**必须与服务端实际窗口对齐**,两个方向都出事:

- 声明偏小(沿用 8k):压缩过早触发,单条工具结果被砍到 8k 字符,大文件永远读不完;
- 声明偏大:压缩不触发,而服务端按自己的 `num_ctx` 静默截断——实测 Ollama 超限时
  **保尾部、丢头部**,模型对着半截上下文照常作答且不报错,是最难排查的一种。

验证口径:给一条带标记的长 prompt,看响应里的 `prompt_eval_count` 是否等于真实长度;
小于真实长度就是被服务端截了。`context_window` 声明后,压缩阈值按
`context_window × compact_threshold` 计算。

## 2. 能力差异怎么处理

每个模型有 `ModelProfile`。框架在**发请求前**判定,而不是撞错后补救:

| 场景 | 行为 |
|---|---|
| 模型不支持工具,但 agent 带了工具 | 抛 `UnsupportedCapability`(硬需求) |
| 消息里有图片,模型不支持视觉 | 抛 `UnsupportedCapability`(硬需求) |
| 模型不支持并行工具 | 降级为串行,留 warning |
| 模型不支持 reasoning | 不发 reasoning 参数,留 warning |
| 模型不支持原生 json_schema | 自动改走 prompt + 校验重试,或工具折叠 |

**同一份业务代码在三方言(OpenAI 兼容 / Anthropic / Gemini)上工具参数与回答逐字一致**,
这是 M2 的验收口径。

## 3. 运行时主备降级

```python
from mainspring.model import ConcurrencyLimitedModel, FallbackModel

model = FallbackModel(
    ConcurrencyLimitedModel(primary, max_concurrency=8),
    ConcurrencyLimitedModel(backup, max_concurrency=4),
    cooldown=30.0,
)
agent = Agent(name="ops", instructions="...", model=model, tools=[...])
```

三条边界:

1. **只降值得降的错误**:`rate_limit` / `server_error` / `timeout` / `auth_error` /
   `invalid_response` / `unknown` 会降级;`invalid_request` / `content_filter` 原样上抛——
   换一家只是把同一个 400 拿去别处再撞一次;
2. **重试在降级之前**:内层 `RetryPolicy` 指数退避耗尽后才换模型;
3. **流式首字节前可降级,开始推流后失败上抛**(ADR-003):半截回答接半截回答会污染上下文。

冷却窗口:失败段冷却 `cooldown` 秒,窗口内跳过但记 `reason="cooldown"` 的降级记录;
全部段都在冷却时按序照试(fail-open)。每次降级发 `model_fallback` 事件
(`from_model` / `to_model` / `error_type`),顺序在 `llm_call` 之前。

本机演练(零 API key):

```bash
uv run python examples/fallback_failover.py
```

场景 A 主模型端口没人监听 → `server_error` → 自动切到本机 Ollama 正常回答;
场景 B 模型名不存在 → `invalid_request` → 直接上抛,备选零调用。

## 4. 真机冒烟

有云端 key 时跑完整矩阵;没有就只跑本机 Ollama,结果表能直接落文档:

```bash
uv run python scripts/smoke_reasoning.py
uv run python scripts/smoke_reasoning.py --write docs/reasoning-matrix.md
```

矩阵覆盖:思考(无工具)/ 非流式工具 / 流式工具 / 视觉双路径(url 与 base64),
逐行记录「跑过 / 部分通过 / 跳过(无 key)」,不把没跑过的写成通过。
结果与已知待补项见 [Reasoning 模型矩阵](../reasoning-matrix.md)。

## 5. 三个容易踩的坑

- **thinking 模型的 `max_output_tokens` 必须含思考预算**。给 1024 时 qwen3 一类模型会把预算
  全花在思考上,可见回答为空;给 4096 才能正常出答案。
- **思考内容默认不回传后续轮**(`replay_thinking=False`)。o 系 / deepseek-reasoner 不接受
  入站 reasoning;Anthropic / Gemini 例外——它们的工具链协议要求回传带签名的思考块,
  方言自动处理,开关管不到。
- **`localhost` 在部分 Windows 环境解析到 IPv6**,连本机 Ollama 会失败;连接串统一写
  `127.0.0.1`。
