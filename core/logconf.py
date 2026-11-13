"""运维日志(T21):RunEvent → Python logging 的单点桥接 + 命名空间配置。

背景:内核早有结构化事件(``llm_call`` / ``tool_call`` / ``hook`` / ``guardrail`` …),
但事件只流向 TracingSink(前端 SSE、ConsoleSink JSONL、OTel),从没进过 Python logging;
排查线上问题时后端几乎无日志可看。本模块补的是「运维日志面」,不碰事件面:

    configure_logging  只配 mainspring 命名空间,幂等,不抢 uvicorn 的 root 配置
    log_event          事件桥接单点:分级 + 字段白名单投影 + 截断
    run_prefix         非事件埋点(hook / 护栏 / 模型请求)的统一关联前缀

三条红线:

1. 不新增 ``RunEvent.type``(事件面 T1-7 已定稿),日志只做只读投影;
2. **只打结构化元数据**:prompt 正文 / 工具结果正文 / 工具参数 / 逐 token delta
   一律不进日志。payload 键按白名单放行,未知键 fail-closed 丢弃——将来有人把
   正文塞进事件也不会泄进日志;值再过一次 ``redact_payload`` 作双保险;
3. 库不擅自配 root 或加 handler:默认传播到宿主 root,由 server / 脚本显式调用
   ``configure_logging`` 才装自己的 handler(标准库纪律)。

热路径:``log_event`` 先判级别再格式化,``llm_delta`` 与级别不足时零字符串构造——
``_EventEmitter.emit`` 每个 token 都会过这里,不能让日志变成逐 token 的序列化开销。
"""

from __future__ import annotations

import logging
import sys
from typing import Any, TextIO

from .tracing import redact_payload
from .types import RunEvent

__all__ = ["configure_logging", "log_event", "run_prefix"]

_NAMESPACE = "mainspring"
_logger = logging.getLogger(f"{_NAMESPACE}.events")
_LOG_FORMAT = "%(asctime)s %(levelname)-5s %(name)s | %(message)s"
_MAX_VALUE_CHARS = 160
_MAX_LINE_CHARS = 600

# 允许进日志的 payload 键(精确匹配)。语义是「默认不打印」而非「列全敏感词」:
# 新增事件字段若不在此表,日志里看不到它的值——排查确需时显式加进来,review 可见。
# 测试 test_logging.py 会遍历 RunEventType 全部枚举并核对已知键,防止表漂移。
_SAFE_FIELDS = frozenset(
    {
        "agent_name",
        "model",
        "usage",
        "attempts",
        "finish_reason",
        "call_id",
        "name",
        "result",  # 特殊投影:只取 is_error / untrusted / content 长度,不打正文
        "hook_name",
        "verdict",
        "reason",
        "decision",
        "phase",
        "guardrail_name",
        "attempt",
        "strategy",
        "from_model",
        "to_model",
        "error_type",
        "exception_type",
        "message_redacted",
        "before_tokens",
        "after_tokens",
        "context_window",
        "threshold",
        "summarized_messages",
        "truncated_tool_results",
        "resumed",
    }
)

# 逐 token 事件:一次 run 成千上万条,进日志既刷屏又拖慢循环;trace 里已有完整序列。
_SKIPPED_TYPES = frozenset({"llm_delta"})
# 拦截 / 降级 / 待人介入:默认 INFO 下也必须显眼。
_WARNING_TYPES = frozenset({"model_fallback", "guardrail", "approval_pending"})


def run_prefix(run_id: str, step_id: int | None = None) -> str:
    """日志关联前缀:同一 run 的所有行可用 ``grep 'run=<id>'`` 串起来。"""
    if step_id is None:
        return f"[run={run_id}]"
    return f"[run={run_id} step={step_id}]"


def configure_logging(level: int | str = logging.INFO, *, stream: TextIO | None = None) -> None:
    """给 ``mainspring`` 命名空间装一个可 grep 的 handler;重复调用不叠加 handler。

    只动本命名空间:不调 ``basicConfig``、不改 root、不动 uvicorn 的 log_config;
    ``propagate=False`` 避免同一条记录再被宿主 root handler 打第二遍。库侧代码默认
    **不调用**本函数(交给 server 启动 / 脚本显式开启),因此未配置的宿主只会看到
    WARNING 以上,不会产生 INFO 噪音。
    """
    ns = logging.getLogger(_NAMESPACE)
    ns.setLevel(level)
    handler: logging.Handler | None = next(
        (h for h in ns.handlers if isinstance(h.formatter, _MainspringFormatter)), None
    )
    if handler is None:
        handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
        handler.setFormatter(_MainspringFormatter(_LOG_FORMAT))
        ns.addHandler(handler)
    elif stream is not None and isinstance(handler, logging.StreamHandler):
        handler.setStream(stream)
    ns.propagate = False


def log_event(event: RunEvent) -> None:
    """把一条 RunEvent 投影成单行运维日志;由 ``_EventEmitter.emit`` 单点调用。"""
    level = _level_for(event)
    if level is None or not _logger.isEnabledFor(level):
        return
    fields = _project_fields(event.payload)
    line = f"{run_prefix(event.run_id, event.step_id)} {event.type} seq={event.seq}"
    if fields:
        line = f"{line} {fields}"
    _logger.log(level, "%s", _clip(line, _MAX_LINE_CHARS))


class _MainspringFormatter(logging.Formatter):
    """标记类:用于识别本模块装过的 handler,使 configure_logging 幂等。"""


def _level_for(event: RunEvent) -> int | None:
    """None = 不打;ERROR/WARNING 抬级,让失败与拦截在默认 INFO 下也醒目。"""
    if event.type in _SKIPPED_TYPES:
        return None
    if event.type == "run_failed":
        return logging.ERROR
    if event.type in _WARNING_TYPES:
        return logging.WARNING
    if event.type == "hook" and event.payload.get("verdict") not in (None, "allow"):
        return logging.WARNING
    return logging.INFO


def _project_fields(payload: dict[str, Any]) -> str:
    """白名单投影:未知键丢弃,result 只报规模与状态,字符串一律单行截断。"""
    safe = redact_payload(payload)
    parts: list[str] = []
    for key, value in safe.items():
        if key not in _SAFE_FIELDS:
            continue
        if key == "result" and isinstance(value, dict):
            content = value.get("content")
            parts.append(
                "result=(is_error="
                f"{value.get('is_error', False)},untrusted={value.get('untrusted', False)},"
                f"content_len={len(str(content)) if content is not None else 0})"
            )
        else:
            parts.append(f"{key}={_clip(value)}")
    return " ".join(parts)


def _clip(value: object, limit: int = _MAX_VALUE_CHARS) -> str:
    """单行化 + 截断:日志行被换行打断就没法 grep,超长正文也没必要进日志。"""
    text = str(value).replace("\r", "\\r").replace("\n", "\\n")
    if len(text) > limit:
        return text[:limit] + "…"
    return text
