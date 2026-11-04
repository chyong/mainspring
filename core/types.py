"""统一词汇表:全框架唯一的类型定义层,被复用最多的资产。

按 agent-framework-implementation-plan.md §2.1~§2.7 / §2.11 修订版落地(T1-1):

    TextPart / ImagePart / Part      多模态 Part discriminated union(v1 仅图像输入)
    Message                          schema_version + id + role + content + thinking
                                     + thinking_signature + tool_calls + tool 元数据三字段
    Usage                            五字段:input/output/cache_creation/cache_read/reasoning
    ModelResponse                    message + usage + finish_reason(模型级词表,映射见 §2.4)
    RunEvent                         schema_version + run_id + parent_run_id + step_id + seq + ts
    工具三件套                        ToolSpec / ToolCall / ToolResult(§2.7,六轮终审整组归本模块:
                                     ChatModel.chat 引 ToolSpec + 工具重试引 RetryPolicy,
                                     拆置 tool.py 会构成 model.py ↔ tool.py 环)
    HookVerdict                      allow / deny / require_approval 三态(§2.2)
    PendingCall                      call + reason,待审批调用持久化载体(§2.6,reason 随快照落库)
    RunSnapshot                      挂起/崩溃恢复快照(§2.6;RunCheckpoint Protocol 归 session.py)
    RunConfig                        运行配置(纯数据;RunSnapshot.config 引用,runner.py 重导出)
    RunResult                        run 出口:status 只区分挂起 vs 终态(§2.11)
    RunContext                       run_id / deps / usage / session_id / step_id
                                     (§2.11,六轮终审自 agent.py 迁入)

上下游:providers 方言层把各家响应折算成 ModelResponse / Usage;runner 消费 RunConfig /
RunSnapshot / RunEvent 产出 RunResult;session 层只做本模块类型的序列化落库。全部为
pydantic BaseModel,序列化与校验交给 pydantic,不另设 DTO 层。

注意:
- session 序列化落库后补字段即数据迁移,字段务必一次定对。
- 工具三件套整组归本模块(六轮终审);tool.py 只留 @tool / ToolRegistry / 执行管道。
- SystemFragmentSource(T7-1 正名,原 SkillSource)留 agent.py(与唯一消费方
  Agent.system_sources 同住更内聚,见 §2.10)。
- Message.id 赋值纪律:Runner 在消息进入落库路径前必须赋 id;id=None 照写不去重(见 §2.1 / §2.9)。
"""

from __future__ import annotations

import time
from datetime import timedelta
from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "RUN_FINISH_REASON_BY_MODEL",
    "DepsT",
    "HookVerdict",
    "ImagePart",
    "Message",
    "ModelFinishReason",
    "ModelResponse",
    "Part",
    "PendingCall",
    "RunConfig",
    "RunContext",
    "RunEvent",
    "RunEventType",
    "RunFinishReason",
    "RunResult",
    "RunSnapshot",
    "TextPart",
    "ToolCall",
    "ToolResult",
    "ToolSpec",
    "Usage",
    "model_to_run_finish_reason",
]

DepsT = TypeVar("DepsT")

# 模型级 finish_reason 词表(§2.1);运行级词表见下方 RunFinishReason(§2.4)
ModelFinishReason = Literal["stop", "tool_calls", "length", "content_filter"]
# 运行级 finish_reason 词表(§2.4):预算耗尽 / 无进展 / 护栏 / 取消各有独立终态;
# 异常走 run_failed,不占词表
RunFinishReason = Literal[
    "stop",
    "max_turns",
    "token_budget",
    "wall_clock",
    "no_progress",
    "guardrail",
    "cancelled",
]
RunEventType = Literal[
    "run_started",
    "llm_call",
    "llm_delta",
    "tool_call",
    "context_compact",
    "guardrail",
    "hook",
    "model_fallback",
    "approval_pending",
    "approval_resolved",
    "run_finished",
    "run_failed",
]


class TextPart(BaseModel):
    """文本分片。

    type 字面量是 Part discriminated union 的分流键:provider 回传与快照反序列化都按
    "text" / "image" 自动选类;新增 Part 类型只需声明同名字段并并入 Part 即可分流。
    """

    type: Literal["text"] = "text"
    text: str


class ImagePart(BaseModel):
    """图像分片(v1 仅图像输入;PDF / 音视频显式不做)。

    url 与 base64 二选一;data 给定时 media_type 必填(Anthropic base64 必带 media_type、
    OpenAI 需拼 data URL,缺失即 provider 序列化失败,见 §2.1 四轮复审补)。
    """

    type: Literal["image"] = "image"
    url: str | None = None  # http(s) 引用
    media_type: str | None = None  # image/png ...
    data: str | None = None  # base64,与 url 二选一

    @model_validator(mode="after")
    def _validate_source(self) -> ImagePart:
        if self.url is None and self.data is None:
            raise ValueError("ImagePart 必须提供 url 或 data 之一")
        if self.url is not None and self.data is not None:
            raise ValueError("ImagePart 的 url 与 data 互斥,只能二选一")
        if self.data is not None and not self.media_type:
            raise ValueError("ImagePart 提供 data 时必须给出 media_type")
        return self


Part = Annotated[TextPart | ImagePart, Field(discriminator="type")]


class ToolCall(BaseModel):
    """模型发起的一次工具调用。

    id 生成责任(§2.7 四轮复审补):兼容端点缺失 call id 时由 provider adapter 补生成,
    保证非空唯一——落 T1-4 边界测试。
    """

    id: str
    name: str
    arguments: str  # 原文 JSON;解析失败按校验错误回填教模型自愈


class ToolSpec(BaseModel):
    """对外暴露给模型的工具 JSON Schema 描述(§2.7)。

    归属 types.py(六轮终审):ChatModel.chat(model.py)签名引用本类型、tool.py 重试退避
    引用 RetryPolicy(model.py);若留 tool.py 则 model.py ↔ tool.py 互引成环。
    """

    name: str  # 全局唯一,同名注册冲突显式报错
    description: str
    parameters: dict[str, Any]  # JSON Schema,由类型注解自动生成
    timeout: float = 60.0  # 单工具墙钟:超时转 is_error,不拖死整个 run
    strict: bool = False  # OpenAI strict 模式:additionalProperties 收敛等清洗
    idempotent: bool = False  # 声明幂等才允许 ToolRetryError 触发重试(T1-5)


class ToolResult(BaseModel):
    """工具执行结果(§2.7)。

    统一分隔标记包裹 content(防注入第一道防线);is_error / untrusted / handle 元数据
    随 role="tool" Message 落库,跨 run 不丢(映射见 §2.7)。
    """

    call_id: str
    content: str  # 统一分隔标记包裹;v1 仅文本,多模态工具结果留后续
    is_error: bool = False
    untrusted: bool = False  # 来源不可信(网页/文件)标记,护栏与审计可读
    handle: str | None = None  # 截断场景的取回句柄(T3-7);v1 仅 run 内有效


class Message(BaseModel):
    """统一消息(§2.1)。

    thinking 与 content 拍平存储,Anthropic 交错块序不保留;provider 回传时一律按
    thinking → text → tool_calls 规范序重排。
    """

    schema_version: int = 1  # 落库词汇表版本:补字段 = 数据迁移,版本号先埋好
    id: str | None = None  # 消息级唯一标识(SessionStore 幂等去重);None 兼容内存态与手动构造
    role: Literal["system", "user", "assistant", "tool"]
    content: str | list[Part] = ""
    thinking: str | None = None  # 思考内容,默认不回传模型(T3-9)
    thinking_signature: str | None = (
        None  # Anthropic thinking+工具链后续轮原样回传;非 Anthropic 恒 None
    )
    tool_calls: list[ToolCall] = []
    tool_call_id: str | None = None
    # role="tool" 专用,ToolResult 元数据随消息落库、跨 run 不丢(映射见 §2.7)
    tool_is_error: bool = False
    tool_untrusted: bool = False  # 护栏(T2-3)跨 run 回放仍可读不可信标记
    tool_handle: str | None = None  # 截断取回句柄(T3-7);v1 仅 run 内有效

    def text_content(self) -> str:
        """取消息的纯文本部分(非文本 Part 略过),供 provider 与提示拼装使用。"""
        if isinstance(self.content, str):
            return self.content
        return "".join(part.text for part in self.content if isinstance(part, TextPart))


class Usage(BaseModel):
    """用量五字段(§2.1;T3-8 补口径契约)。

    **口径契约:`input_tokens` 只统计「未命中缓存」的输入。** 各家原生口径不一致:
    Anthropic 的 `input_tokens` 本来就排除 `cache_read` / `cache_creation`;而
    OpenAI 系 `prompt_tokens`、Gemini `promptTokenCount` 都把命中缓存的部分算在里面
    (DeepSeek 更直白,拆成 `prompt_cache_hit_tokens + prompt_cache_miss_tokens`)。
    含缓存的厂商在方言层先用 `from_prompt_total` 折减,再进本表——不折减有两个后果:
    `budget_tokens` 把同一批 token 计两遍(预算提前触发),`cache_hit_rate` 分母虚高
    (命中率偏低)。命中率要跨厂商可比,这条契约就得先定死。
    """

    input_tokens: int = 0  # 未命中缓存的输入
    output_tokens: int = 0
    cache_creation_tokens: int = 0  # Anthropic cache_creation_input_tokens
    cache_read_tokens: int = 0  # cache_read_input_tokens / cached_tokens / prompt_cache_hit_tokens
    reasoning_tokens: int = 0  # OpenAI reasoning_tokens 等

    @classmethod
    def from_prompt_total(
        cls,
        *,
        prompt_tokens: int,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        reasoning_tokens: int = 0,
    ) -> Usage:
        """按「prompt 总量含缓存命中」的厂商口径构造,内部折减出 input_tokens。

        负数与「命中数大于总量」的异常回传一律夹到合法区间:宁可少记缓存,也不让
        预算虚增——厂商回传脏数据时,错误的预算比错误的命中率更疼。
        """
        total = max(0, prompt_tokens)
        cache_read = min(max(0, cache_read_tokens), total)
        return cls(
            input_tokens=total - cache_read,
            output_tokens=max(0, output_tokens),
            cache_creation_tokens=max(0, cache_creation_tokens),
            cache_read_tokens=cache_read,
            reasoning_tokens=max(0, reasoning_tokens),
        )

    def merge(self, other: Usage) -> Usage:
        """累加另一次调用的用量,返回新实例(不修改自身)。"""
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_creation_tokens=self.cache_creation_tokens + other.cache_creation_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
        )

    @property
    def budget_tokens(self) -> int:
        """预算计入口径(§2.11 四轮复审定死):四项容量之和,reasoning_tokens 不另计。"""
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_creation_tokens
            + self.cache_read_tokens
        )

    @property
    def cache_hit_rate(self) -> float:
        """输入侧缓存命中率(0~1):命中 token / 输入总量(T3-8)。

        分母是「未命中 + 命中 + 写入」三者之和,即厂商口径下的完整输入;没有输入时
        返回 0.0 而不是抛错——空调用的命中率无意义,不该让统计路径炸掉。
        """
        total = self.input_tokens + self.cache_read_tokens + self.cache_creation_tokens
        if total <= 0:
            return 0.0
        return self.cache_read_tokens / total


class ModelResponse(BaseModel):
    """模型层单次调用结果(§2.1)。

    provider 方言层把各家响应折算成本类型,重试 / 降级之上的代码只认它。finish_reason
    是模型级词表;运行级终态一律经 model_to_run_finish_reason 映射,调用点不再各写判断。
    """

    message: Message
    usage: Usage
    finish_reason: ModelFinishReason
    # 本次调用实际尝试次数(T2-9 重试可见):provider 层重试后回填,Runner 写进 llm_call
    attempts: int = 1


class RunEvent(BaseModel):
    """运行层追踪事件(§2.4)。

    payload 最小契约见计划 §2.4;payload 保留 dict 以配合 schema_version 演进,
    但字段名定死。全局定序 = (step_id, seq),ts 仅作墙钟参考。
    """

    schema_version: int = 1
    run_id: str
    parent_run_id: str | None = None  # 子 agent 指向发起者,根 run 为 None
    step_id: int
    seq: int  # step 内单调递增序号:并发事件稳定排序
    type: RunEventType
    payload: dict[str, Any]
    ts: float = Field(default_factory=time.time)


class HookVerdict(BaseModel):
    """Hook 裁决三态(§2.2)。

    deny → 转 is_error=True 的 ToolResult 回填;require_approval → run 挂起(T2-7);
    Guardrail(T2-3)复用本类型但只用 allow / deny。
    """

    action: Literal["allow", "deny", "require_approval"]
    reason: str | None = None


class PendingCall(BaseModel):
    """待审批调用 = ToolCall + 挂起理由,reason 随快照落库(§2.6)。"""

    call: ToolCall
    reason: str | None = None


class RunConfig(BaseModel):
    """运行配置(§2.11;归 types.py,runner.py 重导出,防 session↔runner 循环 import)。

    纯预算参数,不持任何运行时对象引用,可整体随快照落库;yaml 侧由 config.RunSection
    装配而来,字段一一对应。
    """

    max_turns: int | None = None  # None = 未设置 → 解析为 Agent.max_turns;显式值覆盖之
    token_budget: int | None = None  # 总 token 预算(T2-4);计入口径见 Usage.budget_tokens
    wall_clock: timedelta | None = None  # 墙钟预算(T2-4)
    approval_ttl: timedelta | None = None  # 挂起审批 TTL(T2-7);None = 不限
    parent_run_id: str | None = None  # 父 run 标识(T4-2);RunEvent.parent_run_id 唯一注入通道
    no_progress_steps: int = 5  # 连续 N 步无进展则停(T2-4)


class RunSnapshot(BaseModel):
    """挂起 / 崩溃恢复快照(§2.6)。

    快照为全量 messages 拷贝;挂起 = 最后一步快照 + pending 集合;审批通过从快照重建循环。
    usage / step_id / no_progress 随快照承接原 run——恢复是续跑而非重开,预算不重置。
    """

    schema_version: int = 1
    agent_name: str  # resume 时校验一致,防错拿 Agent
    session_id: str | None = None  # run 所属会话:恢复后的 Session append 路由键
    messages: list[Message]
    step_id: int
    usage: Usage = Usage()
    pending: list[PendingCall] = []  # 待审批工具调用集合;reason 随集合持久化
    config: RunConfig  # 原 run 运行配置(resume 无 cfg 参数,权威在此)
    no_progress: list[str] = []  # 步级无进展指纹历史(T2-4);仅保留最近 no_progress_steps 条
    status: Literal["running", "pending", "finished", "failed", "cancelled"] = "running"
    saved_at: float = 0.0  # save_step 时 Runner 赋墙钟——挂起 TTL 判定通道


class RunResult(BaseModel):
    """run 出口(§2.11):status 只区分挂起 vs 终态,细分终态看 finish_reason。

    pending 态 final message 为 None、pending 为待审批只读视图(T2-7)。
    异常终态(run_failed)不返回 RunResult 而是向上抛。
    """

    run_id: str
    status: Literal["finished", "pending"] = "finished"
    message: Message | None = None
    usage: Usage = Usage()
    finish_reason: RunFinishReason | None = None
    pending: list[PendingCall] = []
    # 结构化输出(T3-4):Agent.output_type 已校验的实例;未声明或挂起时为 None。
    # 类型是任意 BaseModel 实例,故这里只能是 Any(词汇表不引 pydantic 模型基类)
    output: Any = None


class RunContext(BaseModel, Generic[DepsT]):
    """单次 run 的运行时上下文(§2.11,六轮终审自 agent.py 迁入)。

    deps 为用户身份 / 租户 / DB 连接 / 权限对象,只随本对象流经 hook、护栏与
    instructions / skill 回调,不进模型上下文、不随消息落库。arbitrary_types_allowed
    是必要开关:deps 为任意用户类型,pydantic 只透传不校验;DepsT 仅服务静态类型提示。
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    run_id: str
    deps: DepsT
    usage: Usage
    session_id: str | None = None
    step_id: int = 0


# 模型级 finish_reason → 运行级终态映射(§2.4 复审补)
#   stop → stop;tool_calls 非终态(循环内判定,不落 run_finished);
#   length → stop(截断事实靠 usage 回溯);
#   content_filter → guardrail;None(流式首帧常见)→ stop,聚合器以末帧 / 聚合结果为准。
RUN_FINISH_REASON_BY_MODEL: dict[ModelFinishReason | None, RunFinishReason] = {
    "stop": "stop",
    "tool_calls": "stop",
    "length": "stop",
    "content_filter": "guardrail",
    None: "stop",
}


def model_to_run_finish_reason(finish_reason: ModelFinishReason | None) -> RunFinishReason:
    """把模型级 finish_reason 映射为运行级终态(对照用例见 tests/test_types.py)。"""
    return RUN_FINISH_REASON_BY_MODEL[finish_reason]
