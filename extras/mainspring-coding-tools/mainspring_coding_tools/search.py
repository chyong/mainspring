"""只读检索工具(T10-2 的 glob / grep)。

设计不变量:

- **纯 Python 实现,零第三方依赖**:glob 走 ``pathlib`` 模式匹配、grep 走 ``re``
  + 逐行扫描;``rg`` 属 M12 之后的可选性能增强,不进默认路径(依赖红线 +
  跨平台一致性)。
- **结构化 payload**:glob 返回按修改时间排序的路径列表(带 ``truncated`` 标志),
  grep 返回 ``files_with_matches`` / ``content`` / ``count`` 三模式的命中列表
  (路径 + 行号 + 行文本 + 截断标志);文本表格只是投影。
- **路径先过 SafetyPolicy**:项目根外的路径与 glob 逃逸一律拒绝,
  符号链接指向根外时按解析后的真实路径判定。
- **错误回填而非抛错**:非法正则、不存在的根目录、二进制文件跳过等统一走
  ``is_error=True`` 的 ToolResult,让模型读到可自愈的原因后改参数重试。
- 扫描结果上限可配置,防止一次 grep 把整个上下文窗口吃光(与 core 的
  ``tool_result_max_chars`` 截断是两道互补防线)。

用法示例(T10-2 之后)::

    from mainspring_coding_tools.search import glob, grep
    # grep(pattern="class Runner", mode="content", file_glob="*.py")
"""
