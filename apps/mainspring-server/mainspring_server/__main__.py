"""dev 装配入口:``python -m mainspring_server`` — 读 mainspring.yaml 装配并起服。

装配全部走 core.config 公开面(load_config_file → build_agent / build_runner),
server 自身零业务逻辑;模型 / 会话后端 / 预算只改 yaml(ADR-004)。T12-1 聊天
骨架无工具无审批 hook;工具与 TodoBoard 随 M11 后续卡接入本入口。
"""

from __future__ import annotations

import argparse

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
        "--session-index",
        default=None,
        help="会话索引持久化文件(缺省纯内存;进程重启后会话列表丢失)",
    )
    parser.add_argument(
        "--auth-token",
        default=None,
        help=f"Bearer 令牌(缺省读环境变量 {AUTH_TOKEN_ENV};均未设 = 关闭鉴权)",
    )
    args = parser.parse_args()

    config = load_config_file(args.config)
    agent = build_agent(config)
    runner = build_runner(config)
    app = create_app(
        runner=runner,
        agent=agent,
        session_index_path=args.session_index,
        auth_token=args.auth_token,
    )
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
