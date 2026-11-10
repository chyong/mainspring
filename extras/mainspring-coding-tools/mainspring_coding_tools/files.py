"""文件读 / 写工具(T10-2 的 read_file、T10-3 的 write_file / edit_file)。

设计不变量:

- **路径一律先过 SafetyPolicy**:项目根白名单 + ``Path.resolve()`` 消解 ``..`` /
  符号链接 / 绝对路径,根外一律拒绝;路径校验不是工具各自的可选步骤。
- **UTF-8 显式声明**:``read_text(encoding="utf-8")`` / ``write_text(encoding="utf-8")``,
  Windows 中文路径与中文内容都是验收项,不靠系统 locale 碰运气。
- **read_file 输出结构化**::

      {"path": "core/runner.py", "lines": [{"n": 1, "text": "..."}],
       "start": 1, "end": 80, "total_lines": 1503, "truncated": true}

  ``LINE→内容`` 只是给人看的文本投影;大文件截断必须带 ``truncated`` 标志,
  不能悄悄丢行。
- **write / edit 产出 diff payload**:改动前后全文 + unified diff 文本 + 涉及文件,
  冻结格式(``payload_version``)后 M11 前端直接消费,不允许前端自行 diff 计算。
- **edit 优先于整文件重写**:``old_string`` 不唯一即拒绝并要求附更多上下文,
  ``replace_all`` 显式开启才批量替换;编码 persona 提示词配套引导(T10-7)。
- 错误路径(文件不存在 / 只读 / 路径越界 / old_string 歧义)一律回填
  ``is_error=True`` 的 ToolResult,由 core 工具执行管道收口,不向 run 抛异常。

用法示例(T10-2 之后)::

    from mainspring_coding_tools.files import read_file
    agent = Agent(..., tools=[read_file])
"""
