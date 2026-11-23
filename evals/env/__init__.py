"""E2 端态预言机(env):写操作验系统终态,不验嘴上说什么。

tau-bench 的核心设计(方案C 接口三):业务后端 = Python 对象,工具调用 = 方法调用,
评分 = 对话结束后比对业务终态——「说已退款」和「真退了款」是两回事,只看文本,
「嘴上说订了票」也能过。env 只对声明了 end_state 的 case 生效(见 E2-2),
不改变既有 golden/adversarial/boundary 的执行路径。
"""

from evals.env.base import EndStateEnv
from evals.env.retail import RetailEnv

__all__ = ["EndStateEnv", "RetailEnv"]
