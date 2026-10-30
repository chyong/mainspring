# 深度研究:子 agent 委托 + 长会话压缩(T5-2)

研究主管把「Agent 记忆方案」拆成三个子问题,每个交给独立的「资料研究员」agent
(`agent_as_tool` 委托),收齐后读一份超长内部文档,最后写简报。三个子问题的检索原文不断
堆进请求视图,超过窗口预算后触发压缩。

脚本:[deep_research.py](deep_research.py) · 夹具:[fixtures/deep_research.json](fixtures/deep_research.json)

## 运行

```bash
uv sync                                        # dev 组已收编 workflow 外挂
uv run python examples/deep_research.py        # 默认 replay:零 API
```

| 参数 | 说明 |
|---|---|
| `--mode replay` | 默认。回放夹具,CI 冒烟用 |
| `--mode live` | 本机 Ollama 真跑(`qwen3:14b`) |
| `--mode record` | 真跑并重录夹具 |

## 预期输出

```
== 委托调用 ==
  kb_search
  research
  kb_search
  research
  kb_search
  research
  read_doc
子 run: 4 个 · 归集用量: {'input_tokens': 4590, 'output_tokens': 3944, ...}

== 上下文压缩 ==
  step 2: 2323 → 2029 token · 摘要 1 条 · 截断工具结果 2 条

== 简报 ==
**Agent记忆方案简报** ...

finish_reason=stop
```

`research` 出现三次 = 三次**子 run**;`kb_search` 是子 agent 自己的工具调用,不出现在主管
的工具面里。压缩事件四个数字(before/after/summarized/truncated)是审计底座:没有它们,
「为什么这一轮变傻」无法复盘。

## 代码走读

```python
researcher = Agent(
    name="researcher",
    instructions="对每个子问题调用一次 kb_search;把检索到的原文完整带回,不要摘要或改写。",
    model=model,
    tools=[kb_search],
    max_turns=4,
)

lead = Agent(
    name="research-lead",
    instructions="把每个子问题都交给 research 工具,不要自己回答;...",
    model=model,
    tools=[
        agent_as_tool(researcher, name="research", description="委托资料研究员查子问题"),
        read_doc,
    ],
    context_policy=ContextPolicy(
        compact_threshold=0.8,
        keep_recent_turns=1,
        tool_result_max_chars=600,
    ),
    max_turns=6,
)
```

两件事各落在哪:

- **子 agent**:`agent_as_tool` 把专家封装成工具。专家有独立的新鲜会话、只带自己的工具面,
  结论以普通工具结果回填主线;父子关系靠 `RunConfig.parent_run_id` 记录,用量归集到根。
- **长会话压缩**:`context_policy` 落在主管身上。超长工具结果先截断(保留头尾 + 取回句柄),
  仍超阈值才摘要旧轮次;压缩只作用于**请求视图**,会话原文一字不改。

```python
workflow = Workflow(name="deep-research", runner=runner)
workflow.add_agent(lead)
result = await workflow.run(PROMPT)
```

即使只有一个 agent,也用 workflow 跑:根 run 是虚拟节点,子 run 才能挂在同一个树下,用量
与追踪一起归集。

## 两个刻意的选择

1. **`WINDOW = 1200`**:真实模型窗口动辄 128k,不缩小就看不到压缩。上线时把 `PROFILE`
   的 `context_window` 换成实际窗口,`compact_threshold` 按成本 / 延迟目标调。
2. **`ReplayModel(fixture, strict=False)`**:压缩会为超长工具结果生成一个 run 内有效的
   随机句柄,句柄进入请求指纹;严格比对必然误报。回放仍按录制顺序返回同一批响应,行为
   可复现。

## 复用为脚手架

1. `kb_search` 换成语料 / 向量库检索;`read_doc` 换成你的长文档读取;
2. `researcher` 换成领域专家(法务 / 财务 / 运维),按需扩成多个不同专家;
3. 主管 `context_policy` 按线上窗口与成本目标调阈值——默认值是可用的起点,不是最优解。

## 重录夹具

```bash
ollama serve && ollama pull qwen3:14b
uv run python examples/deep_research.py --mode record
uv run python examples/deep_research.py
```

改了 `_KB` 文本、`WINDOW` 或 prompt 之后必须重录:这些都会改变请求视图,回放对不上。
