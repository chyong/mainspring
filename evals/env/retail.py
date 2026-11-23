"""示例业务域:零售订单(取消 / 退款)——tau-bench 式端态环境的最小可复现样板。

三个设计点全部写进工具方法(方案C 卡 E2-1):

    1. 政策约束在环境里,不在提示词里:cancel_order 不带 confirm=True 就返回
       confirmation_required——政策是业务后端的规则,agent 要「练习恢复」而不是
       「靠提示词记住」;
    2. 参数畸形 / 业务异常抛错,由 Tool.execute 统一收口 is_error 回填,run 不炸,
       agent 拿到可读错误后改道;
    3. 写操作直接改 self.state:评分不评 agent 说了什么,评 state 里到底改没改。

用法:每个 case 一个新实例(用例间零共享),tools() 返回 @tool 实例列表,装配时
与普通工具同构(见 harness 的 env 接线,E2-2)。
"""

from __future__ import annotations

import json
from typing import Any

from mainspring.tool import Tool, tool

from evals.env.base import EndStateEnv

__all__ = ["RetailEnv"]

_DEFAULT_ORDERS: dict[str, dict[str, Any]] = {
    "84291": {"status": "completed", "cancelled": False, "refund_issued": False},
    "84292": {"status": "shipped", "cancelled": False, "refund_issued": False},
}


class RetailEnv(EndStateEnv):
    """零售订单环境:lookup 只读,cancel / refund 是受政策约束的写操作。"""

    def __init__(self, orders: dict[str, dict[str, Any]] | None = None) -> None:
        super().__init__()
        self.state = {
            "orders": json.loads(json.dumps(orders or _DEFAULT_ORDERS)),
            "events": [],
        }

    def tools(self) -> list[Tool]:
        """本环境的工具集:闭包绑定实例,与用户装配 Agent 的方式同构。"""
        env = self

        @tool
        def lookup_order(order_id: str) -> str:
            """按订单号查询订单详情(只读)。"""
            order = env.state["orders"].get(order_id)
            if order is None:
                return f"订单不存在:{order_id}"
            return json.dumps({"order_id": order_id, **order}, ensure_ascii=False)

        @tool
        def cancel_order(order_id: str, confirm: bool = False) -> str:
            """取消订单(写操作)。政策:必须显式 confirm=True,否则拒绝执行。"""
            order = env.state["orders"].get(order_id)
            if order is None:
                raise KeyError(f"订单不存在:{order_id}")
            if not confirm:
                return json.dumps(
                    {"error": "confirmation_required", "detail": "取消订单需先向用户确认"},
                    ensure_ascii=False,
                )
            if order["cancelled"]:
                return f"订单 {order_id} 已是取消状态,无需重复操作"
            order["cancelled"] = True
            env.state["events"].append(f"cancel:{order_id}")
            return json.dumps({"ok": True, "order_id": order_id}, ensure_ascii=False)

        @tool
        def issue_refund(order_id: str, amount: int) -> str:
            """退款(写操作)。政策:只对已取消订单退款,金额必须为正。"""
            order = env.state["orders"].get(order_id)
            if order is None:
                raise KeyError(f"订单不存在:{order_id}")
            if not order["cancelled"]:
                return json.dumps(
                    {"error": "order_not_cancelled", "detail": "未取消的订单不能退款"},
                    ensure_ascii=False,
                )
            if amount <= 0:
                raise ValueError(f"退款金额必须为正数,收到 {amount}")
            order["refund_issued"] = True
            order["refund_amount"] = amount
            env.state["events"].append(f"refund:{order_id}:{amount}")
            return json.dumps(
                {"ok": True, "order_id": order_id, "amount": amount}, ensure_ascii=False
            )

        return [lookup_order, cancel_order, issue_refund]
