"""T1-8 示例:Jupyter / 已有事件循环环境里的 run_sync。

Notebook 单元格本身运行在事件循环中,直接 asyncio.run 会报错;run_sync 检测到
运行中的循环后,改在独立线程的事件循环执行,主线程 Ctrl+C 时请求取消全部任务。

运行:uv run python examples/run_sync_notebook.py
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
    asyncio.run(cell())
