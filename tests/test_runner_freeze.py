"""M1 红线守卫:Runner 循环体冻结(新能力走注册与事件,不改循环)。

两条断言:

1. **行数上限**:`Runner._loop` 源码 ≤100 行——循环一旦膨胀,说明新能力被塞进了循环体;
2. **源码快照**:循环函数源码的 sha256 固定;任何一行改动都会红,迫使改动者显式确认
   「这次确实要动循环」,而不是顺手在热路径里加个 if。

快照取**源文本**而不是 `ast.dump`:后者的形状随解释器版本变化(3.12 起 `FunctionDef`
多了 `type_params` 字段),同一份源码在 3.11 与 3.12 上算出不同摘要,守卫会在 CI 的
Python 矩阵里假红。文本摘要与解释器版本无关,「改一行就红」的力度不打折。

更新方式(只有评审通过才允许):跑 `python -c "..."` 打印新摘要,连同改动原因一起改
本文件;否则保持原值。HITL / 压缩 / 预算 / 并行工具全部落在这条线之外,靠 Hook 管道、
事件与 `_RunState` 扩展点接入。
"""

from __future__ import annotations

import hashlib
import inspect
import textwrap

from mainspring.runner import Runner

# 2026-10-31 T5-4 红线复检时冻结;此前最后一次结构性改动是 T1-6 预留挂起点。
# 2026-11-02 摘要更新:全库注释优化重写了 _loop 的 docstring(代码零改动,摘要随之变化);
# 结构本身未动。
# 2026-12-06 口径改为源文本摘要:原 AST 摘要只在 3.12 上成立,3.11 / 3.13 / 3.14 的
# CI 格全部假红(ast.dump 随版本增删字段);源码本身未动。
LOOP_SOURCE_DIGEST = "b8ef7412fcb7e844"
MAX_LOOP_LINES = 100


def _loop_source() -> str:
    return textwrap.dedent(inspect.getsource(Runner._loop))


def test_loop_body_has_a_hard_line_limit() -> None:
    """循环函数 ≤100 行:超出即说明新能力长进了循环体,应改为 Hook / 事件 / 扩展点。"""
    lines = [line for line in _loop_source().splitlines() if line.strip()]
    assert len(lines) <= MAX_LOOP_LINES, f"Runner._loop 已 {len(lines)} 行,超过 {MAX_LOOP_LINES}"


def test_loop_structure_is_frozen() -> None:
    """源码快照:摘要必须与冻结值一致,任何改动都要显式确认。"""
    source = _loop_source()
    assert "while True:" in source, "取值对象不是循环函数,源码快照失效"
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]
    assert digest == LOOP_SOURCE_DIGEST, (
        f"Runner._loop 源码已变化(当前 {digest})。若确属评审通过的改动,"
        f"请更新 tests/test_runner_freeze.py 的 LOOP_SOURCE_DIGEST 并在提交信息里写明原因"
    )
