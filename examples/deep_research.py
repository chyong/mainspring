"""T5-2 示例:深度研究(子 agent 委托 + 长会话压缩)。

场景:研究主管把一个题目拆成三个子问题,每个子问题交给独立的「资料研究员」agent
(agents-as-tools 委托),最后综合成一份简报。

两件事各落在哪:
    - 子 agent:`agent_as_tool(researcher)` 把专家封装成工具。专家有独立的新鲜会话、
      只带自己的 `kb_search` 工具面;结论以普通工具结果回填主线,父 run 通过
      `parent_run_id` 记录父子关系,用量归集到 workflow 根。
    - 长会话压缩:主管声明 `context_policy`。三个子问题的检索原文不断堆进请求视图,
      超过窗口预算后先截断超长工具结果、仍超阈值才摘要旧轮次。压缩只作用于**请求
      视图**,会话原文一字不改。

运行(零 API 成本,回放已提交的真实模型响应):
    uv run python examples/deep_research.py                 # 默认 replay
    uv run python examples/deep_research.py --mode live     # 本机 Ollama 真跑
    uv run python examples/deep_research.py --mode record   # 真跑并重录夹具

复用为脚手架:把 `kb_search` 换成语料 / 向量库检索,`researcher` 换成你的领域专家,
主管的 `context_policy` 按线上窗口调阈值即可;replay / live / record 三档不用改。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from mainspring import Agent, Runner, tool
from mainspring.context import ContextPolicy
from mainspring.model import ChatModel, ModelProfile
from mainspring.providers.ollama import create_model
from mainspring.testing import (
    RecordingModel,
    ReplayModel,
    load_fixture,
    new_fixture,
    save_fixture,
)
from mainspring.types import RunEvent
from mainspring_workflow import Workflow, agent_as_tool

PROVIDER = "ollama"
MODEL = "qwen3:14b"
CASE = "deep_research"
FIXTURE = Path(__file__).with_name("fixtures") / f"{CASE}.json"

# 演示用小窗口:真实模型窗口动辄 128k,不缩小就看不到压缩。换真机时按 Profile 实际窗口调。
WINDOW = 1200
PROFILE = ModelProfile(
    model=MODEL,
    context_window=WINDOW,
    supports_tools=True,
    supports_json="json_object",
)

PROMPT = (
    "请研究「Agent 记忆方案」并写一份 200 字内的中文简报。"
    "分别研究三个子问题,每个都必须调用 research 工具:"
    "1) 短期记忆(会话窗口)怎么裁剪;"
    "2) 长期记忆(SQLite / 向量库)怎么选型;"
    "3) 压缩摘要会不会丢断言。"
    "最后调用 read_doc 读取「附录:记忆方案选型清单」全文,再写简报。"
)

_KB: dict[str, str] = {
    "短期记忆": (
        "短期记忆的裁剪有三条常见做法:按轮次保留最近 N 轮、按 token 预算截断、按语义边界"
        "分组。按轮次最直观,但工具循环里一整段历史可能只有一条 user 消息,会压不住窗口;"
        "按 token 预算能守住上限,却可能把一条完整的工具调用与结果拆开,形成非法历史;"
        "语义分组把 assistant(tool_calls) 与其后的 tool 结果绑在一起,是更稳的切点。"
        "结论:切点只能落在「轮次单元」起点,并且 system 常量区永不压缩。"
        "补充细节:压缩前先量 token,不要凭消息条数判断;每次压缩必须留最近 2 轮原文,"
        "否则模型会把当前问题也一起「摘要」掉。工具结果经常是历史里最长的一段,"
        "优先截断它而不是摘要整轮,因为决策信息通常只在头部结论与尾部数字里。"
        "若策略需要摘要旧轮次,摘要自身预算不应超过触发阈值的一半,否则压完仍超阈值。"
        "案例:一个 20 轮工具循环的会话,不压缩时第 6 次调用就越过 1200 token 窗口;"
        "压缩后请求峰值稳定在窗口预算附近,而会话原文长度一点没变。"
        "检查清单:是否只改请求视图、是否保留 system 常量区、是否把 assistant(tool_calls)"
        "与其后的 tool 结果成组保留、压缩后是否仍能通过工具链的格式校验。"
    ),
    "长期记忆": (
        "长期记忆的选型看访问模式而不是数据量。单进程、需要事务与跨进程读写的场景,SQLite"
        "足够:WAL 模式并发读、单写者,一条 (session_id, message_id) 唯一索引就能做幂等写。"
        "多实例、需要 TTL 与横向扩展时,Redis 的原子脚本与 hash tag 比关系库省事。"
        "需要语义检索、片段召回时才上向量库,并且只把「摘要 / 结论」写进去,原文留在对象存储。"
        "结论:先按访问模式选持久化,再按召回需求加检索层,不要一上来就向量库。"
        "补充细节:幂等写比「先查再写」更可靠——用唯一索引或 Lua 脚本把去重与追加做成"
        "一个原子操作,跨进程审批才不会出现两个写者。会话原文是不可变事实,压缩摘要只是"
        "请求视图;因此存储层不该保存摘要,否则崩溃恢复会被一份早期摘要永久锁死。"
        "选型时还要看运维成本:Postgres 的迁移与备份更成熟,Redis 的 TTL 更顺手。"
        "案例:客服系统需要跨进程审批,审批人可能在另一个进程里点「批准」;"
        "把挂起快照与待审批清单写进 SQLite,第二个进程读得到,批准后从同一条快照恢复,"
        "不重跑任何 Hook。若换成多实例部署,则把同一套写路径换成 Redis 原子脚本。"
        "检查清单:写入是否幂等、并发写是否有唯一赢家、快照是否带 agent 名以便恢复校验。"
    ),
    "压缩摘要": (
        "压缩摘要会不会丢断言,取决于摘要是「改写」还是「摘录」。模型改写更紧凑,但它可能把"
        "「用户要求用中文回答」改写成「用户提了语言偏好」——丢的不是字数而是约束。确定性"
        "摘录保留角色 + 首部文本 + 工具调用名与参数开头,至少保证原文里有的字还在前 N 个"
        "字符内,劣化可解释。摘要还必须有独立预算,否则逐条摘录会变成第二个窗口。"
        "结论:v1 用摘录不用改写;摘要预算不超过触发阈值的一半,超出就按条数均分额度。"
        "补充细节:摘要要保留角色、工具名与参数开头,因为「谁在什么条件下做了什么」"
        "往往就是后续轮次需要的断言;只保留自然语言正文会丢掉工具调用链。"
        "摘要不可逆,所以每步都应从会话原文重新计算请求视图,而不是在上一步摘要上叠加。"
        "评测压缩是否变傻,要同时看终答正确率与步数,不能只看 token 降了多少。"
        "案例:同一份 20 轮工具会话,不压缩请求涨到 5000 token,压缩后峰值 865、末段稳定 835;"
        "两条的会话原文长度相同,说明压缩没有改写存储,只改了发给模型的请求视图。"
        "检查清单:摘要里是否保留工具名与参数开头、是否每步从原文重算、是否记录了压缩前后"
        "token 与摘要条数(没有审计数字就无法判断「为什么这轮变傻」)。"
    ),
}


_APPENDIX = (
    "附录:记忆方案选型清单(内部文档 v3,逐条核对后归档)\n"
    "一、短期记忆:请求视图按 token 预算裁剪;切点落在轮次单元起点;"
    "assistant(tool_calls) 与其后的 tool 结果必须成组保留;system 常量区永不压缩;"
    "超长工具结果先截断(头部 70% + 尾部 30% + 取回句柄),仍超阈值才摘要旧轮次。\n"
    "二、长期记忆:单进程且需要事务选 SQLite(WAL + 唯一索引幂等写);"
    "多实例与 TTL 选 Redis(原子脚本 + hash tag);语义召回才加向量库,"
    "并且只存摘要与结论,原文留在对象存储;跨进程审批必须能从快照恢复。\n"
    "三、压缩摘要:确定性摘录优先,不做同义改写;摘要保留角色、工具名与参数开头;"
    "摘要自身预算不超过触发阈值的一半;每步从会话原文重算,不在上一次摘要上叠加。\n"
    "四、观测:context_compact 事件必须带 before_tokens / after_tokens /"
    "summarized_messages / truncated_tool_results;没有这四个数字,"
    "「为什么这一轮变慢或变傻」就无法复盘;压缩只影响请求视图,会话原文长度应保持不变。\n"
    "五、评测:同时看终答正确率、步数与 token 峰值;只盯 token 下降会把「压没了断言」"
    "误判成优化成功;长会话用例应覆盖工具循环(一整段历史里可能只有一条 user 消息)。\n"
    "六、边界:摘要不可逆,所以崩溃恢复与换模型重跑都从原文开始;"
    "handles 句柄 v1 仅在本次 run 内有效,跨 run 取回全文需要独立的全文存储。\n"
    "七、常见错误:把摘要写进 Session 存储(恢复时被早期摘要锁死);"
    "按 user 消息数而不是轮次单元切分(工具循环里永远不触发);"
    "在上一轮摘要上再摘要(劣化逐轮累积);摘要预算不设上限(压完仍超窗口)。\n"
    "八、落地顺序:先冻结 ContextPolicy 默认值,再补事件字段,最后接评测基线;"
    "任何改动都必须让「不压缩」与「压缩」两条路径产出同样的会话原文。\n"
    "(附录结束)"
)


@tool
def kb_search(query: str) -> str:
    """检索内部知识库,返回与 query 最相关的一段资料原文。"""
    for key, text in _KB.items():
        if key in query:
            return text
    return "未命中资料:" + query


@tool
def read_doc(section: str) -> str:
    """读取内部文档章节全文(这里故意返回超长文本,用于演示工具结果截断)。"""
    if "附录" in section:
        return _APPENDIX
    return f"未找到章节:{section}"


class EventLog:
    """收集示例关心的三类事实:委托调用、压缩前后 token、终态。"""

    def __init__(self) -> None:
        self.tool_calls: list[str] = []
        self.compactions: list[tuple[int, dict[str, object]]] = []
        self.finish: str | None = None

    async def emit(self, event: RunEvent) -> None:
        if event.type == "tool_call":
            self.tool_calls.append(str(event.payload.get("name")))
        elif event.type == "context_compact":
            self.compactions.append((event.step_id, dict(event.payload)))
        elif event.type == "run_finished":
            self.finish = str(event.payload.get("finish_reason"))  # 最后一个 = 主管 run


def _live_model() -> ChatModel:
    return create_model(MODEL, profile=PROFILE)


def _replay_model() -> ChatModel:
    fixture = load_fixture(FIXTURE)
    # strict=False:压缩会为超长工具结果发一个随机句柄(run 内有效),它进请求指纹,
    # 严格比对必然误报;本示例仍按录制顺序回放同一批响应,行为可复现。
    model = ReplayModel(fixture, strict=False)
    # 回放侧按录制时的模型画像重建(窗口 1200):否则压缩阈值与录制时对不上,
    # 请求视图会漂移,回放出来的对话就不是录制时的对话。
    model.profile = PROFILE
    return model


def build_agents(model: ChatModel) -> tuple[Agent, Agent]:
    researcher = Agent(
        name="researcher",
        instructions=(
            "你是资料研究员。对每个子问题调用一次 kb_search;把检索到的原文完整带回,不要摘要或改写。"
        ),
        model=model,
        tools=[kb_search],
        max_turns=4,
    )
    lead = Agent(
        name="research-lead",
        instructions=(
            "你是研究主管。把用户给的每个子问题都交给 research 工具,不要自己回答;"
            "收齐结论后调用 read_doc 读取附录全文,最后写一份 200 字内的中文简报。"
        ),
        model=model,
        tools=[
            agent_as_tool(researcher, name="research", description="委托资料研究员查子问题"),
            read_doc,
        ],
        # 阈值按演示窗口定:1200 x 0.8 = 960 token 触发线;附录全文远超 600 字符,
        # tool_result_max_chars 压小是为了让「截断超长工具结果」一定演示得到
        context_policy=ContextPolicy(
            compact_threshold=0.8,
            keep_recent_turns=1,
            tool_result_max_chars=600,
        ),
        max_turns=6,
    )
    return lead, researcher


async def run(mode: str) -> int:
    fixture = None
    if mode == "replay":
        model = _replay_model()
    else:
        model = _live_model()
        fixture = new_fixture(provider=PROVIDER, model=MODEL, case=CASE)
        model = RecordingModel(model, fixture)

    sink = EventLog()
    runner = Runner(sink=sink)
    lead, _researcher = build_agents(model)
    workflow = Workflow(name="deep-research", runner=runner)
    # 只有主管直接注册进 workflow:researcher 经 agent_as_tool 变成主管的工具,
    # 对 workflow 不可见;父子关系由框架经 parent_run_id 记录,用量归集到根
    workflow.add_agent(lead)
    result = await workflow.run(PROMPT)

    print("== 委托调用 ==")
    for name in sink.tool_calls:
        print(f"  {name}")
    print(f"子 run: {len(result.agent_run_ids)} 个 · 归集用量: {result.usage.model_dump()}")

    print("\n== 上下文压缩 ==")
    if not sink.compactions:
        print("  (本次未触发压缩:说明请求视图仍在预算内)")
    for step, payload in sink.compactions:
        print(
            f"  step {step}: {payload.get('before_tokens')} → {payload.get('after_tokens')} token"
            f" · 摘要 {payload.get('summarized_messages')} 条"
            f" · 截断工具结果 {payload.get('truncated_tool_results')} 条"
        )

    print("\n== 简报 ==")
    print(result.output)
    print(f"\nfinish_reason={sink.finish}")

    if mode == "record" and fixture is not None:
        save_fixture(fixture, FIXTURE)
        print(f"\n夹具已写入 {FIXTURE}({len(fixture.interactions)} 次模型调用)")
    return 0 if sink.finish == "stop" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="深度研究示例(子 agent + 长会话压缩)")
    parser.add_argument(
        "--mode",
        choices=["replay", "live", "record"],
        default="replay",
        help="replay=回放夹具(零 API,CI 用);live=真机;record=真机并重录夹具",
    )
    args = parser.parse_args()
    return asyncio.run(run(args.mode))


if __name__ == "__main__":
    sys.exit(main())
