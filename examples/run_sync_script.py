"""T1-8 示例:普通 Python 脚本里同步调用 Runner(run_sync)。

演示 run_sync 的路径分发(ADR-010):脚本顶层没有运行中的事件循环,
asyncio.get_running_loop() 抛 RuntimeError,run_sync 据此走 asyncio.run——
一次性起循环、跑完即销毁,调用方全程不写 async 胶水。

Ctrl+C 语义:由 asyncio.run 自带的 SIGINT 处理捕获(首按取消主任务,再抛
KeyboardInterrupt),不会留下悬挂任务。

运行:uv run python examples/run_sync_script.py

对照用例:Jupyter / async 环境已有运行中的循环,走独立线程路径,见
run_sync_notebook.py。两个示例都用 TestModel 回放脚本化响应,零 API 依赖。
"""

from mainspring import Agent, Runner
from mainspring.model import TestModel


def main() -> None:
    agent = Agent(
        name="script-demo",
        instructions="用一句话回答。",
        model=TestModel(["脚本内同步调用完成"]),
    )
    result = Runner().run_sync(agent, "打个招呼")
    print(f"status={result.status} finish_reason={result.finish_reason}")
    if result.message is not None:
        print(result.message.text_content())


if __name__ == "__main__":
    main()
