"""dev 装配入口:``python -m mainspring_server`` — 读 mainspring.yaml 装配并起服。

装配全部走 core.config 公开面(load_config_file → build_agent / build_runner),
server 自身零业务逻辑;模型 / 会话后端 / 预算只改 yaml(ADR-004)。

**通用智能体默认态(M15)**:编码工具集(读 / 写 / 搜索 / bash / todo)默认注入
——聊天框开箱即可布置编码与文件任务。带工具装配走 ``build_general_agent``:
**与 build_coding_agent 同口径,policy.build_controls() 的审批 Hook 必挂**——
只注入 tools 不挂 Hook 会让写 / 执行类操作绕过 require_approval 直接落盘,
那是安全链断路。安全边界 = 启动目录(``--root`` 可指定);``--no-tools`` 退回
无工具的纯对话装配。**状态持久化(T15-②)**:会话登记表跟随 session 后端——
postgres 档落 ms_sessions 表(与内容同库,零文件,``--memory-sessions`` 退纯内存档),
其余档 JSON ``.mainspring/sessions.json``。会话内容与挂起审批快照跟随
yaml `session.backend`——默认 postgres(T15-⑭,本地 Docker pg 同源
store+checkpoint+记忆+登记表)。
记忆接入(T12-5 / T15-④ / T15-⑭):**默认开启且跟随 session 后端**——
postgres 档记忆同库 pg,其余档 SQLite ``.mainspring/memory.sqlite``;
``--memory-db <path>`` 强制 SQLite 文件(逃生门;依赖缺失 = 硬失败不静默降级),
``--no-memory`` 显式关闭,默认档外挂缺失 = stderr 警告后继续(默认增强不绑架
零依赖启动)。

**MCP 接入(T15-⑧)**:yaml `mcp.servers` 配了才接(stdio / Streamable HTTP),
连接与 uvicorn 同一事件循环;MCP 工具追加在编码工具集之后,**默认 require_approval**;
外挂缺失或连接失败 = 硬失败不静默降级。

**Langfuse 轨迹导出(yaml + env 双来源选装)**:yaml `tracing.langfuse` 段
(enabled / host / public_key / secret_key)或环境变量 `LANGFUSE_PUBLIC_KEY` +
`LANGFUSE_SECRET_KEY` 配置即接——Web 对话的 run 收口即推面板(终态自动 flush);
都没配 = 零开销,不 import 外挂;配了而 `mainspring-langfuse[sdk]` 缺失 = 硬失败
不静默降级。来源优先级 yaml > env;`mainspring.yaml` 入 git,生产密钥建议写
`${LANGFUSE_PUBLIC_KEY}` 插值或留 env。host 缺省本机 3001(对齐 compose v4 栈)。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import uvicorn
from mainspring.config import (
    MainspringConfig,
    build_agent,
    build_model,
    build_run_config,
    build_runner,
    load_config_file,
)
from mainspring.context import ContextPolicy
from mainspring.logconf import configure_logging
from mainspring.model import ChatModel
from mainspring_coding_tools import CommandPolicy, SafetyPolicy, preview_diff_payload
from mainspring_sandbox import SubprocessEngine

from .app import AUTH_TOKEN_ENV, create_app
from .trace_export import build_langfuse_downstream

# 会话索引默认落盘(T15-②a):JSON 登记表,进程重启后侧栏会话列表不丢;
# 会话内容本就在 core store(SQLite),登记表恢复后历史照常读回。
DEFAULT_SESSION_INDEX = Path(".mainspring") / "sessions.json"

# 联网工具名(T15-⑬):--no-web / 请求级 web=false 时从编码工具集剔除
_WEB_TOOL_NAMES = frozenset({"web_search", "web_fetch"})
# 跨会话记忆默认落盘(T15-④b):与 session 索引同目录,一个 .mainspring 装全部状态。
DEFAULT_MEMORY_DB = Path(".mainspring") / "memory.sqlite"


def build_persistent_runner(config: MainspringConfig) -> Any:
    """backend=sqlite 时 store 与 checkpoint 同源接线(T15-②b,§2.9 同源规则)。

    挂起审批的权威面是内核 checkpoint 快照:checkpoint 持久化后,进程重启 →
    GET /runs/{id}/pending 照常返回待审批清单,POST approve|deny 直接续跑
    (Runner.approve 是纯协程,不依赖进程内 task;事件经 sink 重建 channel,
    前端重订阅即可,协议零改动)。memory 后端保持内核默认内存 checkpoint。
    """
    from mainspring.config import build_sink
    from mainspring.runner import Runner

    if config.session.backend == "sqlite" and config.session.path:
        from mainspring_session_sqlite import open_sqlite

        store, checkpoint = open_sqlite(config.session.path)  # 同源:同一库文件
        return Runner(store=store, sink=build_sink(config.tracing), checkpoint=checkpoint)
    if config.session.backend == "postgres":
        from mainspring_session_postgres import open_postgres

        # 同源:store 与 checkpoint 共享一个连接池;url 缺省时工厂回退
        # 环境变量 / compose 默认 DSN(T15-⑭ 持久化默认档切本地 Docker pg)
        store, checkpoint = open_postgres(config.session.url)
        return Runner(store=store, sink=build_sink(config.tracing), checkpoint=checkpoint)
    return build_runner(config)


def build_command_engine() -> Any:
    """bash 工具引擎按平台选型(T15-③):Windows 用 Job Object,POSIX 用默认档。

    - Windows:``WindowsJobEngine``——cmd /c 整串形态无前缀可加,约束走
      attach/release 句柄生命周期(KILL_ON_JOB_CLOSE 内核级杀整棵树 + 进程数 /
      内存上限)。ctypes 纯 stdlib,Windows 10+ 的嵌套 job 环境直接可用;
    - POSIX:``SubprocessEngine``(① 防误伤档);要 ② 强隔离档在 examples/coding_cli.py
      用 ``--engine bwrap`` 显式选,server 装配不做平台探测式的静默换挡。

    两档都在返回前 ``check_available()``:能力缺失装配即红,不静默降级。
    """
    if os.name == "nt":
        from mainspring_sandbox import WindowsJobEngine

        engine: Any = WindowsJobEngine()
    else:
        engine = SubprocessEngine()
    engine.check_available()
    return engine


def build_run_budget(config: MainspringConfig) -> Any:
    """每次 run 的运行预算(T15-④):yaml run 段显式给了预算才按 yaml,否则默认档。

    ADR-004 说 yaml 表达预算,但通用智能体的默认态是「开着」而不是「没配就没兜底」:
    run 段整体缺省(或 max_turns / token_budget 均未写)→ 落 coding 工具的
    ``default_run_config()``(max_turns=24, token_budget=120k);yaml 只要显式
    写了任一预算字段,就完整走 ``build_run_config``——部分字段缺省回 RunConfig()
    的内置缺省,不与默认档混拼。
    """
    if config.run.max_turns is None and config.run.token_budget is None:
        from mainspring_coding_tools import default_run_config

        return default_run_config()
    return build_run_config(config.run)


def build_memory_backend(
    *,
    enabled: bool,
    explicit_db: str | None,
    session_backend: str = "memory",
    session_url: str | None = None,
) -> Any | None:
    """记忆后端选型(T15-④b / T15-⑭):默认跟随 session 后端,``--memory-db`` 逃生门。

    - session.backend = postgres → 记忆同库 pg(同一 DSN,session / checkpoint /
      memories 一个库装全部状态);asyncpg 缺失 = 硬失败不静默降级(点名要的档位);
    - session.backend = memory / sqlite → SQLite 文件档(.mainspring/memory.sqlite);
    - ``--memory-db`` 显式指定 = 强制走 SQLite 文件(逃生门),优先于跟随选型。

    失败形态分层(默认增强 ≠ 显式装配,降级口径不同):
    - 显式点名的能力(``--memory-db`` / postgres 档)而依赖缺失 = **硬失败** SystemExit,
      不静默降级(与 M8 缺引擎同口径);
    - 默认档开启而 mainspring-memory 外挂缺失 = stderr **警告后继续**:记忆是默认增强,
      不该绑架只装 core + coding-tools 的零依赖启动;警告可见,不是静默降级。
    """
    if not enabled:
        return None
    try:
        import mainspring_memory  # noqa: F401  # 存在性探测:外挂缺失走降级分层
    except ImportError as exc:
        if explicit_db is not None:
            raise SystemExit(
                "--memory-db 需要 mainspring-memory 外挂;请 uv add mainspring-memory 后重试"
            ) from exc
        print(
            "提示:跨会话记忆默认开启,但 mainspring-memory 外挂未安装,"
            "本次运行无记忆(可用 --no-memory 关闭本提示)",
            file=sys.stderr,
        )
        return None

    if explicit_db is not None:  # 逃生门:显式 sqlite 路径优先于跟随选型
        from mainspring_memory import SqliteBackend

        return SqliteBackend(Path(explicit_db))
    if session_backend.strip().lower() == "postgres":
        try:
            from mainspring_memory.pg_backend import PostgresBackend
        except ImportError as exc:
            raise SystemExit(
                "session backend=postgres 的记忆同库需要 asyncpg;"
                '请 uv add "mainspring-memory[postgres]" 后重试'
            ) from exc
        return PostgresBackend(session_url)  # url 缺省 → 环境变量 / compose 默认 DSN
    from mainspring_memory import SqliteBackend

    return SqliteBackend(DEFAULT_MEMORY_DB)


def build_general_agent(
    config: MainspringConfig,
    *,
    policy: SafetyPolicy,
    model: ChatModel | None = None,
    extra_tools: list[Any] | None = None,
    web: bool = True,
) -> tuple[Any, Any]:
    """带编码工具的通用装配(M15):与 build_coding_agent 同口径,审批 Hook 必挂。

    build_coding_agent 一次做完三件事:编码 persona 进 system 常量区、
    ``policy.build_controls()`` 产出行为裁决 Hook(**写 / 执行类 require_approval
    就在这里挂上**)与文本两阶段护栏、预算档位进声明位。返回 ``(agent, previewer)``,
    previewer 渲染审批 diff 预览(T10-3)。``model`` 是测试注入位(None = 按配置
    构造真实模型);引擎由 ``mainspring-sandbox`` 提供(声明依赖,缺失即 import 失败,
    不静默降级到 LocalEngine)。**上下文压缩默认开启(T15-④)**:yaml `agent.context`
    段缺省 = 默认 ContextPolicy(阈值 0.8);显式 `enabled: false` 才关。

    ``web=False``(T15-⑬ 联网开关):从工具集剔除 web_search / web_fetch——
    聊天框每 run 可选关;``--no-web`` 硬关时 server 用无 web 变体做默认装配。

    ``extra_tools``(T15-⑧):MCP 桥接工具等外部能力追加在编码工具集之后——
    MCP 工具副作用不可预知,**默认 require_approval**(追加一个独立 ApprovalHook,
    名单 = 注入的工具注册名):与「写 / 执行默认人审」同一纪律,不给外挂工具开旁路。
    """
    from mainspring_coding_tools import ApprovalHook, build_coding_agent, build_coding_tools

    engine = build_command_engine()
    context_policy = (
        config.agent.context.to_policy()
        if config.agent.context is not None
        else ContextPolicy()  # 缺省即默认开启;yaml enabled:false 时 to_policy() 返回 None
    )
    tools = build_coding_tools(
        policy,
        engine=engine,
        command_policy=CommandPolicy(env_allowlist=("PATH",)),
        web_backend=config.agent.web.search_backend,  # T23:yaml agent.web 段选搜索后端
    )
    if not web:
        tools = [t for t in tools if t.spec.name not in _WEB_TOOL_NAMES]
    extra = list(extra_tools or [])
    chosen = model if model is not None else build_model(config.model)
    agent = build_coding_agent(
        chosen,
        [*tools, *extra],
        policy,
        instructions=_with_today(config.agent.instructions),
        max_turns=config.agent.max_turns,
        context_policy=context_policy,
    )
    if extra:
        agent.hooks.append(ApprovalHook([tool.spec.name for tool in extra]))
    return agent, lambda call: preview_diff_payload(policy, call)


def _with_today(instructions: str) -> str:
    """系统提示追加当前日期(T26):给模型时间锚点。

    LLM 对「今天星期几 / 今天几号」天然倾向用参数知识硬答(然后幻觉出一个
    日期);注入后零工具调用即可正确回答。「最新」类问题模型也能据此判断
    自己知识截止后的时效,主动配合 web_search——比引导模型联网查日期省一轮
    工具调用,结果还更准。日期只在服务端装配层注入:core 回放链路
    (build_coding_agent)不注入,因为 messages_digest 含消息全文,动态日期进
    回放会让 coding_agent_replay.json 每天过期。
    """
    now = datetime.now()
    weekday = "一二三四五六日"[now.weekday()]
    return (
        instructions + f"\n\n[环境信息] 当前日期:{now:%Y-%m-%d}(星期{weekday})。"
        "涉及「今天 / 现在 / 最新」的问题,先据此判断时效,再决定是否联网核实;"
        "日期 / 星期类问题直接回答,不必联网查询。"
    )


async def build_mcp_tools(config: MainspringConfig) -> tuple[list[Any], list[Any]]:
    """按 yaml `mcp.servers` 连接 MCP server 并桥接工具(T15-⑧)。

    - servers 为空 = 零开销返回(不 import 外挂、不建进程);
    - 配了 servers 而 mainspring-mcp 外挂缺失 = **硬失败** SystemExit——点名要的
      能力不静默降级(与 ``--memory-db`` 同口径);
    - 连接失败(子进程起不来 / 握手失败)= **装配即红**,不带着残缺工具表面世。

    返回 ``(clients, tools)``:clients 必须在 server 生命周期结束后 aclose(stdio
    transport 持有子进程与事件循环资源),tools 直接进 ``build_general_agent``。
    """
    servers = config.mcp.servers
    if not servers:
        return [], []
    try:
        from mainspring_mcp import MCPToolBridge, http_client, stdio_client
    except ImportError as exc:
        raise SystemExit(
            "yaml 配置了 mcp.servers,但 mainspring-mcp 外挂未安装;请 uv add mainspring-mcp 后重试"
        ) from exc

    clients: list[Any] = []
    tools: list[Any] = []
    for server in servers:
        if server.command is not None:
            client: Any = stdio_client(server.command, name=server.name, timeout=server.timeout)
        else:
            client = http_client(server.url or "", name=server.name, timeout=server.timeout)
        try:
            await client.connect()
        except Exception as exc:
            raise SystemExit(f"MCP server {server.name!r} 连接失败:{exc}") from exc
        clients.append(client)
        tools.extend(
            await MCPToolBridge(
                client,
                prefix=server.prefix,
                timeout=server.timeout,
                allow=server.allow,
            ).tools()
        )
    return clients, tools


async def _serve(args: argparse.Namespace) -> None:
    """装配并起服(T15-⑧ 拆分):MCP 连接与 uvicorn 必须同一事件循环——stdio
    transport 持有 loop 绑定的子进程管道,跨 loop 即废;uvicorn.Server.serve()
    在当前循环内跑,退出后统一 aclose 收尸。
    """
    config = load_config_file(args.config)
    mcp_clients, mcp_tools = await build_mcp_tools(config)
    # Langfuse 轨迹导出(yaml tracing.langfuse 段 + env 双来源选装):
    # 都没配 = None 零开销;配了而外挂/SDK 缺失 = 硬失败
    downstream = build_langfuse_downstream(config)
    app: Any = None  # finally 要收口 pg 连接池,装配中途失败时也不能 UnboundLocalError
    try:
        agent = build_agent(config)
        previewer = None
        # 安全边界根:编码工具与上传落盘共用(--no-tools 时 uploads 仍锚这里)
        root = Path(args.root).resolve() if args.root is not None else Path.cwd()
        no_web_agent: Any = None
        web_hard_disabled = False
        if not args.no_tools:
            # 联网开关(T15-⑬):联网 / 纯净双变体共享同一模型客户端,POST /runs
            # 按请求级 web 字段选装;--no-web 硬关 = 默认装配也换成无 web 变体,
            # 请求级 web:true 显式 422(不做静默忽略——静默会让人误以为开了网)
            shared_model = build_model(config.model)
            agent, previewer = build_general_agent(
                config, policy=SafetyPolicy(root), model=shared_model, extra_tools=mcp_tools
            )
            no_web_agent, _ = build_general_agent(
                config,
                policy=SafetyPolicy(root),
                model=shared_model,
                extra_tools=mcp_tools,
                web=False,
            )
            if args.no_web:
                agent, web_hard_disabled = no_web_agent, True
        elif mcp_tools:
            # --no-tools 只关编码工具集;MCP 是独立能力,配了就注入,审批同样人审
            from mainspring_coding_tools import ApprovalHook

            agent.tools.extend(mcp_tools)
            agent.hooks.append(ApprovalHook([tool.spec.name for tool in mcp_tools]))
        backend = build_memory_backend(
            enabled=not args.no_memory,
            explicit_db=args.memory_db,
            session_backend=config.session.backend,  # T15-⑭:记忆落库跟随 session 后端
            session_url=config.session.url,
        )
        if backend is not None:
            from .memory_assembly import attach_memory

            agent = attach_memory(agent, backend)
            if no_web_agent is not None:
                no_web_agent = attach_memory(no_web_agent, backend)
        runner = build_persistent_runner(config)
        # 会话索引持久档(T15-⑭b):session backend=postgres → 登记表落 ms_sessions
        # (与内容同库,零文件);其余档退 JSON 文件。起服前 load() 从库拉回登记,
        # 重启后侧栏列表照常恢复
        session_dsn = config.session.url if config.session.backend == "postgres" else None
        app = create_app(
            runner=runner,
            agent=agent,
            no_web_agent=no_web_agent,
            web_hard_disabled=web_hard_disabled,
            session_index_path=None if args.memory_sessions else Path(args.session_index),
            session_index_dsn=None if args.memory_sessions else session_dsn,
            previewer=previewer,
            auth_token=args.auth_token,
            static_dir=args.web_dist,
            run_config=build_run_budget(config),  # T15-④:运行预算默认开启,yaml 可覆盖
            uploads_dir=root / "uploads",  # T15-⑤:上传落盘 <root>/uploads,read_file 可直读
            event_downstream=[downstream] if downstream is not None else None,
        )
        if not args.memory_sessions:
            await app.state.ms.session_index.load()
            await app.state.ms.approval_log.load()  # T19:审批记录与会话同档恢复
        await uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port)).serve()
    finally:
        if app is not None:
            await app.state.ms.approval_log.aclose()
        if downstream is not None:
            await downstream.aclose()  # 在途 flush 收尾 + SDK shutdown,trace 不丢尾帧
        for client in mcp_clients:
            await client.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="mainspring_server",
        description="装配 mainspring server(yaml 配置驱动,模型/存储/预算只改 yaml)",
    )
    parser.add_argument("--config", default="mainspring.yaml", help="yaml 配置文件路径")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址(默认回环)")
    parser.add_argument("--port", type=int, default=8900, help="监听端口")
    parser.add_argument(
        "--log-level",
        type=str.upper,
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default=os.environ.get("MAINSPRING_LOG_LEVEL", "INFO").upper(),
        help=(
            "mainspring 命名空间日志级别(默认 INFO;环境变量 MAINSPRING_LOG_LEVEL)。"
            "T21:模型交互 / 工具调用 / hook / 护栏 / 审批全链路按 run_id 输出到 stderr"
        ),
    )
    parser.add_argument(
        "--root",
        default=None,
        help="编码工具的安全边界目录(默认 = 启动目录;模型只能读写该目录下的文件)",
    )
    parser.add_argument(
        "--no-tools",
        action="store_true",
        help="不注入编码工具集(纯对话装配;默认注入读/写/搜索/bash/todo)",
    )
    parser.add_argument(
        "--no-web",
        action="store_true",
        help=(
            "硬关联网(剔除 web_search / web_fetch;聊天框联网开关请求级开网 = 422 显式拒绝;"
            "不开本参数时聊天框可按次开关联网)"
        ),
    )
    parser.add_argument(
        "--session-index",
        default=str(DEFAULT_SESSION_INDEX),
        help=(
            f"会话索引 JSON 文件(默认 {DEFAULT_SESSION_INDEX});仅非 pg 档使用——"
            "session backend=postgres 时登记表落 ms_sessions 表,零文件(本参数不生效)"
        ),
    )
    parser.add_argument(
        "--memory-sessions",
        action="store_true",
        help="会话索引退回纯内存档(重启即丢列表;一次性试验用)",
    )
    parser.add_argument(
        "--auth-token",
        default=None,
        help=f"Bearer 令牌(缺省读环境变量 {AUTH_TOKEN_ENV};均未设 = 关闭鉴权)",
    )
    parser.add_argument(
        "--no-memory",
        action="store_true",
        help="关闭跨会话长期记忆(默认开启;落库档跟随 session 后端,见 mainspring.yaml)",
    )
    parser.add_argument(
        "--memory-db",
        default=None,
        help=(
            "逃生门:强制记忆走 SQLite 库文件(默认跟随 session 后端——"
            "postgres 同库 pg,否则 .mainspring/memory.sqlite);显式指定而依赖缺失 = 硬失败"
        ),
    )
    parser.add_argument(
        "--web-dist",
        default=None,
        help="web 构建产物目录(apps/web/dist);注入后 server 自持 UI,桌面壳直接开窗",
    )
    args = parser.parse_args()
    # T21:只配 mainspring 命名空间,不碰 uvicorn 的 root/log_config;放在 main()
    # 而不是 _serve,使 create_app 的 ASGI 测试不受全局 logger 状态影响。
    configure_logging(args.log_level)
    asyncio.run(_serve(args))


if __name__ == "__main__":
    main()
