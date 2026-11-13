# 附件上传与长文本处理

聊天框支持上传文件,服务端解析成文本后交给模型读。这一页说清:哪些格式能读、
读不出来时给什么信号、超大文本怎么才能真的读完。

## 1. 链路

```
浏览器选文件 → POST /uploads(多文件,单文件 ≤ 10MB)
             → 落盘 <root>/uploads/<name>(原件,原样保留)
             → 应用端解析出 <name>.parsed.txt(UTF-8 副本)
             → 响应回 text_path / readable / chars / reason
浏览器把 [附件: <text_path>] 拼进消息 → 模型 read_file 读副本
```

解析发生在 **apps 层**(`mainspring_server/parsing.py`),core 与编码工具零改动;
原件不删不改,人工核对与下载看它。

## 2. 支持的类型

| 类型 | 处理 | 说明 |
|---|---|---|
| `.txt` `.md` `.csv` `.json` `.yaml` `.log` 及常见源码后缀 | 编码探测后转 UTF-8 | UTF-16 BOM → UTF-8 → GB18030;GBK 中文不再变 `��` |
| `.pdf` | pypdf 抽文本层 | 无文本层(扫描件)回 `readable=false`,原因写明需要 OCR |
| `.docx` | python-docx 抽段落 + 表格 | 表格行按制表符拼 |
| `.xlsx` | openpyxl 逐 sheet 抽行 | 每段以 `# sheet: <名>` 起头,单元格用制表符分隔 |
| `.doc` `.xls` `.ppt` `.pptx` | 不支持 | 回「另存为 .docx / .xlsx / PDF」的可执行建议 |
| 图像 / 音视频 / 压缩包 / 可执行文件 | 不支持 | 图像需要多模态视觉通道;压缩包不解(防解压炸弹) |

上传响应逐文件给:

```json
{"name": "gbk.txt", "path": "uploads/gbk.txt", "size": 115,
 "kind": "text", "readable": true, "encoding": "gb18030",
 "text_path": "uploads/gbk.txt.parsed.txt", "chars": 72,
 "truncated": false, "reason": null}
```

不可解析的类型 `readable=false`、`text_path=null`、`reason` 是人话原因。
前端据此把该附件从消息头剔除并提示用户——**不让模型读到乱码还以为读到了内容**。

## 3. 超大文本怎么读

先说物理事实:模型窗口是硬上限,一份 50 万字的文档不可能整篇进上下文。
可行路径只有三条,**框架默认走前两条**:

1. **检索优先**:先 `grep` 定位,再 `read_file` 只读相关的行窗口。这是最省的路径。
2. **分段读全**:`read_file` 单次受 payload 预算约束(16000 字符),截断时回
   `next_start_line`,并在可读投影末尾写明「还有 N 行未读、必须继续读、读完前不要下结论」。
   逐段读到 `total_lines` 即等于读全文。
3. 压缩与摘要:`agent.context` 的 `compact_threshold` 触发历史压缩,
   只改请求视图、`Session` 原文不动。

配套的两个数字必须对齐,否则会静默出错:

| 配置 | 位置 | 说明 |
|---|---|---|
| `model.context_window` | `mainspring.yaml` | 按服务端**实测**窗口声明;声明偏小 → 压缩过早、工具结果被砍;偏大 → 压缩不触发而服务端静默截断(实测 Ollama 超限保尾部丢头部) |
| `agent.context.tool_result_max_chars` | `mainspring.yaml` | 必须 ≥ `read_file` 的 payload 预算(16000),否则单段读结果会被头尾截断,续读提示一起丢 |

`tests/test_coding_read_tools.py` 有一条用例把这两个数字的耦合钉死,改一个忘了另一个会红。

## 4. 已知限制

- 扫描件 PDF 不做 OCR(要 OCR 请自行转文本后上传);
- 旧二进制 Office 格式(`.doc` / `.xls` / `.ppt`)不解析;
- 图像不进上下文(需要 core 的多模态 Part 支持,当前只支持文本消息);
- 解析产物上限 400 万字符,超出置 `truncated=true`,不假装全文已解析;
- 真正数倍于窗口的文档,答案来自检索与局部读,**不是**「整篇喂进去」——
  要整篇摘要请等 map-reduce 版本。
