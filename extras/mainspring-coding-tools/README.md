# mainspring-coding-tools

编码智能体工具组(T10):读 / 写 / 编辑 / 搜索 / shell / 后台任务 / todo / 可选网页工具,
外加一个终端 REPL。除 core 外零额外运行时依赖。

## 安装

```bash
pip install mainspring-coding-tools
```

## 终端编码助手

```bash
mainspring-coder --root .
```

工具卡片、diff、写文件与执行命令前的 `y/n` 审批全在终端里;命令:`/new`、`/resume`、
`/model <name>`、`/quit`。独立入口使用内存会话与本机命令引擎;需要持久化与沙箱引擎时,
改用仓库 `examples/coding_cli.py` 的完整装配。

## 作为库使用

```python
from pathlib import Path
from mainspring_coding_tools import SafetyPolicy, build_coding_tools

tools = build_coding_tools(SafetyPolicy(root=Path.cwd()))
```

14 个工具:读写编辑、列目录、glob、grep、bash、后台任务状态与终止、todo、网页搜索与抓取。
所有有副作用的工具在注册了审批 Hook 时都会走审批链。

mainspring 工作区成员,与 [core](https://github.com/mainspring-dev/mainspring) 同源。MIT。
