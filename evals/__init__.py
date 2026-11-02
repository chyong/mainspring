"""评测装置(T3-10):用例加载 / 跑分 / 报告渲染,验「框架 + 模型 + prompt」的组合表现。

与 tests/ 的分工:tests 用 TestModel 逐点验「框架行为是否正确」;本包验真实模型在
给定 prompt 与工具描述下能不能完成任务。确定性由两条路保证:golden(功能集)回放
录制夹具,CI 全程零 API;adversarial(对抗集)直接脚本化模型输出,不碰网络也不碰夹具。

模块分工:
- harness:用例模型、Agent 装配、逐用例判定、报告渲染与快照对比;
- run_eval:CLI 入口,四种跑法(replay / live / 录制 / 基线对比)与退出码见其 docstring。

从仓库根跑:`uv run python -m evals.run_eval --mode replay`;golden 用例缺夹具会明确
报错,先用 `--mode live --record` 录制(需要真实模型,见 run_eval 的用法说明)。
"""
