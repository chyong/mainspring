"""带编码工具的 Web server 装配入口(自定义装配层示例)。

默认的 ``python -m mainspring_server`` 走最小装配(不注入工具),聊天框里模型
没有可调用的工具;本入口把 mainspring-coding-tools 的文件 / 搜索 / bash / todo
工具注入 agent,起服后聊天框即可布置编码任务,包括「把代码保存为本地 txt」。

用法::

    # 先构建前端(server 自持 UI)
    cd apps/web && npm run build && cd ../..
    # 起服(SafetyPolicy 边界 = 启动目录,模型只能读写该目录下的文件)
    uv run --no-sync python examples/server_coding.py

聊天示例::

    把下面这段代码保存为 snippet.txt:
    def add(a, b): return a + b

模型会调用 write_file(审批卡带 diff 预览),点「批准」后文件落在项目根下;
要存到子目录直接说路径,如 `保存到 output/snippet.txt`(目录不存在会自动创建)。
"""

from __future__ import annotations

from pathlib import Path

import uvicorn
from mainspring.config import build_agent, build_runner, load_config_file
from mainspring_coding_tools import CommandPolicy, SafetyPolicy, build_coding_tools
from mainspring_sandbox import SubprocessEngine
from mainspring_server.app import create_app

ROOT = Path(__file__).resolve().parents[1]  # 仓库根:文件读写的白名单边界


def build_app() -> object:
    policy = SafetyPolicy(ROOT)
    engine = SubprocessEngine()
    engine.check_available()  # 缺引擎装配期即红,不静默降级
    tools = build_coding_tools(
        policy,
        engine=engine,  # ①防误伤档(全平台零依赖);强隔离改 BwrapEngine / SeatbeltEngine
        command_policy=CommandPolicy(env_allowlist=("PATH",)),
    )

    config = load_config_file(ROOT / "mainspring.yaml")
    return create_app(
        runner=build_runner(config),
        agent=build_agent(config, tools=tools),  # 关键:工具注入 agent
        static_dir=Path(__file__).resolve().parents[1] / "apps" / "web" / "dist",
    )


def main() -> None:
    app = build_app()
    uvicorn.run(app, host="127.0.0.1", port=8900)  # type: ignore[arg-type]


if __name__ == "__main__":
    main()
