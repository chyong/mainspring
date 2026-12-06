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

import asyncio
import hmac
import json
import logging
import os
from collections.abc import AsyncIterator, Sequence
from pathlib import Path, PurePosixPath
from typing import Annotated, Any

from fastapi import APIRouter, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from mainspring.errors import AgentRunError
from mainspring.logconf import run_prefix
from pydantic import BaseModel, Field
from starlette.responses import Response

from .parsing import parse_upload, split_segments
from .sessions import derive_title, visible_message_count
from .streaming import AppState

__all__ = ["AUTH_TOKEN_ENV", "create_app"]

_logger = logging.getLogger("mainspring.server.app")

APP_NAME = "mainspring-server"
APP_VERSION = "0.1.2"

# 单机令牌鉴权(T11-6)的环境变量名:令牌只经环境变量进进程,不进仓库;
# 本地回环默认可关(未设 = 无鉴权)
AUTH_TOKEN_ENV = "MAINSPRING_AUTH_TOKEN"

# 流终止事件:收到即结束 SSE(挂起 run 的流保持打开,等审批后续事件);
# 流生命周期绑定 run 终态,也让 ASGI 测试传输(缓冲式交付)可工作——
# 真实服务器(uvicorn)下语义一致:跑完即关,重连走 cursor 补发。
_TERMINAL_EVENTS = frozenset({"RUN_FINISHED", "RUN_ERROR"})

# 鉴权只拦「协议面」:存活探针 / OpenAPI 文档 / 静态资源与 SPA 入口必须可无令牌
# 加载,否则开鉴权后 index.html 也 401,Web 与桌面壳直接白屏(P0-1 修复)。
# 协议面前缀在此集中声明,新增 REST 组时同步追加即可。
_PROTECTED_PREFIXES = ("/runs", "/sessions", "/uploads")

# 上传单文件上限(T15-⑤):模型消费的是文本(上下文预算 120k tokens),
# 超大文件应让模型自己用 read_file 分段读,这里只兜「一次传爆」
MAX_UPLOAD_BYTES = 10 * 1024 * 1024


def _requires_token(method: str, path: str) -> bool:
    """该请求是否必须持 Bearer 令牌。

    只保护协议面(``/runs``、``/sessions``);其余路径(`/`、`/assets/*`、SPA
    深路径)交由静态面处理,不带令牌也放行。OPTIONS 预检放行——实际由
    CORSMiddleware 应答,鉴权中间件拦下会让浏览器 CORS 预检直接 401。
    """
    if method == "OPTIONS":
        return False
    return any(path == prefix or path.startswith(prefix + "/") for prefix in _PROTECTED_PREFIXES)


health_router = APIRouter(tags=["healthz"])
# /runs 全部路由(触发 / SSE / 审批)在同一个 router:三个 APIRouter 共享同一
# prefix 在 fastapi 1.x 懒挂载(_IncludedRouter)下有顺序依赖 404 的坑位,
# 收敛为单 router 消除,路由形状(ADR-016 冻结)不变
runs_router = APIRouter(prefix="/runs", tags=["runs"])
sessions_router = APIRouter(prefix="/sessions", tags=["sessions"])
uploads_router = APIRouter(prefix="/uploads", tags=["uploads"])


class RunRequest(BaseModel):
    """运行触发请求:session_id 可选,传入则历史贯通且 AG-UI threadId 绑定会话。

    web(T15-⑬ 联网开关):None = 服务器默认(带 web 工具);False = 路由到
    无 web 变体;True 在 --no-web 硬关时显式 422。开关只在注入编码工具时有效。
    """

    message: str = Field(min_length=1)
    session_id: str | None = None
    web: bool | None = None


class SessionRequest(BaseModel):
    """会话创建请求:session_id 可选(缺省生成),幂等——重复创建返回既有登记。"""

    session_id: str | None = Field(default=None, min_length=1)


class ApprovalDecision(BaseModel):
    """审批裁决请求:call_id 必填;reason 拒绝理由(deny 回填给模型,approve 可空)。"""

    call_id: str = Field(min_length=1)
    reason: str | None = None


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


def _render_pending(pending: Any, previewer: Any) -> dict[str, Any]:
    """PendingCall → HTTP 形状:内核字段原样透出,preview 交给注入的渲染器。

    previewer 是装配层注入的可调用(T10-3 preview_diff_payload 的适配位),
    server 自身不做任何 diff 计算——未注入时 preview 为 None。
    """
    return {
        "call_id": pending.call.id,
        "name": pending.call.name,
        "arguments": pending.call.arguments,
        "reason": pending.reason,
        "preview": previewer(pending.call) if previewer is not None else None,
    }


def _map_decision_error(exc: Any, run_id: str) -> HTTPException:
    """内核 AgentRunError → HTTP 状态:按异常文案分类,不做任何审批逻辑判断。

    内核文案(口径见 core/runner.py):「无快照」= run 不存在 → 404;
    「TTL 过期」= 审批窗已关(pending 已按 deny/ttl_expired 收口)→ 410;
    其余(call_id 不在 pending / 状态不对 / agent 不一致)→ 409。
    """
    text = str(exc)
    if "无快照" in text:
        return HTTPException(status_code=404, detail=f"未知 run:{run_id}(无审批快照)")
    if "TTL 过期" in text:
        return HTTPException(status_code=410, detail=text)
    return HTTPException(status_code=409, detail=text)


@health_router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "app": APP_NAME, "version": APP_VERSION}


def _sanitize_filename(raw: str) -> str:
    """上传文件名清洗(T15-⑤):剥路径成分只留 basename,拒绝空名与残留点段。

    客户端 filename 不可信:含 `/`、`\\`、`..` 的都按攻击样本处理。正反斜杠统一
    按 POSIX 分段后取末段;清洗后为空 / 拒收。落盘名再过重名递增,不覆盖既有文件。
    """
    cleaned = PurePosixPath(raw.replace("\\", "/")).name
    if not cleaned or cleaned in {".", ".."}:
        raise HTTPException(status_code=422, detail=f"非法文件名:{raw!r}")
    return cleaned


def _unique_name(directory: Path, name: str) -> str:
    """重名自动改名 a.txt → a-1.txt → a-2.txt(上传永不覆盖既有文件)。"""
    stem, suffix = Path(name).stem, Path(name).suffix
    candidate, counter = name, 1
    while (directory / candidate).exists():
        candidate = f"{stem}-{counter}{suffix}"
        counter += 1
    return candidate


@uploads_router.post("")
async def upload_files(http: Request, files: Annotated[list[UploadFile], File()]) -> JSONResponse:
    """上传文件落盘 workspace 并解析成模型可读文本(T15-⑤ / T22)。

    落盘目录是装配层注入的 uploads_dir(dev 入口 = `<root>/uploads`,与编码
    工具的 SafetyPolicy.root 同源),响应里的 `path` 是 `uploads/<name>` 相对
    路径——原始文件原样保留,人工核对 / 下载看它。

    解析在应用端完成(`parsing.py`),产出 `<name>.parsed.txt` UTF-8 副本并回
    `text_path`:纯文本按 UTF-8 / GB18030 探测转码(治 GBK 乱码),PDF / DOCX /
    XLSX 抽文本;不可解析的类型回 `readable=False` + `reason`,前端据此提示,
    不让模型读到乱码还以为是文件内容。core 与编码工具零改动。

    长文本预切段(T22 补丁2):超过单段预算(`SEGMENT_CHARS`)且段数在
    `MAX_PARTS` 内时,额外落盘 `<name>.parsed.partN.txt` 并回 `parts`——
    每段是一次 read_file 的完整内容,段头自描述行号范围与续读指令;前端把
    分段清单 + 「按序读完」写进附件消息头,治「模型读两段就下结论」。

    边界:单文件 ≤ MAX_UPLOAD_BYTES(超了 413,让用户拆分);文件名清洗 +
    重名递增,绝不覆盖既有文件;目录遍历在清洗层被剥掉;解析器异常收口成
    `readable=False`,不把整批上传打红。
    """
    ms = http.app.state.ms
    if ms.uploads_dir is None:
        return _todo("T15-⑤")
    saved: list[dict[str, Any]] = []
    for file in files:
        if file.size is not None and file.size > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"文件 {file.filename!r} 超过单文件上限({MAX_UPLOAD_BYTES} 字节)",
            )
        data = await file.read()
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"文件 {file.filename!r} 超过单文件上限({MAX_UPLOAD_BYTES} 字节)",
            )
        name = _sanitize_filename(file.filename or "")
        ms.uploads_dir.mkdir(parents=True, exist_ok=True)
        stored = _unique_name(ms.uploads_dir, name)
        (ms.uploads_dir / stored).write_bytes(data)
        parsed = parse_upload(stored, data)
        text_path: str | None = None
        parts: list[str] = []
        total_lines = 0
        if parsed.readable and parsed.text is not None:
            parsed_name = f"{stored}.parsed.txt"
            (ms.uploads_dir / parsed_name).write_text(parsed.text, encoding="utf-8", newline="\n")
            text_path = f"{ms.uploads_dir.name}/{parsed_name}"
            total_lines = parsed.text.count("\n") + 1
            # 预切段(T22 补丁2):仅当切成多段时落段文件,消息头给模型分段
            # 清单 + 按序读指令;单段 / 超 MAX_PARTS 退回原文直读或 grep 模式
            segments = split_segments(parsed.text)
            if segments is not None and len(segments) > 1:
                for segment in segments:
                    part_name = f"{stored}.parsed.part{segment.index}.txt"
                    (ms.uploads_dir / part_name).write_text(
                        segment.text, encoding="utf-8", newline="\n"
                    )
                    parts.append(f"{ms.uploads_dir.name}/{part_name}")
        saved.append(
            {
                "name": stored,
                "path": f"{ms.uploads_dir.name}/{stored}",
                "size": len(data),
                "kind": parsed.kind,
                "readable": parsed.readable,
                "encoding": parsed.encoding,
                "text_path": text_path,
                "chars": len(parsed.text) if parsed.text is not None else 0,
                "total_lines": total_lines,
                "parts": parts,
                "truncated": parsed.truncated,
                "reason": parsed.reason,
            }
        )
    return JSONResponse(status_code=201, content={"files": saved})


@runs_router.post("")
async def create_run(request: RunRequest, http: Request) -> JSONResponse:
    ms = http.app.state.ms
    if ms.runner is None:
        return _todo("T11-3")
    # 联网开关路由(T15-⑬):请求级 web 字段选装 agent 变体;冲突显式 422
    # (硬关开网 / 未注入变体关网),不静默忽略——静默会让人误以为开关生效了
    agent = ms.agent
    if request.web is True and ms.web_hard_disabled:
        raise HTTPException(status_code=422, detail="服务器已硬关联网(--no-web),无法开启")
    if request.web is False:
        agent = ms.no_web_agent
        if agent is None:
            raise HTTPException(
                status_code=422, detail="服务器未注入编码工具(--no-tools),联网开关不可用"
            )
    deps = (
        ms.deps_factory() if ms.deps_factory is not None else None
    )  # deps 不落库,每 run 显式重注入
    session = None
    if request.session_id is not None:
        if ms.session_index.get(request.session_id) is None:
            raise HTTPException(
                status_code=404, detail=f"未知会话:{request.session_id},请先 POST /sessions"
            )
        # 首轮用户问题定名:索引里 title 为空即视为第一轮,定名后永不改写(T17)
        await ms.session_index.set_title(request.session_id, derive_title(request.message))
        # 本轮会往 store 追加消息:消息数标脏,终态后第一次列表只重算这一个(T18)
        await ms.session_index.invalidate_meta(request.session_id)
        session = ms.runner.session(request.session_id)
        if session.is_active:
            # core 的 SessionBusy 在 run_started 之前抛出(无事件可认领),HTTP 层
            # 前置为显式 409:并发 run 同会话必须等待或换会话,不吞成 504
            raise HTTPException(
                status_code=409,
                detail=f"会话 {request.session_id} 已有活跃 run(含挂起)",
            )
    try:
        channel = await ms.registry.spawn(
            ms.runner,
            agent,
            request.message,
            deps=deps,
            session=session,
            cfg=ms.run_config,
        )
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="运行未在超时内产出首事件") from exc
    # T21:内核事件带 run_id 但不带 HTTP 侧上下文;补一条把 session / 联网开关与
    # run 关联起来,排查「这个 run 属于哪个会话、当时开没开网」不必翻请求日志。
    _logger.info(
        "%s HTTP 启动运行 session=%s web=%s",
        run_prefix(channel.run_id),
        request.session_id or "(单轮)",
        request.web,
    )
    return JSONResponse(
        status_code=202,
        content={
            "run_id": channel.run_id,
            "thread_id": channel.thread_id,
            "events_url": f"/runs/{channel.run_id}/events",
        },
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
async def create_session(request: SessionRequest, http: Request) -> JSONResponse:
    """创建(幂等登记)会话:内容容器在 store,登记在 apps 层索引。"""
    ms = http.app.state.ms
    if ms.runner is None:
        return _todo("T11-4")
    record = await ms.session_index.create(request.session_id)
    return JSONResponse(status_code=201, content=record)


@sessions_router.get("")
async def list_sessions(http: Request) -> Response:
    """列侧栏会话(创建序):展示元数据全部来自 apps 层索引,不再逐会话读 store。

    T18:旧实现为每个会话 ``load()`` 全量历史只为取 ``len()``,且每次刷新都重做——
    复杂度 O(总消息数),会话一多启动就卡;旧档标题回填还逐个全量写盘(O(N²))。
    现在只有「元数据待重算」(旧档 / 写路径标脏)与「仍活跃」的会话读一次 store,
    并发读 + 批量落盘一次;活跃会话读到的是瞬时值,不落盘、脏标记留到终态。
    """
    ms = http.app.state.ms
    if ms.runner is None:
        return _todo("T11-4")
    ids = ms.session_index.list_ids()
    active_ids = {sid for sid in ids if await _is_active(ms, sid)}
    stale = [sid for sid in ids if (ms.session_index.get(sid) or {}).get("message_count") is None]
    to_load = list(dict.fromkeys([*stale, *active_ids]))
    loaded: dict[str, list[Any]] = {}
    if to_load:
        histories = await asyncio.gather(*(ms.runner.session(sid).load() for sid in to_load))
        loaded = dict(zip(to_load, histories, strict=True))

    updates: dict[str, tuple[str, int | None]] = {}
    items = []
    for sid in ids:
        record = ms.session_index.get(sid) or {}
        title = str(record.get("title") or "")
        if sid in loaded:
            messages = loaded[sid]
            # 旧索引 / 迁移进来的老会话没有 title:按 store 首条 user 消息回填一次。
            # 派生不出标题(纯附件 / 空会话)也照常写回消息数,标记「已算过」,
            # 避免每次列表都重新全量读一遍这个会话。
            if not title:
                first_user = next(
                    (m.content for m in messages if m.role == "user" and m.content.strip()), ""
                )
                title = derive_title(first_user) or title
            # 「x 条」只数可见气泡:user + 有正文的 assistant;工具调用的中间
            # assistant 载体与 tool 结果不计(全量 len 会把 1 问 1 答 + 2 次工具
            # 往返显示成 6 条,用户视角虚高)。活跃会话仍是瞬时值,不落盘。
            count = visible_message_count(messages)
            # 活跃会话仍在写:只落标题,消息数保持 NULL,终态后第一次列表再定稿
            updates[sid] = (title, None if sid in active_ids else count)
        else:
            count = record.get("message_count") or 0
        items.append(
            {
                **record,
                "title": title,
                "message_count": count,
                "active": sid in active_ids,
            }
        )
    await ms.session_index.apply_meta(updates)
    return JSONResponse(content={"sessions": items, "count": len(items)})


async def _is_active(ms: Any, session_id: str) -> bool:
    """活跃态探测:store 实例的 Session.is_active 语义(挂起视作活跃)。"""
    from mainspring.session import Session

    return session_id in Session._ACTIVE  # 类级注册表即权威语义


@sessions_router.get("/{session_id}")
async def get_session(session_id: str, http: Request) -> JSONResponse:
    ms = http.app.state.ms
    if ms.runner is None:
        return _todo("T11-4")
    record = ms.session_index.get(session_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"未知会话:{session_id}")
    messages = await ms.runner.session(session_id).load()
    preview = [
        {"id": m.id, "role": m.role, "content": m.content[:200]}
        for m in messages[-5:]  # 尾部预览:最新对话上下文
    ]
    return JSONResponse(
        content={**record, "message_count": visible_message_count(messages), "messages": preview}
    )


@sessions_router.get("/{session_id}/history")
async def get_session_history(session_id: str, http: Request) -> JSONResponse:
    """会话历史快照(T12-4):只读重建数据源,前端经它全量还原工具卡片与 diff。

    「快照而非重放」红线:这里只把 store 里的持久化消息投影成结构化形状,
    不执行任何工具、不重算任何 diff(diff 在写操作发生时已随 payload 落库)。

    T19 增补 ``approvals``(additive):审批记录来自 apps 层日志而非 store
    (CUSTOM 事件只存在于进程内通道)。仍标 pending 的记录在读面用内核
    checkpoint 复核一次:run 已终态 / 快照已不在(如内存档重启)就投影成
    expired,避免恢复出「能点但必然 410」的假卡片。TTL 过期仍由内核在裁决时
    惰性收口(410 → 前端标 expired),这里不复刻 TTL 判定逻辑。
    """
    ms = http.app.state.ms
    if ms.runner is None:
        return _todo("T11-4")
    if ms.session_index.get(session_id) is None:
        raise HTTPException(status_code=404, detail=f"未知会话:{session_id}")
    messages = await ms.runner.session(session_id).load()
    checkpoint = getattr(ms.runner, "checkpoint", None)
    approvals: list[dict[str, Any]] = []
    for record in ms.approval_log.list_for_session(session_id):
        item = dict(record)
        if item["status"] == "pending" and checkpoint is not None:
            snapshot = await checkpoint.load_run(str(item["run_id"]))
            if snapshot is None or snapshot.status != "pending":
                # T21:「卡片为什么变灰」以前只能靠猜,这里是唯一的判定点。
                _logger.info(
                    "%s 审批记录复核后投影为 expired call_id=%s session=%s",
                    run_prefix(str(item["run_id"])),
                    item["call_id"],
                    session_id,
                )
                item["status"] = "expired"
                item["decision"] = "deny"
        approvals.append(item)
    return JSONResponse(
        content={
            "session_id": session_id,
            "approvals": approvals,
            "messages": [
                {
                    "id": m.id,
                    "role": m.role,
                    "content": m.content,
                    "tool_calls": [
                        {"id": c.id, "name": c.name, "arguments": c.arguments}
                        for c in (m.tool_calls or [])
                    ],
                    "tool_call_id": m.tool_call_id,
                    "tool_is_error": m.tool_is_error,
                }
                for m in messages
            ],
        }
    )


@sessions_router.delete("/{session_id}")
async def delete_session(session_id: str, http: Request) -> JSONResponse:
    ms = http.app.state.ms
    if ms.runner is None:
        return _todo("T11-4")
    removed = await ms.session_index.delete(session_id)
    if not removed:
        raise HTTPException(status_code=404, detail=f"未知会话:{session_id}")
    await ms.runner.session(session_id).delete()  # store 层对不存在静默
    await ms.approval_log.delete_session(session_id)  # 展示记录随会话一起清(T19)
    return JSONResponse(content={"deleted": session_id})


@runs_router.get("/{run_id}/pending")
async def list_pending(run_id: str, http: Request) -> JSONResponse:
    """列出挂起 run 的待审批调用:权威面是内核 checkpoint 快照,非进程内缓存。"""
    ms = http.app.state.ms
    if ms.runner is None:
        return _todo("T11-5")
    snapshot = await ms.runner.checkpoint.load_run(run_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"未知 run:{run_id}")
    if snapshot.status != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"run {run_id} 状态为 {snapshot.status},无待审批调用",
        )
    return JSONResponse(
        content={
            "run_id": run_id,
            "status": "pending",
            "calls": [_render_pending(p, ms.previewer) for p in snapshot.pending],
        }
    )


@runs_router.post("/{run_id}/approve")
async def approve_call(run_id: str, body: ApprovalDecision, http: Request) -> JSONResponse:
    """批准:纯转发 Runner.approve,审批逻辑(快照校验 / TTL / 执行回填)全在内核。"""
    return await _decide(run_id, body, http, "approve")


@runs_router.post("/{run_id}/deny")
async def deny_call(run_id: str, body: ApprovalDecision, http: Request) -> JSONResponse:
    """拒绝:纯转发 Runner.deny;reason 进 tool 消息,模型下一轮可见。"""
    return await _decide(run_id, body, http, "deny")


async def _decide(
    run_id: str, body: ApprovalDecision, http: Request, decision: str
) -> JSONResponse:
    """approve / deny 共用桥:deps 每 run 重注入(与 POST /runs 同一不变量)。"""
    ms = http.app.state.ms
    if ms.runner is None:
        return _todo("T11-5")
    deps = ms.deps_factory() if ms.deps_factory is not None else None
    method = ms.runner.approve if decision == "approve" else ms.runner.deny
    try:
        # streaming=True:恢复后的模型轮发 llm_delta,前端同一 SSE 流逐帧可见——
        # 与 spawn 的流式口径一致(内核默认 False,保持 CLI 等旧调用方行为不变)
        result = await method(
            run_id, body.call_id, ms.agent, deps=deps, reason=body.reason, streaming=True
        )
    except AgentRunError as exc:
        # TTL 等失败路径不补记:内核已把快照收口成 finished,GET /history 的
        # checkpoint 复核会把该记录投影成 expired(deny),与内核裁决一致。
        _logger.warning(
            "%s HTTP 审批裁决失败 decision=%s call_id=%s error=%s",
            run_prefix(run_id),
            decision,
            body.call_id,
            type(exc).__name__,
        )
        raise _map_decision_error(exc, run_id) from exc
    _logger.info(
        "%s HTTP 审批裁决完成 decision=%s call_id=%s",
        run_prefix(run_id),
        decision,
        body.call_id,
    )
    # 裁决结果以 REST 调用为准显式落盘(T19):进程重启后 registry 里没有该 run
    # 的 channel,approval_resolved 事件无处可挂;事件登记与这里是同一条
    # record_resolved 的幂等重复,先落的那条胜出。
    await ms.approval_log.record_resolved(run_id, body.call_id, decision, "")
    # 恢复执行同样会往会话追加消息:标脏消息数,终态后第一次列表重算(T18)。
    # channel.thread_id 在带会话的 run 上就是 session_id;重启后 channel 已不在,
    # 退回 checkpoint 快照里的 session_id(恢复态裁决也算这条写路径)。
    channel = ms.registry.get(run_id)
    session_id = channel.thread_id if channel is not None else None
    if session_id is None:
        snapshot = await ms.runner.checkpoint.load_run(run_id)
        session_id = snapshot.session_id if snapshot is not None else None
    if session_id is not None:
        await ms.session_index.invalidate_meta(session_id)
    # result None = 仍有 pending(快照已更新),剩余清单由 GET /pending 给出;
    # RunResult = 恢复执行后的出口:finished 或再次挂起(新一轮审批)都原样透出
    content: dict[str, Any] = {"run_id": run_id, "decision": decision, "status": result.status}
    if result.status == "pending":
        content["calls"] = [_render_pending(p, ms.previewer) for p in result.pending]
    else:
        content["finish_reason"] = result.finish_reason
        content["message"] = result.message.text_content() if result.message else None
    return JSONResponse(content=content)


def create_app(
    *,
    runner: Any | None = None,
    agent: Any | None = None,
    no_web_agent: Any | None = None,
    web_hard_disabled: bool = False,
    deps_factory: Any | None = None,
    session_index_path: Any | None = None,
    session_index_dsn: Any | None = None,
    previewer: Any | None = None,
    run_config: Any | None = None,
    uploads_dir: Any | None = None,
    auth_token: str | None = None,
    cors_origins: Sequence[str] | None = None,
    static_dir: Any | None = None,
    event_downstream: Sequence[Any] | None = None,
) -> FastAPI:
    """构造 ASGI app;装配对象由注入方提供(None 保持骨架 501)。

    runner.store 即会话内容存储(后端可经 yaml / backends 映射切换,server 不感知);
    session_index_path 是 apps 层会话索引的持久化文件(None = 纯内存,测试档);
    previewer 渲染审批预览(T10-3 结构化 diff 的注入位);run_config 为每次 run 的
    RunConfig(如 approval_ttl,注入 RunConfig 实例即可)。

    auth_token:单机 Bearer 令牌(T11-6)。显式参数优先;缺省读 AUTH_TOKEN_ENV;
    未设 / 空 = 关闭鉴权(本地回环默认态)。启用后仅协议面(`/runs`、`/sessions`)
    要求 ``Authorization: Bearer <token>``,缺失或不符一律 401(比较用
    hmac.compare_digest,不泄露时序);``/healthz``、OpenAPI 文档与静态资源 /
    SPA 入口放行,保证开鉴权后 Web UI 与桌面壳仍能加载。令牌经环境变量注入,
    仓库零硬编码。

    cors_origins:开发模式的 CORS 放行名单(如 ["http://localhost:5173"]);
    None = 不装 CORS 中间件,生产不默认放开。

    static_dir:web 构建产物目录(T13-1,可选)。注入后 server 自持 UI:
    桌面壳(Tauri)只需拉起 server 并开窗指向它,web 端零改动。挂载在最后
    (Mount "/"),API 路由优先匹配,静态面不遮蔽协议面。
    """
    app = FastAPI(title=APP_NAME, version=APP_VERSION, docs_url="/docs")
    app.state.ms = AppState(
        runner=runner,
        agent=agent,
        no_web_agent=no_web_agent,
        web_hard_disabled=web_hard_disabled,
        deps_factory=deps_factory,
        session_index_path=session_index_path,
        session_index_dsn=session_index_dsn,
        previewer=previewer,
        run_config=run_config,
        uploads_dir=uploads_dir,
        event_downstream=event_downstream,
    )
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(cors_origins),
            allow_methods=["*"],
            allow_headers=["*"],
        )
    token = auth_token if auth_token is not None else (os.getenv(AUTH_TOKEN_ENV) or None)
    if token:

        @app.middleware("http")
        async def bearer_guard(request: Request, call_next: Any) -> Any:
            # 协议面缺令牌或不符一律 401;静态面 / 文档 / 探针直接放行(P0-1)
            if not _requires_token(request.method, request.url.path) or hmac.compare_digest(
                request.headers.get("authorization", ""), f"Bearer {token}"
            ):
                return await call_next(request)
            return JSONResponse(status_code=401, content={"detail": "缺少或无效的 Bearer 令牌"})

    for router in (health_router, runs_router, sessions_router, uploads_router):
        app.include_router(router)
    if static_dir is not None:
        # 静态面挂最后:API 路由已注册在前,Mount "/" 只兜未匹配路径(html=True
        # 让 "/" 落 index.html)。目录不存在 = 装配错误,显式失败不静默。
        from fastapi.staticfiles import StaticFiles

        app.mount("/", StaticFiles(directory=static_dir, html=True), name="web")
    return app


app = create_app()
