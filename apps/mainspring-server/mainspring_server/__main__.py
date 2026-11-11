"""dev 装配入口:``python -m mainspring_server`` — 读 mainspring.yaml 装配并起服。

装配全部走 core.config 公开面(load_config_file → build_agent / build_runner),
server 自身零业务逻辑;模型 / 会话后端 / 预算只改 yaml(ADR-004)。

**通用智能体默认态(M15)**:编码工具集(读 / 写 / 搜索 / bash / todo)默认注入
——聊天框开箱即可布置编码与文件任务,写 / 执行类仍走 HITL 审批链。安全边界 =
启动目录(``--root`` 可指定);``--no-tools`` 退回无工具的纯对话装配。记忆接入
(T12-5,可选):``--memory-db <path>`` 启用 mainspring-memory——remember 工具进
工具表,召回片段注入 system 常量区;显式启用而外挂缺失 = 硬失败不静默降级
(与 M8 缺引擎不静默降级同口径)。
"""

from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn
from mainspring.config import build_agent, build_runner, load_config_file

from .app import AUTH_TOKEN_ENV, create_app


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="mainspring_server",
        description="装配 mainspring server(yaml 配置驱动,模型/存储/预算只改 yaml)",
    )
    parser.add_argument("--config", default="mainspring.yaml", help="yaml 配置文件路径")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址(默认回环)")
    parser.add_argument("--port", type=int, default=8900, help="监听端口")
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
        "--session-index",
        default=None,
        help="会话索引持久化文件(缺省纯内存;进程重启后会话列表丢失)",
    )
    parser.add_argument(
        "--auth-token",
        default=None,
        help=f"Bearer 令牌(缺省读环境变量 {AUTH_TOKEN_ENV};均未设 = 关闭鉴权)",
    )
    parser.add_argument(
        "--memory-db",
        default=None,
        help="启用跨会话长期记忆(SQLite 记忆库路径;需安装 mainspring-memory 外挂)",
    )
    parser.add_argument(
        "--web-dist",
        default=None,
        help="web 构建产物目录(apps/web/dist);注入后 server 自持 UI,桌面壳直接开窗",
    )
    args = parser.parse_args()

    config = load_config_file(args.config)
    agent = build_agent(config)
    previewer = None
    if not args.no_tools:
        from mainspring_coding_tools import (
            CommandPolicy,
            SafetyPolicy,
            build_coding_tools,
            preview_diff_payload,
        )

        root = Path(args.root).resolve() if args.root is not None else Path.cwd()
        policy = SafetyPolicy(root)
        try:
            from mainspring_sandbox import SubprocessEngine
        except ImportError as exc:  # 工具默认开启而沙箱缺失:硬失败,不静默降级
            raise SystemExit(
                "编码工具需要 mainspring-sandbox 外挂;请 uv add mainspring-sandbox "
                "后重试,或加 --no-tools 退回纯对话装配"
            ) from exc
        engine = SubprocessEngine()
        engine.check_available()
        agent = build_agent(
            config,
            tools=build_coding_tools(
                policy,
                engine=engine,
                command_policy=CommandPolicy(env_allowlist=("PATH",)),
            ),
        )
        previewer = lambda call: preview_diff_payload(policy, call)  # noqa: E731 审批 diff 预览
    if args.memory_db is not None:
        try:
            from mainspring_memory import SqliteBackend
        except ImportError as exc:  # 显式启用而外挂缺失:硬失败,不静默降级
            raise SystemExit(
                "--memory-db 需要 mainspring-memory 外挂;请 uv add mainspring-memory 后重试"
            ) from exc
        from .memory_assembly import attach_memory

        agent = attach_memory(agent, SqliteBackend(args.memory_db))
    runner = build_runner(config)
    app = create_app(
        runner=runner,
        agent=agent,
        session_index_path=args.session_index,
        previewer=previewer,
        auth_token=args.auth_token,
        static_dir=args.web_dist,
    )
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
