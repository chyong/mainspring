"""T10-9:端到端验收脚本进 CI 回放轨,防示例腐化(M7「示例实跑进验收」纪律)。

``examples/coding_e2e_demo.py`` 本身用 ``--record`` 重录夹具并做双轨比对;
本文件让默认回放轨与断电恢复轨进 pytest,保证「改了工具 / 提示词 / 装配」
会当场红,而不是等有人手动跑 demo 才发现。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from mainspring.testing import ReplayModel, load_fixture

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples" / "fixtures" / "coding_e2e.json"

EXPECTED_TOOLS = [
    "todo_add",
    "glob",
    "grep",
    "read_file",
    "edit_file",
    "edit_file",
    "edit_file",
    "edit_file",
    "bash",
    "todo_update",
    "todo_list",
]


def test_recorded_fixture_is_complete() -> None:
    fixture = load_fixture(FIXTURE)
    assert fixture.schema_version == 2
    assert (fixture.provider, fixture.model, fixture.case) == (
        "testmodel",
        "scripted",
        "m9-e2e",
    )
    assert len(fixture.interactions) == 12  # 11 次工具响应 + 1 次终答
    assert fixture.interactions[0].request.tool_names  # 工具清单进指纹
    assert fixture.interactions[0].request.tools_digest
    assert fixture.interactions[0].response.message.tool_calls[0].name == "todo_add"


def test_replay_lane_reproduces_full_coding_motion(tmp_path: Path) -> None:
    """回放完整动线:多文件改码 + bash 真跑测试 + deny 后改道 + todo 贯穿。"""
    pytest.importorskip("mainspring_session_sqlite")
    pytest.importorskip("mainspring_sandbox")
    from examples.coding_e2e_demo import run_lane

    root = tmp_path / "replay"
    root.mkdir()
    fixture = load_fixture(FIXTURE)
    summary = asyncio.run(run_lane(root, ReplayModel(fixture, strict=False)))

    assert summary["tool_names"] == EXPECTED_TOOLS
    assert summary["decisions"] == ["deny", "approve", "approve", "approve", "approve"]
    assert "def hello(name):" in summary["greeting"]
    assert "from greeting import hello" in summary["app"]
    assert 'return hello("mainspring")' in summary["app"]
    assert "已把 greet 改名为 hello" in summary["final_text"]


def test_resume_lane_restores_cancelled_snapshot(tmp_path: Path) -> None:
    """中断 → cancelled 快照 → 全新 Runner resume 续跑,事件流带 resumed 标记。"""
    pytest.importorskip("mainspring_session_sqlite")
    pytest.importorskip("mainspring_sandbox")
    from examples.coding_e2e_demo import run_resume_lane

    root = tmp_path / "resume"
    root.mkdir()
    outcome = asyncio.run(run_resume_lane(root))

    assert outcome["snapshot_status"] == "cancelled"
    assert outcome["step_id"] >= 1
    assert outcome["resumed_events"][0] == "run_started"
    assert outcome["resumed_events"][-1] == "run_finished"
    assert "恢复" in outcome["final_text"]
