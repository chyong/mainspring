"""结构化工具结果 payload 契约(M9 一等资产)。

工具函数返回 dict,core 的 ``Tool.execute`` 会把它 JSON 序列化后包裹进
``<tool_result>`` 回填模型;前端(T12-2)直接消费同一份 dict 渲染卡片 / diff,
**不自行计算、不解析裸文本**。因此 payload 的形状就是跨层协议:

- ``payload_version`` 冻结版本号:改字段必须联动前端评审(T10-3 注意条款),
  冻结期到 T12-2 之前;
- ``tool`` 是工具名,前端据此分派卡片类型;
- ``truncated`` 是统一截断标志:任何超上限的结果都必须置 True,
  不许静默丢数据(模型会把「只看到前 200 行」当成全文);
- ``text`` 是可读投影:CLI / 模型看到的人读形态,``lines`` / ``matches``
  等结构化字段才是前端的数据源。投影不做第二份事实源。

零依赖:只用 stdlib 与 typing,不引 pydantic BaseModel——payload 要能原样
json.dumps 进快照测试,也要能穿过 M7 沙箱的跨进程 JSON 帧。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, TypeVar

__all__ = ["PAYLOAD_VERSION", "base_payload", "truncated_slice"]

PAYLOAD_VERSION = 1
"""冻结版本;改 payload 形状 +1 并联动 T12-2 前端评审。"""

T = TypeVar("T")


def base_payload(tool: str, **fields: Any) -> dict[str, Any]:
    """构造带版本与工具名的 payload;``truncated`` 由各工具显式给出。"""
    return {"payload_version": PAYLOAD_VERSION, "tool": tool, **fields}


def truncated_slice(items: Sequence[T], limit: int) -> tuple[list[T], bool]:
    """按上限截取并给出截断标志;上限 <= 0 视为 1(不许「什么都不给还说没截断」)。"""
    cap = max(1, limit)
    return list(items[:cap]), len(items) > cap
