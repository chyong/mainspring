"""ASGI 入口与五组路由骨架(T11-1)。

骨架期的每个未实现端点都**显式 501**,不返回假成功:前端联调时一眼能看出哪一组
还没接,而不是拿到一个空 200 后去猜数据为什么没来。后续卡逐组替换函数体,
路由形状(路径 / 方法)在 T11-2 的 ADR-016 里与前端协议一起冻结。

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

from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse

__all__ = ["create_app"]

APP_NAME = "mainspring-server"
APP_VERSION = "0.1.0"

health_router = APIRouter(tags=["healthz"])
runs_router = APIRouter(prefix="/runs", tags=["runs"])
events_router = APIRouter(prefix="/runs", tags=["sse"])
sessions_router = APIRouter(prefix="/sessions", tags=["sessions"])
approvals_router = APIRouter(prefix="/runs", tags=["approvals"])


def _todo(card: str) -> JSONResponse:
    """统一的 501 占位:带卡号,便于联调时定位该找哪张卡。"""
    return JSONResponse(
        status_code=501,
        content={"detail": f"未实现:由 {card} 交付", "implemented": False},
    )


@health_router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "app": APP_NAME, "version": APP_VERSION}


@runs_router.post("")
async def create_run() -> JSONResponse:
    return _todo("T11-3")


@events_router.get("/{run_id}/events")
async def stream_events(run_id: str) -> JSONResponse:
    del run_id
    return _todo("T11-3")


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


@approvals_router.get("/{run_id}/pending")
async def list_pending(run_id: str) -> JSONResponse:
    del run_id
    return _todo("T11-5")


@approvals_router.post("/{run_id}/approve")
async def approve_call(run_id: str) -> JSONResponse:
    del run_id
    return _todo("T11-5")


@approvals_router.post("/{run_id}/deny")
async def deny_call(run_id: str) -> JSONResponse:
    del run_id
    return _todo("T11-5")


def create_app() -> FastAPI:
    """构造 ASGI app;装配对象(由 T11-3 起注入)不在这里创建。"""
    app = FastAPI(title=APP_NAME, version=APP_VERSION, docs_url="/docs")
    for router in (
        health_router,
        runs_router,
        events_router,
        sessions_router,
        approvals_router,
    ):
        app.include_router(router)
    return app


app = create_app()
