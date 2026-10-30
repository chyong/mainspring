# Reasoning 模型真机矩阵(T3-9)

结论先行:**框架侧的协议已在本机真机跑通(思考捕获 / 工具调用 / 流式聚合 / 视觉 base64),
云端 thinking 款因本机无 key 未跑**,逐行状态见下表——「跳过(无 key)」是如实标注,不是悄悄略过。
复跑一条命令:

```bash
uv run python scripts/smoke_reasoning.py                     # 有 key / 本机可用的目标全跑
uv run python scripts/smoke_reasoning.py --only ollama-qwen3  # 只跑单个目标
uv run python scripts/smoke_reasoning.py --write docs/reasoning-matrix.md
```

## 思考回传策略:默认不回传

`Message.thinking` 抓得到思考原文,但**默认不出站**。理由不是省钱,是协议现实:

| 厂商 | 入站是否接受 reasoning | 框架策略 |
|---|---|---|
| OpenAI 系(o 系 / DeepSeek reasoner) | 一般直接 400,或静默忽略 | 不回传(`replay_thinking=False`) |
| Anthropic | **工具链强制要求**回传带签名的思考块 | 恒回传,不受开关影响 |
| Gemini | **工具链强制要求**回传 `thoughtSignature` | 恒回传,不受开关影响 |
| 自建 vLLM 等需要思考透传的端点 | 接受 `reasoning_content` | `ModelSettings(replay_thinking=True)` 打开 |

这个开关只在「可选」的那一类方言上生效;Anthropic / Gemini 的回传是正确性前提,不是优化项,
开关管不着(`tests/test_reasoning.py` 有对应用例锁住这个区别)。

## token 收益

同一段带思考的助手回合(思考原文 44 字),回传与不回传的输入差:

- 单次约 40 token,占这段对话输入的三成以上;
- 5 步工具循环约 200 token——**每一步的请求都包含前面所有回合**,思考一旦回传,
  它会被后续每一步重复计费,循环越长越贵;
- 口径提醒:`count_messages` 只数 `text_content()`,不含 thinking。这正好对应「默认不回传」
  时真正发出去的字节;反过来说,`replay_thinking=True` 时预算是**低估**的(估算下界)。

## 本机实跑结果(2026-10-30)

环境:Windows / 26.6 GiB 可用内存 / 本机 Ollama;零 API key。

### 本机 Ollama · qwen3:14b

耗时 137.7s·零密钥

| 探针 | 结果 | 细节 |
|---|---|---|
| thinking(无工具) | 通过 | 思考 2675 字 · 答 笼子里共有10个头和28只脚，鸡和兔子的数量可以通过以下步骤求解：  1. ** |
| tool_call(非流式) | 通过 | add({"a":17,"b":25}) |
| tool_call(流式) | 通过 | add({"a":8,"b":9}) |

### 本机 Ollama · deepseek-r1:14b

耗时 6.3s·零密钥;无工具模板

| 探针 | 结果 | 细节 |
|---|---|---|
| thinking(无工具) | **失败** | ModelAPIError: 模型接口返回 HTTP 500:{"error":{"message":"model requires more system memory (32.0 GiB) than is available (26.6 |

### 本机 Ollama · qwen3.5:9b

耗时 45.9s·零密钥

| 探针 | 结果 | 细节 |
|---|---|---|
| thinking(无工具) | 通过 | 思考 3235 字 · 答 这是一个经典的“鸡兔同笼”问题，可以通过多种方法解决。以下是两种最常用的解法：  |
| tool_call(非流式) | 通过 | add({"a":17,"b":25}) |
| tool_call(流式) | 通过 | add({"a":8,"b":9}) |

### 本机 Ollama · minicpm-v

耗时 7.6s·零密钥

| 探针 | 结果 | 细节 |
|---|---|---|
| thinking(无工具) | 通过 | 思考 0 字 · 答 解:设 x为鸡的数量，y为兔子的数量。根据题意我们可以建立以下方程组:  x + |
| vision(base64) | 通过 | 0.4s · 红色 , 蓝色 |
| vision(url) | **失败** | ModelAPIError: 模型接口返回 HTTP 400:{"error":{"message":"image URLs are not currently supported, please use base64 encoded da |

### DeepSeek · deepseek-reasoner

耗时 0.0s

| 探针 | 结果 | 细节 |
|---|---|---|
| 全部探针 | 跳过 | 无 DEEPSEEK_API_KEY |

### Qwen · qwen-plus-latest(thinking)

耗时 0.0s

| 探针 | 结果 | 细节 |
|---|---|---|
| 全部探针 | 跳过 | 无 DASHSCOPE_API_KEY |

### GLM · glm-z1-air

耗时 0.0s

| 探针 | 结果 | 细节 |
|---|---|---|
| 全部探针 | 跳过 | 无 ZHIPUAI_API_KEY |

### OpenAI · o4-mini

耗时 0.0s

| 探针 | 结果 | 细节 |
|---|---|---|
| 全部探针 | 跳过 | 无 OPENAI_API_KEY |

### Anthropic · claude-sonnet-4-5

耗时 0.0s

| 探针 | 结果 | 细节 |
|---|---|---|
| 全部探针 | 跳过 | 无 ANTHROPIC_API_KEY |

### Gemini · gemini-2.5-flash

耗时 0.0s

| 探针 | 结果 | 细节 |
|---|---|---|
| 全部探针 | 跳过 | 无 GOOGLE_API_KEY |

### 三条值得单独记的真机发现

① **`deepseek-r1:14b` 在 Ollama 上没有工具模板**。带 `tools` 直接 400
`does not support tools`——「会思考」和「能调工具」是两件独立的事,`Target.tools=False`
把这类模型从工具探针里摘出去,只验思考通路。这也是能力标志的真实案例:Profile 里
`supports_tools` 写 True 就会撞 400。

② **`deepseek-r1:14b` 本机内存不够**。默认上下文(32768)下 Ollama 要 32.0 GiB,
本机只有 26.6 GiB,兼容端点直接 500(可重试 → 框架重试 3 次后如实报
「已尝试 3 次,停止重试」)。**换原生端点 + `num_ctx=2048` 能跑**,思考字段正常返回,
说明卡的是内存/上下文而不是框架;**Ollama 的 OpenAI 兼容端点不接受 `options`**
(`num_ctx` 传了也没用),`Provider.extra` 这个逃逸口在这里使不上劲——要压上下文只能改
`OLLAMA_CONTEXT_LENGTH` 或用 Modelfile,属环境侧配置。

③ **Ollama 兼容端点不支持图片 URL**。`ImagePart(url=...)` 得到明确 400
`image URLs are not currently supported, please use base64 encoded data instead`;
同一张图走 base64 正常答出「红色, 蓝色」。框架把这条映射成 `invalid_request`(不可重试、
不可降级)——换一家重试解决不了「端点不支持这个字段」,这正是错误分类表的意义。

### thinking 模型的 max_tokens 必须含思考

第一版探针给 1024 输出预算,`qwen3:14b` 与 `qwen3.5:9b` 都把预算全花在思考上,
可见回答为空。这不是模型不行,是预算没给够;矩阵因此单列「部分通过」一档
(调用跑通但可见回答为空),与「调用失败」分开,免得真机上把参数问题误判成框架问题。
给到 4096 后两者都正常出答案(思考 2675 / 3235 字)。

## 字段映射表:冻结进夹具(T3-12)

「各家思考字段叫什么」这件事,写进注释里叫备忘,写进夹具里才叫契约。
`tests/fixtures/reasoning/matrix.json` 每行 = 一条可执行断言:给定该厂商真实响应形状,
框架必须把思考文本落到 `Message.thinking`、把思考用量落到 `Usage.reasoning_tokens`,
并按 `inbound_replay` 决定是否回传。`tests/test_provider_matrix.py` 逐行喂响应验落点。

三类形态,一个落点(10 行覆盖):

| 形态 | 代表厂商 | 思考文本 | 思考用量 | 回传 |
|---|---|---|---|---|
| OpenAI 兼容 · `reasoning_content` | deepseek / qwen / glm / moonshot / volcengine / minimax / ollama | `choices[].message.reasoning_content` | `completion_tokens_details.reasoning_tokens` | 默认不回传 |
| OpenAI 兼容 · 仅用量 | openai(o 系) | 无原文,只有用量 | 同上 | 不回传 |
| 原生方言 · 块结构 | anthropic | `content[].type=thinking`(带 signature) | 无独立字段,含在 output | **恒回传** |
| 原生方言 · 标志位 | gemini | `parts[].thought=true` | `thoughtsTokenCount` | **恒回传** |

两条边界必须写清楚,否则这张表会被误用:

- 表冻结的是**字段映射**,不是厂商能力的终身承诺。厂商换字段名就得改表 + 重跑用例,
  这正是把它做成夹具的原因——不改就红,红得比散文早。
- 请求侧的**思考开关不是框架参数**。方舟 / GLM 走顶层 `thinking.type`,Qwen 走
  `enable_thinking`,统一由 `Provider.extra` 原样透传;框架不替厂商发明参数名,
  也就不用为每家加一个 `ModelSettings` 字段。

## 待补(云端 key 到位后)

| 目标 | 需要的环境变量 | 为什么值得单独跑 |
|---|---|---|
| DeepSeek · deepseek-reasoner | `DEEPSEEK_API_KEY` | 国内 thinking 主力,也是 `prompt_cache_hit_tokens` 的验证对象(T3-8) |
| Qwen · qwen-plus-latest | `DASHSCOPE_API_KEY` | thinking 开关与 `enable_thinking` 参数口径 |
| GLM · glm-z1-air | `ZHIPUAI_API_KEY` | 思考字段名与 OpenAI 系是否一致 |
| OpenAI · o4-mini | `OPENAI_API_KEY` | o 系 `reasoning_effort` 与「不接受入站 reasoning」的边界 |
| Anthropic · claude-sonnet-4-5 | `ANTHROPIC_API_KEY` | 视觉 URL / base64 双路径 + 思考签名强制回传 |
| Gemini · gemini-2.5-flash | `GOOGLE_API_KEY` | 视觉双路径 + `thoughtSignature` 回传 |
| 火山方舟 · doubao-seed-2-1-pro | `ARK_API_KEY` | 思考开关走 `thinking.type`(非 `reasoning_effort`);接入点 id 固定版本 |
| 腾讯混元 · hunyuan-turbos-latest | `HUNYUAN_API_KEY` | 思考款与非思考款同端点按模型名区分,能力标志必须按模型声明 |
| MiniMax · M2 | `MINIMAX_API_KEY` | 思考字段与 OpenAI 同名为 `reasoning_content` |
| 百川 · Baichuan4-Turbo | `BAICHUAN_API_KEY` | 保守声明:不提供独立思考开关 |
| 阶跃星辰 · step-3 | `STEPFUN_API_KEY` | 多模态款视觉能力按模型声明 |

后五家是 T3-12 新增的薄配置,脚本里已有目标行(无 key 时打「跳过」),
拿到了 key 直接 `--only ark-doubao` 这类前缀匹配即可单跑,不用改脚本。

「至少三家 thinking 模型工具调用 + 流式跑通」与「至少 2 家 vision 真机发图(url + base64)」
这两条,本机只各凑到一半(2 个 Qwen 系 thinking 模型 / 1 个 vision 模型),
剩下的一半必须等 key——这是环境约束,不是框架能力缺口,记在这里以免被当成已验收。
