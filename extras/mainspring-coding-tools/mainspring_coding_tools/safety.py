"""安全总闸 SafetyPolicy(T10-6):路径白名单 / 危险命令表 / 审批默认值。

分散在各工具里的安全判断收口到一处,单点可信:

- ``project_root`` 白名单:一律拒绝根外路径;先 ``resolve()`` 再判定,
  ``..`` 穿越、符号链接、绝对路径三种逃逸形态全覆盖;
- ``dangerous_patterns``:删除类 / 网络提权类 / 环境写类命令模式表,
  命中即 deny(不可由 yaml 关闭,只有审批开关可配);
- ``approve_writes`` / ``approve_commands``:读默认放行、写与执行默认
  ``require_approval``,经 core 的 ``PermissionHook`` 风格裁决进 Runner 挂起;
- **fail-closed**:安全组件自身抛异常一律按 deny 处理,绝不 fail-open;
  与 core 的 ``HookPipeline.pre`` / ``GuardrailPipeline._evaluate`` 同纪律;
- 配置不另发明配置面:策略经 core.config 的 yaml 插值机制装配,
  版本随快照留痕,审计可回溯。

组合形态:文本两阶段检查走 ``Guardrail``(输入 / 输出),行为裁决走
``Hook.pre_tool_use``(allow / deny / require_approval 三态)。本模块只产出
策略对象与两个适配器,不重编排 Runner 循环(M1 红线:循环体冻结)。
"""
