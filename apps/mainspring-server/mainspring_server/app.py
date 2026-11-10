"""ASGI 入口与五组路由(T11-1 骨架 → T11-3 起逐组替换)。

骨架期每个未实现端点**显式 501**,不返回假成功:前端联调时一眼能看出哪一组
还没接,而不是拿到一个空 200 后去猜数据为什么没来。后续卡逐组替换函数体,
路由形状(路径 / 方法)在 ADR-016 里与前端协议一起冻结。

五组:

    healthz       GET  /healthz                      存活探针(T11-1 已实现)
    运行触发      POST /runs                         发起运行,返回 run_id(T11-3)
    SSE           GET  /runs/{run_id}/events         AG-UI 事件流(T11-3)
    会话          POST/GET/DELETE /sessions*         会话 CRUD(T11-4)
    审批          GET  /runs/{run_id}/pending        PendingCall + diff(T11-5)
                  POST /runs/{run_id}/approve|deny   裁决(T11-5)

**零业务逻辑**:本文件只做 HTTP 形状与状态;模型 / 工具 / 策略 / 后端一律由
装配层注入,core 与 extras 的公开符号是唯一入口(M10 立项红线)。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.responses import Response

from .streaming import AppState

__all__ = ["create_app"]

APP_NAME = "mainspring-server"
APP_VERSION = "0.1.0"

# 流终止事件:收到即结束 SSE(挂起 run 的流保持打开,等审批后续事件);
# 流生命周期绑定 run 终态,也让 ASGI 测试传输(缓冲式交付)可工作——
# 真实服务器(uvicorn)下语义一致:跑完即关,重连走 cursor 补发。
_TERMINAL_EVENTS = frozenset({"RUN_FINISHED", "RUN_ERROR"})

health_router = APIRouter(tags=["healthz"])
# /runs 全部路由(触发 / SSE / 审批)在同一个 router:三个 APIRouter 共享同一
# prefix 在 fastapi 1.x 懒挂载(_IncludedRouter)下有顺序依赖 404 的坑位,
# 收敛为单 router 消除,路由形状(ADR-016 冻结)不变
runs_router = APIRouter(prefix="/runs", tags=["runs"])
sessions_router = APIRouter(prefix="/sessions", tags=["sessions"])


class RunRequest(BaseModel):
    """运行触发请求:T11-3 单轮无会话,thread 语义随 T11-4 会话组演进。"""

    message: str = Field(min_length=1)


def _todo(card: str) -> JSONResponse:
    """统一的 501 占位:带卡号,便于联调时定位该找哪张卡。"""
    return JSONResponse(
        status_code=501,
        content={"detail": f"未实现:由 {card} 交付", "implemented": False},
    )


def _sse_frame(index: int, event: dict[str, Any]) -> str:
    """SSE 帧:id=缓冲索引(重连游标),event=AG-UI 类型,data=事件 JSON。"""
    data = json.dumps(event, ensure_ascii=False)
    return f"id: {index}\nevent: {event['type']}\ndata: {data}\n\n"


@health_router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "app": APP_NAME, "version": APP_VERSION}


@runs_router.post("")
async def create_run(request: RunRequest, http: Request) -> JSONResponse:
    ms = http.app.state.ms
    if ms.runner is None:
        return _todo("T11-3")
    deps = ms.deps_factory() if ms.deps_factory is not None else None
    try:
        channel = await ms.registry.spawn(ms.runner, ms.agent, request.message, deps=deps)
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="运行未在超时内产出首事件") from exc
    return JSONResponse(
        status_code=202,
        content={"run_id": channel.run_id, "events_url": f"/runs/{channel.run_id}/events"},
    )


@runs_router.get("/{run_id}/events", response_model=None)
async def stream_events(
    run_id: str, http: Request, cursor: int = Query(default=0, ge=0)
) -> Response:
    ms = http.app.state.ms
    if ms.runner is None:
        return _todo("T11-3")
    channel = ms.registry.get(run_id)
    if channel is None:
        raise HTTPException(status_code=404, detail=f"未知 run:{run_id}")
    if cursor > len(channel.buffer):
        raise HTTPException(
            status_code=409,
            detail=f"游标越界:cursor={cursor} > 已缓冲 {len(channel.buffer)}",
        )

    async def gen() -> AsyncIterator[str]:
        # 先订阅再重放:publish 的 append 先于 put 且同步段原子,重放
        # [cursor, start) 与队列消费无缝衔接,无重无丢(T11-3 游标用例口径)。
        # 流生命周期绑定 run 终态:RUN_FINISHED / RUN_ERROR 后流自然结束,
        # 挂起 run(pending)的流保持打开等审批后续事件;断线重连走 cursor 补发。
        start, queue = channel.subscribe()
        try:
            offset = cursor
            for item in channel.replay(cursor, start):
                yield _sse_frame(offset, item)
                offset += 1
            # 重放段已含终态(run 先于连接结束):不再等队列,流即收尾
            if channel.finished and len(channel.buffer) == start:
                return
            while True:
                index, event = await queue.get()
                if index < start:
                    continue
                yield _sse_frame(index, event)
                if event["type"] in _TERMINAL_EVENTS:
                    return
        finally:
            channel.unsubscribe(queue)  # 断开即停推;运行 task 不受影响

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@sessions_router.post("")
async def create_session() -> JSONResponse:
    return _todo("T11-4")


@sessions_router.get("")
async def list_sessions() -> JSONResponse:
    return _todo("T11-4")


@sessions_router.get("/{session_id}")
async def get_session(session_id: str) -> JSONResponse:
    del session_id
    return _todo("T11-4")


@sessions_router.delete("/{session_id}")
async def delete_session(session_id: str) -> JSONResponse:
    del session_id
    return _todo("T11-4")


@runs_router.get("/{run_id}/pending")
async def list_pending(run_id: str) -> JSONResponse:
    del run_id
    return _todo("T11-5")


@runs_router.post("/{run_id}/approve")
async def approve_call(run_id: str) -> JSONResponse:
    del run_id
    return _todo("T11-5")


@runs_router.post("/{run_id}/deny")
async def deny_call(run_id: str) -> JSONResponse:
    del run_id
    return _todo("T11-5")


def create_app(
    *, runner: Any | None = None, agent: Any | None = None, deps_factory: Any | None = None
) -> FastAPI:
    """构造 ASGI app;runner/agent/deps_factory 由装配层注入(None 保持骨架 501)。"""
    app = FastAPI(title=APP_NAME, version=APP_VERSION, docs_url="/docs")
    app.state.ms = AppState(runner=runner, agent=agent, deps_factory=deps_factory)
    for router in (health_router, runs_router, sessions_router):
        app.include_router(router)
    return app


app = create_app()
