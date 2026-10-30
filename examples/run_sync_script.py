"""T1-8 示例:普通 Python 脚本里同步调用 Runner(run_sync)。

脚本运行时没有事件循环,run_sync 走 asyncio.run;Ctrl+C 由 asyncio.run 自带的
SIGINT 处理捕获(首按取消主任务,再抛 KeyboardInterrupt),不会留下悬挂任务。

运行:uv run python examples/run_sync_script.py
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
