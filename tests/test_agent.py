"""T1-6:Agent 声明层——纯配置对象 + Skill 协议,不携带运行时状态。

Agent 只回答「用什么模型、挂什么工具、带什么技能」,执行全部交给 Runner
(§2.1 的声明 / 执行分离)。由此三条不变量:

1. 默认值在构造期定死(max_turns=20、tools / system_sources 为空列表),model 存引用
   不拷贝——Runner 事后写 model.calls 这类状态时,业务侧持有的必须是同一实例;
2. SystemFragmentSource(T7-1 正名,原 SkillSource)是 runtime_checkable Protocol:
   任何实现 resolve(ctx) 的对象即可当片段源用,不要求继承框架基类;
3. model 字段经 pydantic 校验:非 ChatModel 在构造期即 ValidationError,
   错误配置不许拖到第一次 run 才炸。
"""

import pytest
from mainspring.agent import Agent, StaticSkill, SystemFragmentSource
from mainspring.model import TestModel
from mainspring.types import RunContext, Usage
from pydantic import ValidationError


def test_agent_defaults_and_fields() -> None:
    """默认值构成声明层的公共基线;显式传参按字段覆盖。"""
    model = TestModel([])
    agent = Agent(name="demo", instructions="sys", model=model)
    assert agent.model is model
    assert agent.tools == []
    assert agent.system_sources == []
    assert agent.model_settings is None
    assert agent.max_turns == 20

    explicit = Agent(name="demo", instructions="sys", model=model, max_turns=3)
    assert explicit.max_turns == 3


async def test_static_skill_resolves_text() -> None:
    """Protocol 鸭子类型:isinstance 只验方法存在,resolve 按契约返回片段列表。"""
    skill = StaticSkill(name="static", text="片段")
    assert isinstance(skill, SystemFragmentSource)  # runtime_checkable Protocol
    assert skill.name == "static"

    ctx = RunContext(run_id="r1", deps=None, usage=Usage())
    assert await skill.resolve(ctx) == ["片段"]


def test_agent_rejects_non_model() -> None:
    """model 字段类型校验是声明层的防线:任意对象构造期即拒,不留到运行期。"""
    with pytest.raises(ValidationError):
        Agent(name="demo", instructions="sys", model=object())  # type: ignore[arg-type]
