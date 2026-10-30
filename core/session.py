"""会话与检查点:Session / SessionStore / MemoryStore / RunCheckpoint / MemoryCheckpoint。

T1-7 落地(§2.6 / §2.9):

    SessionStore     存储抽象:load / append / delete(append 按 Message.id 幂等去重)
    MemoryStore      进程内实现,core 自带(同 ConsoleSink 定位)
    Session          运行时句柄(session_id + store),同一 session 并发 run 抛 SessionBusy;
                     挂起状态由 Runner 保持 active,直至 pending 全部 resolved(T2-7)
    RunCheckpoint    挂起 / 崩溃恢复快照 Protocol(load_run / save_step)
    MemoryCheckpoint 进程内实现;Runner 不显式传 checkpoint 时默认装配(T1-6 接线)

source of truth(§2.9):run 中以 RunSnapshot 为执行权威;run 结束 / 挂起时消息统一
append 回 Session,Session 历史是跨 run 唯一权威。
"""

from __future__ import annotations

from typing import ClassVar, Protocol, runtime_checkable

from .errors import SessionBusy
from .types import Message, RunSnapshot

__all__ = [
    "MemoryCheckpoint",
    "MemoryStore",
    "RunCheckpoint",
    "Session",
    "SessionStore",
]


@runtime_checkable
class SessionStore(Protocol):
    """消息存储抽象(§2.9);SQLite / Redis / Postgres 实现在 extras 外挂。

    runtime_checkable:外挂替换是否合规可用 isinstance 直接断言(结构性契约,零继承)。
    """

    async def load(self, session_id: str) -> list[Message]: ...

    async def append(self, session_id: str, messages: list[Message]) -> None: ...

    async def delete(self, session_id: str) -> None: ...


class MemoryStore:
    """进程内 SessionStore 实现。

    append 对 id 已存在的消息跳过(幂等键见 §2.1 / §2.9);id=None 的内存态消息照写不去重。
    读写均做深拷贝,调用方改消息不会污染已存历史。
    """

    def __init__(self) -> None:
        self._sessions: dict[str, list[Message]] = {}

    async def load(self, session_id: str) -> list[Message]:
        return [message.model_copy(deep=True) for message in self._sessions.get(session_id, [])]

    async def append(self, session_id: str, messages: list[Message]) -> None:
        history = self._sessions.setdefault(session_id, [])
        known = {message.id for message in history if message.id is not None}
        for message in messages:
            if message.id is not None:
                if message.id in known:
                    continue
                known.add(message.id)
            history.append(message.model_copy(deep=True))

    async def delete(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    def __len__(self) -> int:
        return len(self._sessions)


class Session:
    """运行时会话句柄(session_id + SessionStore 引用)。

    并发语义(v1 单进程,§2.9):同一 session_id 同时仅允许一个活跃 run,二次 begin_run
    抛 SessionBusy。挂起视作活跃——Runner 在 pending 期间不调用 end_run(T2-7)。
    """

    _ACTIVE: ClassVar[set[str]] = set()

    def __init__(self, session_id: str, store: SessionStore | None = None) -> None:
        self.session_id = session_id
        self.store: SessionStore = store if store is not None else MemoryStore()

    async def load(self) -> list[Message]:
        """读取本 session 的完整历史(二次 run 自动携带历史)。"""
        return await self.store.load(self.session_id)

    async def append(self, messages: list[Message]) -> None:
        await self.store.append(self.session_id, messages)

    async def delete(self) -> None:
        await self.store.delete(self.session_id)

    @property
    def is_active(self) -> bool:
        return self.session_id in self._ACTIVE

    def begin_run(self) -> None:
        """标记 run 开始;已有活跃 run(含挂起)时抛 SessionBusy。"""
        if self.session_id in self._ACTIVE:
            raise SessionBusy(f"session {self.session_id} 已有活跃 run(含挂起),请等待其结束")
        self._ACTIVE.add(self.session_id)

    def end_run(self) -> None:
        """标记 run 结束(终态);挂起时不得调用,保持 active。"""
        self._ACTIVE.discard(self.session_id)


@runtime_checkable
class RunCheckpoint(Protocol):
    """挂起 / 崩溃恢复快照接口(§2.6);SQLite 外挂同此契约,替换零改代码。"""

    async def load_run(self, run_id: str) -> RunSnapshot | None: ...

    async def save_step(self, run_id: str, step: RunSnapshot) -> None: ...


class MemoryCheckpoint:
    """进程内 RunCheckpoint 实现:approve / deny / resume 开箱可用。"""

    def __init__(self) -> None:
        self._runs: dict[str, RunSnapshot] = {}

    async def load_run(self, run_id: str) -> RunSnapshot | None:
        snapshot = self._runs.get(run_id)
        return None if snapshot is None else snapshot.model_copy(deep=True)

    async def save_step(self, run_id: str, step: RunSnapshot) -> None:
        self._runs[run_id] = step.model_copy(deep=True)
