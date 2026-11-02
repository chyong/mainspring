"""T1-8 示例:Jupyter / 已有事件循环环境里的 run_sync。

为什么需要单独一例:Notebook 单元格本身运行在事件循环中,直接 asyncio.run 会报
RuntimeError(不能在运行中的循环里再起一个)。run_sync 检测到运行中的循环后,
改在独立线程起一个新事件循环执行,主线程 Ctrl+C 时请求取消新循环内全部任务——
同一条同步 API 在脚本与 Notebook 两种环境里都能用,调用方不写 async 胶水。

运行:uv run python examples/run_sync_notebook.py

脚本用 asyncio.run(cell) 模拟「Notebook 内核已有的循环」;TestModel 回放脚本化
响应,零 API 依赖。
"""

import asyncio

from mainspring import Agent, Runner
from mainspring.model import TestModel


async def cell() -> None:
    """等价于 Notebook 单元格:当前线程已有运行中的事件循环。"""
    agent = Agent(
        name="notebook-demo",
        instructions="用一句话回答。",
        model=TestModel(["单元格内同步调用完成"]),
    )
    result = Runner().run_sync(agent, "打个招呼")
    print(f"status={result.status} finish_reason={result.finish_reason}")
    if result.message is not None:
        print(result.message.text_content())


if __name__ == "__main__":
    # 外层 asyncio.run 制造「循环已在运行」的现场,等价于 Notebook 单元格的执行环境
    asyncio.run(cell())
