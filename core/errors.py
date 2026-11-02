"""异常层级单点收口(§2.11 三轮 / 五轮复审;ADR-012)。

    ModelAPIError       模型层可重试 / 不可重试错误,调用方靠 .retryable 与 .error_type 区分
    AgentRunError       run 控制流错误(非法 approve/deny 调用、脚本耗尽等),不可重试
    ToolRetryError      工具层要求重试(仅幂等工具允许,退避复用 RetryPolicy,T1-5)
    SessionBusy         同一 session 并发 run(§2.9 控制流异常,不进可重试层级)
    UnsupportedCapability  Profile 缺能力时明确报错,不撞 500(T1-3)
    ConfigError          yaml 装载 / 装配错误,带来源、行号与字段路径(T1-11)

消费链路(T2-9):provider 把 HTTP 状态 / 异常映射成 ModelAPIError(error_type 取分类表
标签);RetryPolicy 只重试 retryable=True 且标签在其白名单内的错误;FallbackModel 只对
DEGRADABLE_ERROR_TYPES 内的标签换模型。表外标签 fail-closed:不重试、不降级,直接上抛。

MaxTurnsExceeded 已除名(五轮复审):max_turns 超限是 finish_reason="max_turns" 优雅终态。
"""

from __future__ import annotations

from typing import NamedTuple

__all__ = [
    "DEGRADABLE_ERROR_TYPES",
    "ERROR_CLASSIFICATION",
    "RETRYABLE_ERROR_TYPES",
    "AgentRunError",
    "ConfigError",
    "ErrorClass",
    "MainspringError",
    "ModelAPIError",
    "SessionBusy",
    "ToolRetryError",
    "UnsupportedCapability",
]


class ErrorClass(NamedTuple):
    """一个错误标签的两项处置:是否退避重试、是否值得换模型(T2-9 错误分类表)。"""

    retryable: bool
    degrade: bool
    description: str


# 错误分类表(T2-9):provider 按 HTTP 状态 / 异常类型映射到这里的标签,上层据此决定
# 「退避重试」还是「换一家模型重试」。两件事必须分开——对不重试的错误反复重试,
# 只是把 401 拖成 401 的第三次;对不值得换厂商的错误降级,也只是把同一个 400 换个地方再撞一次。
ERROR_CLASSIFICATION: dict[str, ErrorClass] = {
    "rate_limit": ErrorClass(True, True, "429 限流:退避重试,耗尽后换模型"),
    "server_error": ErrorClass(True, True, "5xx / 连接层错误:退避重试,耗尽后换模型"),
    "timeout": ErrorClass(True, True, "超时:退避重试,耗尽后换模型"),
    "auth_error": ErrorClass(False, True, "鉴权失败:重试无意义,换 key 或换厂商"),
    "invalid_response": ErrorClass(False, True, "响应不可解析:换一家可能就好了"),
    "unknown": ErrorClass(False, True, "未分类:不重试,但值得换厂商试一次"),
    "invalid_request": ErrorClass(False, False, "请求本身非法:换厂商也一样错,直接上抛"),
    "content_filter": ErrorClass(False, False, "内容被拦截:重试与降级都无意义"),
}

# 可重试标签:由分类表派生,勿手工增删——新增标签先改表,两个派生集合自动跟上。
# RetryPolicy.retry_on 的默认白名单即下面这三个标签(字面量另行维护);重试判定要求
# exc.retryable 且 error_type ∈ retry_on 两者同时成立,见 model.py。
RETRYABLE_ERROR_TYPES = frozenset(
    label for label, error_class in ERROR_CLASSIFICATION.items() if error_class.retryable
)

# 值得降级的标签(FallbackModel 的判据,T3-3 消费)
DEGRADABLE_ERROR_TYPES = frozenset(
    label for label, error_class in ERROR_CLASSIFICATION.items() if error_class.degrade
)


class MainspringError(Exception):
    """框架异常基类,便于调用方一次兜底。

    框架所有「可预期异常」的唯一根:except MainspringError 即可与真正的编程 bug
    (TypeError / KeyError 之类)划清边界——前者应处理或转终态,后者应直接崩。
    """


class ModelAPIError(MainspringError):
    """模型 API 调用错误。

    error_type 为稳定标签,取值见上方 ERROR_CLASSIFICATION;retryable 缺省按标签查表
    推导,provider 掌握更精确事实时可显式传参覆盖。
    provider / model / status_code 不参与任何判定,仅供日志、指标与降级归因读取。
    """

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        status_code: int | None = None,
        error_type: str = "unknown",
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.provider = provider
        self.model = model
        self.status_code = status_code
        self.error_type = error_type
        self.retryable = error_type in RETRYABLE_ERROR_TYPES if retryable is None else retryable


class AgentRunError(MainspringError):
    """run 层控制流错误(调用方 bug / 状态不合法),不可重试。"""


class ToolRetryError(MainspringError):
    """工具要求重试;仅声明幂等的工具允许触发(T1-5),退避复用 RetryPolicy。"""


class SessionBusy(MainspringError):
    """同一 session_id 已有活跃 run(挂起视作活跃,§2.9)。"""


class UnsupportedCapability(MainspringError):
    """ModelProfile 缺能力(T1-3):明确报错,不撞 provider 500。"""


class ConfigError(MainspringError):
    """yaml 装载 / 装配错误(T1-11):消息内含来源、行号与字段路径,便于定位。"""
