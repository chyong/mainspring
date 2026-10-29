"""mainspring-workflow:图编排外挂(实现由 T4-2 落地,L 级硬骨头)。

规划:条件节点、并行 fan-out + reducer 汇聚、supervisor、agents-as-tools 与 handoff;
复用 core 的 Session / Hook / Tracing,不自建第二套;子 agent run 带 parent_run_id,
Usage 沿链归集到根 run(§2.4)。先做 agents-as-tools(委托取结果),再做 handoff(控制权转移)。
"""
