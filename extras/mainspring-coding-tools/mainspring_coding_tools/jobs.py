"""后台任务工具(T15-⑨):bash_bg 启动 / job_status 轮询 / job_kill 终止。

长构建、dev server 这类「几分钟不退出还持续吐日志」的命令不适合前台 bash——
墙钟一到就被 terminate,模型只看到半截输出。后台档把生命周期拆成三步:
``bash_bg`` 安全检查过审批后启动进程,**立即返回 job_id 不阻塞**;``job_status``
按偏移量返回自上次查询以来的**新增** stdout/stderr 与状态(运行中 / 已结束 /
已终止);``job_kill`` 终止整棵进程树。

安全与引擎纪律与前台 ``run_command`` 完全同源:

- 启动复用 shell.py 的 ``_spawn`` 公共路径——``check_command`` 危险命令表 +
  路径白名单 + 引擎前缀 / cmd 整串形态 + ``attach`` 句柄钩子,一处实现两处消费;
- **后台启动不因「立即返回」绕过审批**:``bash_bg`` 进 safety 的 COMMAND_TOOLS,
  ``job_kill`` 进 CONTROL_TOOLS,与 bash 共用 approve_commands 人审链(T15-⑨);
- 引擎注入仍是鸭子类型零 import(不出现 ``mainspring_sandbox`` 字样),
  ``WindowsJobEngine`` 的 attach/release 语义对后台任务同样成立:启动时挂
  Job Object(KILL_ON_JOB_CLOSE),收割或终止时 release——宿主进程若崩,
  内核兜底杀整棵树,不残留孤儿。

实现形态:登记表 + 两条守护读线程。``communicate()`` 对后台任务不可用(会
阻塞到进程退出),读线程用 ``read1`` 有数据即回、EOF 即退,超限后**继续读但
丢弃**——不读会堵死子进程管道,把「后台」变成「假死」。跨线程一致性由管理器
锁收口;工具函数都是短临界区操作(poll / 缓冲切片),不长时间占用事件循环。

payload 契约(base_payload,前端 T12-2 同规格消费):

- bash_bg:job_id / command / pid / text;
- job_status:status(running|finished|killed)/ exit_code / runtime_ms /
  stdout / stderr(均为**新增**部分)/ truncated / text 投影;
- job_kill:status / exit_code / text。
"""

from __future__ import annotations

import codecs
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from mainspring.tool import Tool, tool

from .payload import base_payload
from .safety import SafetyPolicy
from .shell import (
    CommandEngine,
    CommandPolicy,
    LocalEngine,
    _engine_prefix,
    _spawn,
    _terminate,
)

__all__ = ["JobManager", "build_background_tools"]

# 并发上限与登记表容量:活任务超限显式报错(模型须先收尾),登记表只清已结束的
# 记录防无界增长——未完成任务的输出与状态不悄悄消失。
_MAX_JOBS = 16
_MAX_RECORDS = 64
_MAX_OUTPUT_CHARS = 50_000


class _OutputSink:
    """单条管道的输出缓冲:上限截断 + 按偏移量增量消费。

    线程安全由 JobManager 的锁收口(sink 自身不加锁,临界区在管理器里)。
    超限后继续计数并置 truncated,但不再保留内容——管道必须持续排空,
    否则子进程写满缓冲区就会阻塞,「后台任务」变成假死。
    """

    __slots__ = ("chunks", "total", "truncated")

    def __init__(self) -> None:
        self.chunks: list[str] = []
        self.total = 0
        self.truncated = False

    def write(self, text: str, limit: int) -> None:
        if not text:
            return
        before = self.total
        self.total += len(text)
        if before >= limit:
            self.truncated = True
            return
        self.chunks.append(text[: limit - before])
        if self.total > limit:
            self.truncated = True

    def text(self) -> str:
        return "".join(self.chunks)

    def consume(self, offset: int) -> str:
        """返回 offset 之后的增量(游标由调用方持有,这里只做只读切片)。"""
        return self.text()[offset:]


def _pump(stream: Any, sink: _OutputSink, limit: int) -> None:
    """读线程主体:``read1`` 有数据即回不等满缓冲,EOF 即退;UTF-8 增量解码。

    中文输出按 run_command 同口径显式 UTF-8 解码(PYTHONIOENCODING 由引擎
    环境保证);解码错误 replace,不因坏字节丢整段输出。
    """
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    while True:
        try:
            chunk = stream.read1(4096)
        except (OSError, ValueError):  # 进程被杀时句柄可能先一步失效
            break
        if not chunk:
            break
        sink.write(decoder.decode(chunk), limit)
    tail = decoder.decode(b"", final=True)
    if tail:
        sink.write(tail, limit)


@dataclass
class _Job:
    """一条后台任务的登记记录:进程 / 句柄 / 读线程 / 缓冲 / 增量游标。"""

    job_id: str
    command: str
    proc: subprocess.Popen[bytes]
    handle: Any
    threads: tuple[threading.Thread, ...]
    stdout: _OutputSink = field(default_factory=_OutputSink)
    stderr: _OutputSink = field(default_factory=_OutputSink)
    started: float = field(default_factory=time.monotonic)
    consumed_out: int = 0
    consumed_err: int = 0
    exit_code: int | None = None
    killed: bool = False
    released: bool = False


class JobManager:
    """后台任务登记表:启动 / 状态轮询 / 终止,引擎钩子随任务生命周期收放。

    引擎在构造期完成能力探测与形状校验(与 build_shell_tools 同口径,装配即红);
    引擎可选提供 ``release``(WindowsJobEngine 的 Job 句柄),任务收割时统一收放。
    """

    def __init__(
        self,
        policy: SafetyPolicy,
        *,
        engine: CommandEngine | None = None,
        command_policy: CommandPolicy | None = None,
    ) -> None:
        self._policy = policy
        self._engine: CommandEngine = engine if engine is not None else LocalEngine()
        self._engine.check_available()
        self._config = command_policy or CommandPolicy()
        _engine_prefix(self._engine, self._config)
        self._limit = min(_MAX_OUTPUT_CHARS, max(1, self._config.max_output_chars))
        self._jobs: dict[str, _Job] = {}
        self._lock = threading.Lock()

    def start(self, command: str) -> dict[str, Any]:
        """启动后台任务:并发上限 → 公共启动路径(含安全检查)→ 读线程 → 登记。"""
        with self._lock:
            self._evict_finished_locked()
            live = sum(1 for job in self._jobs.values() if job.exit_code is None)
            if live >= _MAX_JOBS:
                raise ValueError(
                    f"后台任务数已达上限 {_MAX_JOBS},请先用 job_kill 收尾或等待任务结束"
                )
        proc, handle = _spawn(self._policy, command, self._engine, self._config)
        out, err = _OutputSink(), _OutputSink()
        threads = (
            threading.Thread(target=_pump, args=(proc.stdout, out, self._limit), daemon=True),
            threading.Thread(target=_pump, args=(proc.stderr, err, self._limit), daemon=True),
        )
        for thread in threads:
            thread.start()
        job = _Job(
            job_id=f"bg-{uuid.uuid4().hex[:8]}",
            command=command,
            proc=proc,
            handle=handle,
            threads=threads,
            stdout=out,
            stderr=err,
        )
        with self._lock:
            self._jobs[job.job_id] = job
        return base_payload(
            "bash_bg",
            job_id=job.job_id,
            command=command,
            pid=proc.pid,
            text=(
                f"后台任务已启动:job_id={job.job_id} pid={proc.pid};"
                "用 job_status 轮询新增输出与状态,job_kill 终止。"
            ),
        )

    def status(self, job_id: str) -> dict[str, Any]:
        """查询状态与自上次查询以来的新增输出;进程退出即收割(收线程 / release)。"""
        job = self._lookup(job_id)
        self._reap(job)
        with self._lock:
            new_out = job.stdout.consume(job.consumed_out)
            new_err = job.stderr.consume(job.consumed_err)
            job.consumed_out += len(new_out)
            job.consumed_err += len(new_err)
        status = (
            "killed" if job.killed else ("finished" if job.exit_code is not None else "running")
        )
        runtime_ms = int((time.monotonic() - job.started) * 1000)
        text = f"$ {job.command}\nstatus={status} runtime_ms={runtime_ms}"
        if job.exit_code is not None:
            text += f" exit_code={job.exit_code}"
        if new_out:
            text += f"\n{new_out}"
        if new_err:
            text += f"\n[stderr]\n{new_err}"
        if status == "running":
            text += "\n(任务仍在运行,稍后可再查或用 job_kill 终止)"
        return base_payload(
            "job_status",
            job_id=job_id,
            command=job.command,
            status=status,
            exit_code=job.exit_code,
            runtime_ms=runtime_ms,
            stdout=new_out,
            stderr=new_err,
            truncated=job.stdout.truncated or job.stderr.truncated,
            text=text,
        )

    def kill(self, job_id: str) -> dict[str, Any]:
        """终止后台任务(taskkill /T → terminate → kill);已结束的任务原样报状态。"""
        job = self._lookup(job_id)
        self._reap(job)
        if job.exit_code is None:
            _terminate(job.proc)
            job.killed = True
            self._reap(job)
        if job.killed:
            text = f"任务 {job_id} 已终止(exit_code={job.exit_code})"
        else:
            text = f"任务 {job_id} 已于此前结束(exit_code={job.exit_code}),无需终止"
        return base_payload(
            "job_kill",
            job_id=job_id,
            status="killed" if job.killed else "finished",
            exit_code=job.exit_code,
            text=text,
        )

    def shutdown(self) -> None:
        """装配层收尾位:终止所有未结束任务并释放句柄(server / 测试退出可调用)。"""
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            self._reap(job)
            if job.exit_code is None:
                _terminate(job.proc)
                job.killed = True
                self._reap(job)

    def _lookup(self, job_id: str) -> _Job:
        job = self._jobs.get(job_id)
        if job is None:
            raise ValueError(
                f"未知的后台任务 job_id={job_id}(可能已结束被清理,以最近一次 job_status 为准)"
            )
        return job

    def _reap(self, job: _Job) -> None:
        """进程退出后收割:等读线程到 EOF、记退出码、release 引擎句柄(幂等)。"""
        if job.exit_code is not None:
            return
        code = job.proc.poll()
        if code is None:
            return
        for thread in job.threads:
            thread.join(timeout=1.0)
        job.exit_code = code
        if job.handle is not None and not job.released:
            release = getattr(self._engine, "release", None)
            if callable(release):
                release(job.handle)
        job.released = True

    def _evict_finished_locked(self) -> None:
        """登记表容量维护:超容量时只清已结束的记录(持锁调用),活任务不动。"""
        if len(self._jobs) < _MAX_RECORDS:
            return
        for job_id in [k for k, v in self._jobs.items() if v.exit_code is not None]:
            del self._jobs[job_id]


def build_background_tools(
    policy: SafetyPolicy,
    *,
    engine: CommandEngine | None = None,
    command_policy: CommandPolicy | None = None,
) -> list[Tool]:
    """产出后台任务三件套:bash_bg / job_status / job_kill(共享一个登记表)。

    bash_bg 走 COMMAND_TOOLS 审批链、job_kill 走 CONTROL_TOOLS,job_status 为
    只读查询恒放行;分类在 safety.py 的 SafetyPolicy 里,工具侧不另做判断。
    """
    manager = JobManager(policy, engine=engine, command_policy=command_policy)

    def bash_bg(command: str) -> dict[str, Any]:
        """后台启动一条 shell 命令,立即返回 job_id;不阻塞、无自动超时,须自行轮询与收尾。"""
        return manager.start(command)

    def job_status(job_id: str) -> dict[str, Any]:
        """查询后台任务:状态 / 退出码 / 运行时长,以及自上次查询以来的新增输出。"""
        return manager.status(job_id)

    def job_kill(job_id: str) -> dict[str, Any]:
        """终止后台任务(整棵进程树);已结束的任务返回其退出码。"""
        return manager.kill(job_id)

    bash_bg.__annotations__ = {"command": str, "return": dict[str, Any]}
    job_status.__annotations__ = {"job_id": str, "return": dict[str, Any]}
    job_kill.__annotations__ = {"job_id": str, "return": dict[str, Any]}
    return [
        tool(
            bash_bg,
            name="bash_bg",
            description=(
                "后台启动一条 shell 命令(长构建 / dev server 等持续输出型任务),"
                "立即返回 job_id 不阻塞;安全检查与前台 bash 相同,危险命令一律拒绝。"
                "用 job_status 轮询输出与状态,结束后无需处理;不再需要时 job_kill 终止。"
            ),
            strict=True,
            timeout=30.0,
        ),
        tool(
            job_status,
            name="job_status",
            description=(
                "查询后台任务:status(running/finished/killed)、退出码、运行时长,"
                "以及自上次查询以来的新增 stdout/stderr(轮询即增量)。"
            ),
            strict=True,
            timeout=15.0,
        ),
        tool(
            job_kill,
            name="job_kill",
            description="终止一个后台任务(整棵进程树);已结束的任务返回其退出码,幂等。",
            strict=True,
            timeout=30.0,
        ),
    ]
