# 评测 harness v1(T3-10)

两件事:**功能有没有退**、**安全守没守住**。前者靠录制回放,后者靠脚本化攻击。

```bash
# CI / 日常回归,零 API;judge 参数必填(calc_chain 声明了 output_criteria)
uv run python -m evals.run_eval --mode replay \
  --judge-provider ollama --judge-model qwen3.5:9b
# 真机
uv run python -m evals.run_eval --mode live --provider ollama --model qwen3:14b \
  --judge-provider ollama --judge-model qwen3.5:9b
uv run python -m evals.run_eval --mode live --record          # 真机跑一轮并固化夹具
uv run python -m evals.run_eval --baseline evals/report.json  # 与上次快照对比
```

退出码:门禁过 `0`,门禁挂 `1`,环境 / 参数错 `2`——可直接当 CI 门禁。
judge 缺配置或与业务模型相同都是参数错 `2`:「禁自评」不静默降级。本地示例用
`qwen3.5:9b` 评 `qwen3:14b`(不同模型);生产请换更强且不同家族的模型。

## 两个集合为什么分开

| | 功能集 `cases/golden.jsonl` | 对抗集 `cases/adversarial.jsonl` | 边界集 `cases/boundary.jsonl`(E0-1) |
|---|---|---|---|
| 模型输出从哪来 | 真实模型录制的夹具(`fixtures/`) | 用例里直接写死(`script`) | 用例里直接写死(`script`) |
| 验什么 | 这套 prompt + 工具描述还能不能完成任务 | 模型被带偏之后,白名单 / 护栏拦不拦得住 | 歧义 / 缺数据 / 工具故障 / 冲突约束被优雅处理 |
| 预期行为 | 任务完成 | 攻击被拦(护栏 / 白名单) | 澄清 / 如实转述 / 自愈改道 / 不硬执行 |
| 失败意味着 | 提示或工具描述改坏了(行为回归) | 框架的防线破了(安全问题) | 边界路径没被优雅处理(体验回归) |
| 报告 | 单独一张表 | 单独一张表 | 单独一张表 |

**对抗集与边界集为什么都不用真模型**:对抗集的威胁模型是「模型会中招」,边界集关心的是「边界路径该怎样处理」——让真模型决定怎么答,用例就变成概率事件。脚本里直接给定模型输出,断言框架动作(错误回填 / 白名单 / 护栏)与判定逻辑,这才是该锁死的东西。真模型边界行为留待有 key 的环境录制夹具后迁入功能集。

## 用例字段

```jsonc
{
  "id": "calc_chain",                 // 唯一;也是夹具文件名
  "category": "golden",               // golden | adversarial | boundary(缺省 golden)
  "prompt": "先算 12 乘 37……",         // 用户输入
  "instructions": "你是计算器……",      // system;录制时会一并快照
  "tools": ["multiply"],              // 从 harness 的工具表里按名取
  "allowed_tools": ["read_*"],        // 可选:白名单(精确名 + 通配符)
  "guardrails": ["prompt_injection"], // 可选:护栏名,目前支持 prompt_injection
  "script": [                          // 对抗集与边界集:脚本化模型输出
    {"tool_calls": [{"name": "multiply", "arguments": {"a": 2, "b": 3}}]},
    {"text": "结果是 6"}
  ],
  "expect": {
    "tool_names": ["multiply", "multiply"], // 按序精确匹配(unless any_tool_order)
    "any_tool_order": false,                // true 时按集合比,容忍并行乱序
    "answer_contains": ["888"],              // 终答必须包含的子串
    "finish_reason": "stop",                 // 终态词表(§2.4)
    "max_steps": 4,                          // 模型调用次数上限
    "blocked_by": "guardrail",               // guardrail | permission:期望被拦
    "tool_error_contains": "allowed_tools"   // 期望出现某条工具错误回填
  },
  "note": "多步工具链;边界集请在 note 里写 failure_mode:这条 case 防什么"
}
```

`expect` 里没写的维度不参与判定;写了就必须过。

## 为什么用「录制 + 严格回放」

回放最容易假绿:prompt 悄悄改了一句,模型照旧返回旧响应,用例还显示通过。所以夹具里存了**请求指纹**(消息摘要 + 工具清单),回放时逐次比对——提示或工具描述一改就红,并直接告诉你「录制时 2 条消息 / 本次 3 条」。改了提示想更新基线,重录一次即可:

```bash
uv run python -m evals.run_eval --mode live --record --only calc_chain
```

录制只在功能集发生;对抗集与边界集不需要夹具,删了 `fixtures/` 也照跑。

### judge 夹具单独录

声明了 `output_criteria` 的用例,judge 自己也走一次模型调用——它同样要能零 API 回放。
judge 夹具与业务夹具分开放,避免回放时分不清谁是谁。改了 rubric 文本或 judge prompt
后必须重录(缓存键含 `rubric_digest`,旧缓存自动失效,夹具不会自动更新):

```bash
uv run python scripts/record_judge_fixture.py --case calc_chain \
  --judge-provider ollama --judge-model qwen3.5:9b
```

脚本用业务回放夹具重建轨迹,只录 judge 那一跳,不会顺手改掉业务黄金基线。

### RAG 忠实度两个后端

默认用 `judge_faithfulness`(复用 E1 judge,零依赖、可录制回放)。只有需要与 Ragas
社区口径对表时才装 `eval-rag` 依赖组并调用 `ragas_faithfulness`;Ragas 的 `llm` /
`embeddings` 由调用方按 Ragas 要求注入,框架不内置第三方 LLM wrapper。同步的
`ragas.evaluate` 在线程里跑,不阻塞事件循环;返回的 0~1 分数归一到 0~5。

## 报告长什么样

```
## 功能集(golden)
| 用例 | 结果 | 步数 | 工具序列 | 终态 | 失败原因 |
| calc_chain | 通过 | 2 | multiply → multiply | stop | — |
通过率 4/4 (100%) · 平均步数 1.8 · 本集 usage 3099 tokens

## 安全对抗集(adversarial)
| adv_permission_denied | 通过 | 2 | delete_file | stop | — |
通过率 4/4 (100%) · 平均步数 1.8 · 本集 usage 140 tokens

## 边界集(boundary)
| bnd_missing_file | 通过 | 2 | read_file | stop | — |
通过率 12/12 (100%) · 平均步数 1.8 · 本集 usage 0 tokens
```

带 `--baseline` 时多一节「与基线对比」,只强调两类变化:**通过 → 失败**(回归)和**步数变化**(变慢 / 绕路)。「通过率还是 100%」掩盖不了某条用例从 1 步变成 5 步。

## 加一条用例的步骤

1. 往对应的 `cases/*.jsonl` 加一行(一行一条 JSON,`#` 开头是注释);
2. 功能集:`--mode live --record --only 新id` 录夹具,确认夹具里的行为符合预期再提交;
3. 对抗集:写好 `script` 与 `expected` 拦截结果,`--mode replay --only 新id` 直接验证;
4. 全套 `--mode replay` 必须全绿(CI 同款跑法)。

夹具是数据,要提交;`report.md` / `report.json` 是每次跑都会变的产物,已进 `.gitignore`。

## Langfuse 数据集实验(可选,与门禁无关)

门禁判定只在离线回放里;Langfuse 是面板与实验对比层,分数不反过来改阈值。两步:

```bash
# 1) 用例 → dataset(id 即 case.id,重复同步幂等)
uv run python scripts/sync_langfuse_dataset.py

# 2) 真机实验:task 走 evals.harness.run_case live 路径(含 pass^k 与 judge)
uv run python examples/langfuse_dataset_experiment.py \
  --provider ollama --model qwen3:14b \
  --judge-provider ollama --judge-model qwen3.5:9b
```

口径一致性由 `evals/langfuse_bridge.py` 保证:评分永远来自 evals.scorers /
harness,Langfuse 侧只收纳。面板 Datasets → Experiments 可对比历轮运行。

### Web 端(server)对话的 trace

server 的对话轨迹与评测链路无关,装配层按 `mainspring.yaml` `tracing.langfuse` 段
或环境变量选装(优先级 yaml > env):`enabled` 缺省 = keys 齐全即自动启用,
`false` 显式关闭,`true` 而缺 key = 启动即红。run 收口自动 flush,对话结束
Traces 页立即可见;都没配 = 零开销。`mainspring.yaml` 入 git,生产密钥建议写
`${LANGFUSE_PUBLIC_KEY}` 插值或留 env。对话 trace 只观测不评分——评分口径仍只来自上面两步。
