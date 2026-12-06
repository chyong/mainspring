"""E2E 夹具:run_sync 普通脚本路径收到 SIGINT(等价 Ctrl+C)后干净取消。

由 tests/test_run_sync.py 以子进程运行:计时器 0.5s 后向主线程发 SIGINT,
asyncio.run 取消主任务并抛 KeyboardInterrupt;捕获后打印固定标记。
"""

import asyncio
import os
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


def _interrupt() -> None:
    """模拟终端 Ctrl+C:Windows 走 raise_signal,POSIX 必须发到进程。

    POSIX 上 raise_signal 在定时器线程里调用时,信号只会落在该线程,主线程的事件
    循环收不到;os.kill(getpid, SIGINT) 由内核投递给主线程,asyncio 的 SIGINT 处理
    才会取消主任务。Windows 的 os.kill 走 TerminateProcess,不能用来做干净取消。
    """
    if os.name == "nt":
        signal.raise_signal(signal.SIGINT)
    else:
        os.kill(os.getpid(), signal.SIGINT)


def main() -> None:
    threading.Timer(0.5, _interrupt).start()
    try:
        Runner().run_sync(Agent(name="ctrlc", instructions="i", model=SlowModel()), "hi")
    except KeyboardInterrupt:
        print("interrupted cleanly", flush=True)
        return
    raise SystemExit("expected KeyboardInterrupt")


if __name__ == "__main__":
    main()
