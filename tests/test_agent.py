"""T1-6:Agent 声明 / SkillSource / StaticSkill。"""

import pytest
from mainspring.agent import Agent, SkillSource, StaticSkill
from mainspring.model import TestModel
from mainspring.types import RunContext, Usage
from pydantic import ValidationError


def test_agent_defaults_and_fields() -> None:
    model = TestModel([])
    agent = Agent(name="demo", instructions="sys", model=model)
    assert agent.model is model
    assert agent.tools == []
    assert agent.skills == []
    assert agent.model_settings is None
    assert agent.max_turns == 20

    explicit = Agent(name="demo", instructions="sys", model=model, max_turns=3)
    assert explicit.max_turns == 3


async def test_static_skill_resolves_text() -> None:
    skill = StaticSkill(name="static", text="片段")
    assert isinstance(skill, SkillSource)  # runtime_checkable Protocol
    assert skill.name == "static"

    ctx = RunContext(run_id="r1", deps=None, usage=Usage())
    assert await skill.resolve(ctx) == ["片段"]


def test_agent_rejects_non_model() -> None:
    with pytest.raises(ValidationError):
        Agent(name="demo", instructions="sys", model=object())  # type: ignore[arg-type]
