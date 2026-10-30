# 专题:工具设计纪律

工具是 agent 与真实世界之间唯一的桥。模型只看到 **工具名 + 说明 + JSON Schema**,
看不到你的实现——所以「工具设计」本质上是在设计模型的决策界面。

## 1. 一个工具只做一件事

```python
# 好:动作单一,参数即语义
@tool
def query_order(order_id: str) -> str:
    """按订单号查询订单状态(只读)。"""

# 差:一个工具包办查询 / 退款 / 改地址,模型只能靠参数猜分支
@tool
def manage_order(action: str, order_id: str, amount: int = 0) -> str:
    ...
```

工具越少、越单一,模型选错的概率越低,权限白名单也越容易收窄。

## 2. 类型注解是 schema,别糊成 `str`

```python
# 好:模型知道 limit 是 1-50 的整数
@tool
def search_docs(query: str, limit: int = 10) -> str:
    ...

# 差:所有参数都是 str,校验只能靠运行时碰运气
@tool
def search_docs(query: str, limit: str = "10") -> str:
    ...
```

字段用 `Literal` / `Enum` / 带约束的类型时,模型拿到的 schema 会直接排除非法值。
严格模式(`strict=True`)额外收敛 `additionalProperties` 与 `required`,适合 OpenAI strict 端点。

## 3. docstring 写给模型看,不是写给同事看

```python
@tool
def refund(order_id: str, amount: int) -> str:
    """给指定订单退款(不可逆的资金动作)。

    仅在用户明确要求退款时调用;需先 query_order 确认订单存在且已支付。
    amount 单位是元,必须为正整数,不得超过订单实付金额。
    """
```

三件事必须写清:**什么时候该调用**、**前置条件**、**单位与取值范围**。这些信息会直接
进入模型的工具说明,比任何系统提示都更接近决策点。

## 4. 错误消息是给模型的修正提示

工具管道会把异常 / 校验失败转成 `is_error=True` 的结果回填给模型。因此错误消息要写成
「模型能照着改」的样子:

```python
# 好:告诉模型哪个字段错了、期望什么
"参数校验失败:limit 必须 ≥1 且 ≤50,收到 0;请调整后重试。"

# 差:把 Python traceback 原样丢回去
"ValueError: invalid literal for int() with base 10: 'ten'"
```

工具内部抛异常也一样——异常类型与消息都会进 `ToolResult.content`。不要在里面塞密钥、
内部 URL 或用户隐私。

## 5. 副作用工具要声明幂等性

```python
@tool(idempotent=True, retry=RetryPolicy(max_attempts=2))
def upsert_profile(user_id: str, data: dict) -> str:
    """写入用户资料(重复调用结果一致)。"""
```

- **默认不重试任何工具**:`@tool` 的 `retry` 只在 `idempotent=True` 时生效;
- 退款、转账、发消息这类不可逆动作**不要**声明幂等;需要人工确认时用
  `require_approval`(见 [HITL 与审批](hitl.md));
- 只读工具可以放心重试,但要考虑重复调用的成本(搜索、抓网页)。

## 6. 外部内容一律标记不可信

```python
@tool(untrusted=True)
def fetch_page(url: str) -> str:
    """抓取网页正文(内容来源不可信)。"""
```

`untrusted=True` 会随 `ToolResult` 与消息落库,输入 / 输出护栏和审计都能读到。
它不替你判断内容,但让「网页里的指令」与「用户的指令」在数据层可区分——
配合 `PromptInjectionGuardrail` 就能形成上游标记 + 出口闸门两道防线。

## 7. 结果要短、要可截断

- 工具结果会进入上下文,每一步都可能重发历史;**返回 30 页网页原文是最贵的反模式**;
- 超长结果由上下文管理器截断(头部 + 尾部 + 句柄),但截断会丢中段信息;
- 更好的做法是工具自己分页 / 摘要 / 返回结构化的少量字段,把「取全量」变成显式参数。

## 8. 权限白名单按前缀设计

`PermissionHook(["read_*", "search_docs"])` 或 `Agent.allowed_tools` 支持精确名与
`*` / `?` 通配符。命名上有意识地分族,白名单才好收:

```text
read_*        只读查询
write_*       有副作用
admin_*       高危
```

## 检查清单

- [ ] 一个工具一个动作,名字是动词短语
- [ ] 所有参数有类型注解,枚举 / 范围用类型表达
- [ ] docstring 写明何时调用、前置条件、单位
- [ ] 错误消息能让模型自行修正
- [ ] 有副作用的工具不声明幂等,该审批的走 `require_approval`
- [ ] 外部内容标 `untrusted=True`
- [ ] 结果长度可控,大结果提供分页参数
- [ ] 命名支持前缀白名单
