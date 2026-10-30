"""E2E 夹具:run_sync 普通脚本路径收到 SIGINT(等价 Ctrl+C)后干净取消。

由 tests/test_run_sync.py 以子进程运行:计时器 0.5s 后向主线程发 SIGINT,
asyncio.run 取消主任务并抛 KeyboardInterrupt;捕获后打印固定标记。
"""

import asyncio
import signal
import threading

from mainspring import Agent, Runner
from mainspring.model import ChatModel, ModelProfile, Provider


class SlowModel(ChatModel):
    """慢调用模型:给 Ctrl+C 留出触发窗口。"""

    __test__ = False

    def __init__(self) -> None:
        super().__init__(
            profile=ModelProfile(model="slow-model", context_window=1000),
            provider=Provider(name="slow"),
        )

    async def chat(self, messages, tools, settings):
        await asyncio.sleep(30)

    async def stream(self, messages, tools, settings):
        await asyncio.sleep(30)
        yield NotImplemented


def main() -> None:
    threading.Timer(0.5, lambda: signal.raise_signal(signal.SIGINT)).start()
    try:
        Runner().run_sync(Agent(name="ctrlc", instructions="i", model=SlowModel()), "hi")
    except KeyboardInterrupt:
        print("interrupted cleanly", flush=True)
        return
    raise SystemExit("expected KeyboardInterrupt")


if __name__ == "__main__":
    main()
