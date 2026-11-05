"""T8-1 沙箱执行外挂契约用例。

口径(ADR-013):契约只守「通用子进程 + 墙钟 + terminate」最低公共线;
prlimit / seccomp / Job Object / docker 平台强化按能力探测提供,无环境不测、
不假装通过。本文件里的工具函数全部是**模块级**定义——worker 按引用 pickle
导入,闭包 / lambda 进不了沙箱(这正是注册期显式报错的用例素材)。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from mainspring.tool import tool
from mainspring.types import ToolCall
from mainspring_sandbox import SandboxError, SandboxPolicy, sandboxed
from mainspring_sandbox.decorator import _live_workers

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
    """回归:脚本直跑时工具 `__module__` 是 `__main__`,worker 需重建主模块再 unpickle。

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
