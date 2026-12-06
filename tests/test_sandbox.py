"""T8-1 沙箱执行外挂契约用例 + T9-1 引擎抽象契约用例。

口径(ADR-013):契约只守「通用子进程 + 墙钟 + terminate」最低公共线;
prlimit / seccomp / Job Object / docker 平台强化按能力探测提供,无环境不测、
不假装通过。本文件里的工具函数全部是**模块级**定义——worker 按 qualname
坐标 + 装饰链解包定位函数,闭包 / lambda 进不了沙箱(这正是注册期显式报错的
用例素材)。ADR-014 起,这组用例同时是「引擎一致性测试集」的最低公共线。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from mainspring.tool import tool
from mainspring.types import ToolCall

# 可选外挂缺失即整文件跳过:依赖用 importorskip 表达,CI 不再手写 --ignore 名单
pytest.importorskip("mainspring_sandbox", reason="缺 mainspring-sandbox 外挂")
from mainspring_sandbox import (
    BwrapEngine,
    SandboxEngine,
    SandboxError,
    SandboxPolicy,
    SeatbeltEngine,
    SubprocessEngine,
    UnsupportedEngine,
    sandboxed,
)
from mainspring_sandbox import engine as engine_mod
from mainspring_sandbox.engine import _live_workers
from mainspring_sandbox.engines import bwrap as bwrap_mod
from mainspring_sandbox.engines import seatbelt as seatbelt_mod

# ------------------------------------------------------------- 模块级工具函数
# worker 子进程靠 pickle 按引用导入本模块,这些函数必须停留在模块顶层。


def add(a: int, b: int = 1) -> int:
    """测试工具:加法。"""
    return a + b


def boom(message: str) -> str:
    """测试工具:直接抛异常。"""
    raise ValueError(message)


def slow(seconds: float) -> str:
    """测试工具:睡够指定秒数。"""
    time.sleep(seconds)
    return "done"


def noisy(text: str) -> str:
    """测试工具:先往 stdout 吐脏话再返回结果(验证帧通道纯净性)。"""
    print(text)
    return f"captured:{text}"


def write_file(path: str, text: str) -> str:
    """测试工具:写文本文件。"""
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return "written"


def read_file(path: str) -> str:
    """测试工具:读文本文件。"""
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def net_probe(host: str, port: int) -> str:
    """测试工具:建立 TCP 连接后立即关闭。"""
    with socket.create_connection((host, port), timeout=3):
        return "connected"


def read_env(key: str) -> str:
    """测试工具:回显环境变量(缺省回 missing)。"""
    return os.environ.get(key, "<missing>")


def spawn_child() -> str:
    """测试工具:起子进程(沙箱内必须被拒)。"""
    subprocess.run(  # 用例素材,预期根本执行不到
        [sys.executable, "-c", "pass"], check=True, capture_output=True
    )
    return "spawned"


def unserializable_result() -> object:
    """测试工具:返回不可 JSON 序列化的对象。"""
    return object()


# ------------------------------------------------------------------- 辅助


# ------------------------------------------------------- 双跑行为一致(契约核心)


async def test_plain_and_sandboxed_success_are_identical() -> None:
    """同一函数 @tool 与 @sandboxed + @tool:成功路径的 schema 与结果完全一致。"""
    plain = tool(add)
    boxed = tool(sandboxed(SandboxPolicy())(add))

    assert plain.spec.name == boxed.spec.name
    assert plain.spec.description == boxed.spec.description
    assert plain.spec.parameters == boxed.spec.parameters

    plain_result = await plain.execute(ToolCall(id="c1", name="add", arguments='{"a": 1, "b": 2}'))
    boxed_result = await boxed.execute(ToolCall(id="c1", name="add", arguments='{"a": 1, "b": 2}'))
    assert boxed_result.is_error is False
    assert boxed_result.content == plain_result.content


async def test_plain_and_sandboxed_validation_errors_are_identical() -> None:
    """参数校验在沙箱外完成(params_model 同构):错误文本与普通工具逐字一致。"""
    plain = tool(add)
    boxed = tool(sandboxed(SandboxPolicy())(add))

    plain_result = await plain.execute(ToolCall(id="c1", name="add", arguments="{}"))
    boxed_result = await boxed.execute(ToolCall(id="c1", name="add", arguments="{}"))
    assert boxed_result.is_error is True
    assert boxed_result.content == plain_result.content
    assert "a" in boxed_result.content  # 缺参报错带字段路径,可自愈


async def test_plain_and_sandboxed_runtime_errors_both_is_error() -> None:
    """运行时异常双跑同为 is_error:沙箱侧错误帧回传异常类型与消息。"""
    plain = tool(boom)
    boxed = tool(sandboxed(SandboxPolicy())(boom))
    arguments = '{"message": "boom"}'

    plain_result = await plain.execute(ToolCall(id="c1", name="boom", arguments=arguments))
    boxed_result = await boxed.execute(ToolCall(id="c1", name="boom", arguments=arguments))
    assert plain_result.is_error is True
    assert boxed_result.is_error is True
    assert "ValueError" in boxed_result.content
    assert "boom" in boxed_result.content


async def test_plain_and_sandboxed_timeout_paths_are_isomorphic() -> None:
    """超时路径同构:普通工具 wait_for 超时与沙箱 terminate 都走 TimeoutError 回填。

    沙箱版 policy.timeout_s 先于 spec.timeout 到期,wrapper 抛 TimeoutError,
    Tool.execute 的 `except TimeoutError` 分支与普通工具完全同一处收口。
    """
    plain = tool(slow, timeout=0.5)
    boxed = tool(sandboxed(SandboxPolicy(timeout_s=0.3))(slow), timeout=0.5)

    plain_result = await plain.execute(ToolCall(id="c1", name="slow", arguments='{"seconds": 5}'))
    boxed_result = await boxed.execute(ToolCall(id="c1", name="slow", arguments='{"seconds": 5}'))
    assert plain_result.is_error is True
    assert boxed_result.is_error is True
    assert boxed_result.content == plain_result.content


async def test_timeout_terminates_worker_without_residue() -> None:
    """超时真取消:terminate + wait,worker 进程无残留(观测面清空)。"""
    boxed = tool(sandboxed(SandboxPolicy(timeout_s=0.3))(slow), timeout=10.0)
    result = await boxed.execute(ToolCall(id="c1", name="slow", arguments='{"seconds": 30}'))

    assert result.is_error is True
    assert "超时" in result.content
    assert not _live_workers  # spawn 即入集合、退出即移除:三条路径最终都应清空


async def test_sandboxed_stdout_noise_does_not_pollute_frame() -> None:
    """print 引流到 stderr:工具函数吐脏话不污染帧通道,结果原样回传。"""
    boxed = tool(sandboxed(SandboxPolicy())(noisy))
    result = await boxed.execute(ToolCall(id="c1", name="noisy", arguments='{"text": "hello"}'))

    assert result.is_error is False
    assert "captured:hello" in result.content


# ------------------------------------------------------------- 策略:网络


async def test_network_disabled_blocks_socket() -> None:
    """网络开关默认关闭:worker 内 socket 在系统调用前被 audit hook 拦截。"""
    boxed = tool(sandboxed(SandboxPolicy())(net_probe))
    result = await boxed.execute(
        ToolCall(id="c1", name="net_probe", arguments='{"host": "127.0.0.1", "port": 1}')
    )

    assert result.is_error is True
    assert "网络" in result.content


async def test_network_enabled_allows_loopback() -> None:
    """网络开关打开:回环连接放行(CI 禁网回环放行,本用例两端一致可跑)。"""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        boxed = tool(sandboxed(SandboxPolicy(allow_network=True))(net_probe))
        arguments = json.dumps({"host": "127.0.0.1", "port": port})
        result = await boxed.execute(ToolCall(id="c1", name="net_probe", arguments=arguments))
    finally:
        listener.close()

    assert result.is_error is False
    assert "connected" in result.content


# ------------------------------------------------------------- 策略:路径白名单


async def test_path_whitelist_blocks_write_outside(tmp_path: Path) -> None:
    """写白名单:白名单外写入被 audit hook 拦截,白名单内正常落盘。"""
    inside = tmp_path / "inside"
    inside.mkdir()
    outside = tmp_path / "outside.txt"
    boxed = tool(sandboxed(SandboxPolicy(paths=(str(inside),)))(write_file))

    ok = await boxed.execute(
        ToolCall(
            id="c1",
            name="write_file",
            arguments=json.dumps({"path": str(inside / "ok.txt"), "text": "hi"}),
        )
    )
    denied = await boxed.execute(
        ToolCall(
            id="c1",
            name="write_file",
            arguments=json.dumps({"path": str(outside), "text": "hi"}),
        )
    )

    assert ok.is_error is False
    assert (inside / "ok.txt").read_text(encoding="utf-8") == "hi"
    assert denied.is_error is True
    assert "写文件" in denied.content
    assert not outside.exists()  # 拦截发生在系统调用之前,文件根本没落盘


async def test_read_outside_whitelist_is_denied(tmp_path: Path) -> None:
    """读白名单:白名单外的用户数据文件读不到(解释器代码区除外)。"""
    secret = tmp_path / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")
    boxed = tool(sandboxed(SandboxPolicy())(read_file))
    result = await boxed.execute(
        ToolCall(id="c1", name="read_file", arguments=json.dumps({"path": str(secret)}))
    )

    assert result.is_error is True
    assert "读文件" in result.content


# ------------------------------------------------------------- 策略:环境变量


async def test_env_not_passed_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """环境变量默认不透传:宿主里的秘密变量对 worker 不可见。"""
    monkeypatch.setenv("SBX_PROBE", "visible")
    boxed = tool(sandboxed(SandboxPolicy())(read_env))
    result = await boxed.execute(
        ToolCall(id="c1", name="read_env", arguments='{"key": "SBX_PROBE"}')
    )

    assert result.is_error is False
    assert "<missing>" in result.content


async def test_env_allowlist_passes_through(monkeypatch: pytest.MonkeyPatch) -> None:
    """环境变量白名单:名单内的变量按名透传。"""
    monkeypatch.setenv("SBX_PROBE", "visible")
    boxed = tool(sandboxed(SandboxPolicy(env_allowlist=("SBX_PROBE",)))(read_env))
    result = await boxed.execute(
        ToolCall(id="c1", name="read_env", arguments='{"key": "SBX_PROBE"}')
    )

    assert result.is_error is False
    assert "visible" in result.content


# ------------------------------------------------------------- 策略:子进程


async def test_subprocess_spawn_is_denied() -> None:
    """沙箱内禁止再起子进程:再起进程等于隔离承诺作废,audit hook 直接拦。"""
    boxed = tool(sandboxed(SandboxPolicy())(spawn_child))
    result = await boxed.execute(ToolCall(id="c1", name="spawn_child", arguments="{}"))

    assert result.is_error is True
    assert "子进程" in result.content


# ------------------------------------------------------------- 序列化边界


async def test_unserializable_return_value_returns_error_frame() -> None:
    """返回值不可 JSON 序列化:worker 错误帧回传,执行期显式失败。"""
    boxed = tool(sandboxed(SandboxPolicy())(unserializable_result))
    result = await boxed.execute(ToolCall(id="c1", name="unserializable_result", arguments="{}"))

    assert result.is_error is True
    assert "序列化" in result.content


def test_registration_rejects_lambda() -> None:
    """注册期显式报错:lambda 按 __qualname__ 静态判定,装配即失败,不拖到执行时。"""
    with pytest.raises(SandboxError, match="模块顶层"):
        sandboxed(SandboxPolicy())(lambda x: x)


def test_registration_rejects_closure() -> None:
    """注册期显式报错:局部函数(闭包)无法被 worker 按引用导入。"""

    def local(x: int) -> int:
        return x

    with pytest.raises(SandboxError, match="模块顶层"):
        sandboxed(SandboxPolicy())(local)


def test_registration_rejects_tool_instance() -> None:
    """注册期显式报错:@sandboxed 叠在 @tool 外层会收到 Tool 实例,直接拒绝。

    叠放歧义钉死:装饰器从下往上应用,「@sandboxed 写在 @tool 上面」收到的就是
    Tool 实例;正确写法是 @tool 在上、@sandboxed 在下(先包原函数,再变 Tool)。
    """
    with pytest.raises(SandboxError, match="叠放顺序"):
        sandboxed(SandboxPolicy())(tool(add))


def test_registration_rejects_async_function() -> None:
    """注册期显式报错:异步函数与 worker 子进程模型不兼容。"""

    async def remote(x: int) -> int:
        return x

    with pytest.raises(SandboxError, match="异步"):
        sandboxed(SandboxPolicy())(remote)


def test_sandboxed_preserves_signature_and_docstring() -> None:
    """同签名承诺:@tool 依赖的 name / docstring / 参数 schema 与原函数一致。"""
    boxed = sandboxed(SandboxPolicy())(add)
    plain = tool(add)
    wrapped = tool(boxed)

    assert wrapped.spec.name == plain.spec.name
    assert wrapped.spec.description == plain.spec.description
    assert wrapped.spec.parameters == plain.spec.parameters


def test_tool_defined_in_main_script_runs_in_sandbox(tmp_path: Path) -> None:
    """回归:脚本直跑时工具 `__module__` 是 `__main__`,worker 需重放主模块再按坐标定位。

    pytest 下测试模块名不是 `__main__`,单测形态永远踩不到这个坑——必须用
    子进程端到端复刻「python app.py 直跑」的真实使用形态(multiprocessing spawn
    同款纪律:宿主脚本顶层 import-only,副作用收进 main guard)。
    """
    script = tmp_path / "host_app.py"
    script.write_text(
        "import sys\n"
        "from mainspring.tool import tool\n"
        "from mainspring.types import ToolCall\n"
        "from mainspring_sandbox import SandboxPolicy, sandboxed\n"
        "\n"
        "@tool\n"
        "@sandboxed(SandboxPolicy())\n"
        "def double(x: int) -> int:\n"
        '    """加倍。"""\n'
        "    return x * 2\n"
        "\n"
        "async def run() -> int:\n"
        "    result = await double.execute(\n"
        '        ToolCall(id="c1", name="double", arguments="{\\"x\\": 21}")\n'
        "    )\n"
        '    return 0 if (not result.is_error and "42" in result.content) else 1\n'
        "\n"
        'if __name__ == "__main__":\n'
        "    import asyncio\n"
        "    sys.exit(asyncio.run(run()))\n",
        encoding="utf-8",
    )
    proc = subprocess.run(  # 用例素材:端到端跑宿主脚本,内部还会 spawn worker
        [sys.executable, str(script)], capture_output=True, text=True, timeout=120
    )

    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


# ------------------------------------------- T9-1 引擎抽象(ADR-014)


class _RecordingEngine:
    """鸭子类型引擎:记录调用并返回哨兵,验证装饰器只认 Protocol 不认具体类。"""

    def __init__(self, result: str = "custom:ok") -> None:
        self.result = result
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.available_calls = 0

    def check_available(self) -> None:
        self.available_calls += 1

    def execute(
        self,
        func: Callable[..., Any],
        kwargs: dict[str, Any],
        policy: SandboxPolicy,
    ) -> Any:
        self.calls.append((func.__name__, kwargs))
        return self.result


class _UnavailableEngine(_RecordingEngine):
    """注册期能力探测失败:模拟平台缺 bwrap / seatbelt。"""

    def check_available(self) -> None:
        raise UnsupportedEngine("本机无 bwrap,不可静默降级")


class _FailingEngine(_RecordingEngine):
    """执行期故障:装饰器不得吞掉引擎抛出的异常。"""

    def execute(
        self,
        func: Callable[..., Any],
        kwargs: dict[str, Any],
        policy: SandboxPolicy,
    ) -> Any:
        raise SandboxError("engine 故障")


async def test_explicit_default_engine_matches_implicit() -> None:
    """不传 engine 与显式传 SubprocessEngine 行为逐字一致(0.1.0 兼容性)。"""
    assert isinstance(SubprocessEngine(), SandboxEngine)  # runtime_checkable Protocol
    implicit = tool(sandboxed(SandboxPolicy())(add))
    explicit = tool(sandboxed(SandboxPolicy(), engine=SubprocessEngine())(add))
    arguments = '{"a": 4, "b": 5}'

    a = await implicit.execute(ToolCall(id="c1", name="add", arguments=arguments))
    b = await explicit.execute(ToolCall(id="c1", name="add", arguments=arguments))

    assert not a.is_error and not b.is_error
    assert a.content == b.content
    assert "9" in a.content


async def test_custom_engine_receives_call_and_keeps_signature() -> None:
    """注入自定义引擎:只走 Protocol 三个方法,同签名 / schema 承诺不变。"""
    recorder = _RecordingEngine()
    boxed = tool(sandboxed(SandboxPolicy(), engine=recorder)(add))

    result = await boxed.execute(ToolCall(id="c1", name="add", arguments='{"a": 2, "b": 3}'))

    assert not result.is_error and "custom:ok" in result.content
    assert recorder.available_calls == 1  # 注册期探测一次,不是每次调用
    assert recorder.calls == [("add", {"a": 2, "b": 3})]
    assert boxed.spec.name == tool(add).spec.name
    assert boxed.spec.parameters == tool(add).spec.parameters


def test_unavailable_engine_fails_at_registration() -> None:
    """硬需求缺在发请求前:注册期(装饰工厂调用时)即报错,不静默降级。"""
    with pytest.raises(UnsupportedEngine, match="不可静默降级"):
        sandboxed(SandboxPolicy(), engine=_UnavailableEngine())


def test_engine_failure_is_not_swallowed() -> None:
    """引擎执行期异常原样上抛,装饰器不吞、不伪装成工具结果。"""
    wrapped = sandboxed(SandboxPolicy(), engine=_FailingEngine())(add)
    with pytest.raises(SandboxError, match="engine 故障"):
        wrapped(a=1)


# -------------------------------- T9-2 强隔离引擎(命令拼装 + 能力守卫)


def test_bwrap_unavailable_outside_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    """平台能力守卫:非 Linux 注册期即报错,不静默降级到用户态引擎。"""
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(UnsupportedEngine, match="需要 Linux"):
        sandboxed(SandboxPolicy(), engine=BwrapEngine())


def test_seatbelt_unavailable_outside_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    """平台能力守卫:非 macOS 注册期即报错。"""
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(UnsupportedEngine, match="需要 macOS"):
        sandboxed(SandboxPolicy(), engine=SeatbeltEngine())


def test_bwrap_command_translates_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """策略翻译:只读代码区 / 可写白名单 / 禁网 / env 白名单 / 同一 worker。"""
    monkeypatch.setattr(bwrap_mod, "_read_roots", lambda: ("/usr", "/opt/py"))
    monkeypatch.setenv("SANDBOX_TEST_TOKEN", "secret-value")
    policy = SandboxPolicy(
        paths=("/workspace",),
        allow_network=False,
        env_allowlist=("SANDBOX_TEST_TOKEN",),
    )

    argv = BwrapEngine().command({}, policy)
    triples = [argv[i : i + 3] for i in range(len(argv) - 2)]

    assert argv[0] == "bwrap"
    assert ["--ro-bind", "/usr", "/usr"] in triples
    assert ["--ro-bind", "/opt/py", "/opt/py"] in triples
    assert ["--bind", "/workspace", "/workspace"] in triples
    assert ["--setenv", "SANDBOX_TEST_TOKEN", "secret-value"] in triples
    assert "--unshare-net" in argv
    assert "--clearenv" in argv
    assert argv[-4:] == ["--", sys.executable, "-m", "mainspring_sandbox.worker"]


def test_bwrap_network_enabled_omits_unshare_net(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """allow_network=True 不做 net namespace 隔离;布尔策略只有全禁/全放二值。"""
    monkeypatch.setattr(bwrap_mod, "_read_roots", lambda: ("/usr",))
    argv = BwrapEngine().command({}, SandboxPolicy(allow_network=True))
    assert "--unshare-net" not in argv


def test_seatbelt_profile_translates_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seatbelt profile:deny default + 写白名单 + 禁网,命令末尾仍是同一 worker。"""
    monkeypatch.setattr(seatbelt_mod, "_read_roots", lambda: ("/usr/lib",))
    policy = SandboxPolicy(paths=("/workspace",), allow_network=False)

    argv = SeatbeltEngine().command({}, policy)
    profile = argv[2]

    assert argv[:2] == ["sandbox-exec", "-p"]
    assert "(deny default)" in profile
    assert '(subpath "/usr/lib")' in profile
    assert '(allow file-write* (subpath "/tmp") (subpath "/private/tmp")' in profile
    assert '(subpath "/workspace")' in profile
    assert "(deny network*)" in profile
    assert argv[-3:] == [sys.executable, "-m", "mainspring_sandbox.worker"]
    opened = SeatbeltEngine().command({}, SandboxPolicy(allow_network=True))
    assert "(allow network*)" in opened[2]


def test_strong_engine_reuses_shared_frame_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """强隔离引擎只换启动命令:应答帧 / 观测面 / 错误收口仍走同一 `_exchange`。

    mock 掉 Popen(不真起 bwrap),验证 BwrapEngine.execute 拿到 ok 帧后返回结果、
    且不留下残留 worker——与平台是否具备 bwrap 无关,是引擎抽象的契约证明。
    """

    class _FakeProc:
        returncode = 0

        def __init__(self, command: list[str], **kwargs: Any) -> None:
            self.command = command

        def communicate(
            self, input: bytes | None = None, timeout: float | None = None
        ) -> tuple[bytes, bytes]:
            assert json.loads((input or b"{}").decode("utf-8"))["v"] == 1
            return b'{"ok": true, "result": 42}\n', b""

    monkeypatch.setattr(engine_mod.subprocess, "Popen", _FakeProc)
    result = BwrapEngine().execute(add, {"a": 1}, SandboxPolicy())
    assert result == 42
    assert not _live_workers
