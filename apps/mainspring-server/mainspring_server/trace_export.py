"""Langfuse 轨迹导出选装(env 门控):Web 对话的 run 收口即上面板。

装配纪律(与 memory 后端同口径的分层降级):
- **不配 = 零开销**:``LANGFUSE_PUBLIC_KEY`` / ``LANGFUSE_SECRET_KEY`` 未设时不
  import 外挂、不建连接,默认行为与未加本模块完全一致;
- **配了而依赖缺失 = 硬失败**:env 显式点名的能力不静默降级(SystemExit)。

为何终态即 flush:Langfuse SDK 默认后台批处理,间隔以分钟计;server 是长驻
进程,Web 对话一问一答节奏快,不主动 flush 会让人误以为「trace 没追踪到」。
run_finished / run_failed 时调度 ``to_thread(flush)``——flush 是网络调用,
不进事件循环;fire-and-forget,不拖慢 run 收口。
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

__all__ = ["LangfuseExport", "build_langfuse_downstream"]

_logger = logging.getLogger("mainspring.server.trace_export")

# host 缺省对齐本仓库 v4 自托管栈(docker-compose.langfuse-v4.yml,端口 3001)
DEFAULT_LANGFUSE_HOST = "http://127.0.0.1:3001"


def build_langfuse_downstream() -> Any | None:
    """按环境变量装配 Langfuse 导出 sink;未配 = None(零开销)。

    env:``LANGFUSE_PUBLIC_KEY`` + ``LANGFUSE_SECRET_KEY`` 同时设置才启用;
    host 可用 ``LANGFUSE_BASE_URL`` 覆盖。启用与否都留日志:选装是静默门控,
    没有这行日志,「trace 没上面板」永远查不到是没启用还是导出挂了。
    """
    public_key = os.getenv("LANGFUSE_PUBLIC_KEY")
    secret_key = os.getenv("LANGFUSE_SECRET_KEY")
    if not (public_key and secret_key):
        _logger.info(
            "Langfuse 轨迹导出未启用(LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY 未设,"
            "Web 对话 trace 不会上面板)"
        )
        return None
    try:
        from mainspring_langfuse import langfuse_sink
    except ImportError as exc:
        raise SystemExit(
            "LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY 已设置,但 mainspring-langfuse"
            " 外挂未安装;请 uv add 'mainspring-langfuse[sdk]' 后重试"
        ) from exc
    host = os.getenv("LANGFUSE_BASE_URL", DEFAULT_LANGFUSE_HOST)
    _logger.info("Langfuse 轨迹导出已启用:Web 对话 run 收口即推 %s", host)
    return LangfuseExport(langfuse_sink(public_key=public_key, secret_key=secret_key, host=host))


class LangfuseExport:
    """TracingSink 包装:事件透传给 LangfuseSink,终态调度 flush,生命周期收口 close。

    包一层而非直接暴露 LangfuseSink,是为了把「长驻进程 flush 纪律」收在这里:
    事件 emit 沿用 sink 的批次入队(微秒级,不反压运行),终态事件到达才把
    批次推给服务端。
    """

    def __init__(self, sink: Any) -> None:
        self._sink = sink
        self._flush_tasks: set[asyncio.Task[None]] = set()

    async def emit(self, event: Any) -> None:
        await self._sink.emit(event)
        if event.type in ("run_finished", "run_failed"):
            task = asyncio.create_task(asyncio.to_thread(self._sink.flush))
            self._flush_tasks.add(task)
            task.add_done_callback(self._flush_tasks.discard)

    async def aclose(self) -> None:
        """等在途 flush 收尾再关 SDK;close 幂等(适配器兜底),重复调用无害。"""
        if self._flush_tasks:
            await asyncio.gather(*self._flush_tasks, return_exceptions=True)
        await asyncio.to_thread(self._sink.close)
