# 本地验证环境(T0-5)

一套零 API 成本、随起随停的本地环境:Jaeger(链路)/ Redis / Postgres(会话后端)/ 本机 Ollama(模型端点)。只服务本机冒烟、演练与契约测试;**CI 不依赖这套环境**(CI 走录制回放,零网络)。

## 一键起停

```bash
docker compose up -d      # 起 jaeger + redis + postgres
docker compose down       # 停服务;redis-data / postgres-data 具名卷保留
```

查看状态与日志:

```bash
docker compose ps
docker compose logs -f jaeger
```

## 服务与端口

| 服务 | 容器 | 端口 | 用途 |
|---|---|---|---|
| jaeger all-in-one | mainspring-jaeger | 16686 UI / 4317 OTLP gRPC / 4318 OTLP HTTP / 14269 admin | 链路追踪(T4-4 导出目标) |
| redis 7.4 | mainspring-redis | 6379 | 会话后端(mainspring-session-redis) |
| postgres 16 | mainspring-postgres | 5432 | 会话后端(mainspring-session-postgres) |
| ollama(本机) | 宿主机进程 | 11434 | OpenAI 兼容模型端点 |

账号/密码统一为 `mainspring`(Redis `requirepass mainspring`;Postgres 用户/库/密码均 mainspring)。

## 健康检查

```bash
curl -sf http://localhost:14269/                 # jaeger 健康(镜像内无 shell,宿主机 curl 验证)
docker compose ps                                # redis / postgres 健康(自带 healthcheck)
curl -sf http://localhost:16686/api/services     # jaeger UI API
```

`docker compose up -d` 后 redis / postgres 约 5 秒转 healthy;jaeger 无 healthcheck(镜像不含 shell),用宿主机 curl 探测 14269。

## 实测记录(2026-10-30)

| 验收项 | 实测结果 |
|---|---|
| 一键起停 | `docker compose up -d` 三服务全部 Started;`down` 后容器与网络全移除 |
| 数据卷保留 | `down` → `up` 后 `mainspring_redis-data` / `mainspring_postgres-data` 仍在;redis key `t0-5:probe` 与 postgres 表 `t05_probe` 跨重启读到 `ok` |
| Jaeger | 14269 admin / 16686 UI API 均 200 |
| Redis 7.4 | 需密码 `mainspring`;PONG + set/get 通过 |
| Postgres 16.15 | 用户/库/密码均 `mainspring`;建表/插入/查询通过 |
| Ollama 端点 | `GET /v1/models` 返回 7 个模型(其中可对话 5 个),200 |
| 工具调用 | qwen3:14b 非流式返回 `finish_reason=tool_calls`,`arguments` 为完整 JSON,6.2s |
| 流式 | SSE 帧结构标准、含 `[DONE]`;19 帧正常分片 |
| CI 隔离 | `.github/workflows/ci.yml` 全文无 docker / compose / redis / postgres / jaeger / 11434 引用,CI 零依赖本环境 |

## Ollama 模型

本机(2026-10-30)已具备 7 个模型,对话模型 5 个,满足「主力 + 备用 ≥2」:qwen3:14b(主力)、deepseek-r1:14b(备用 / reasoning)、qwen3.5:9b、deepseek-coder-v2:16b、minicpm-v(视觉,T3-9 发图冒烟可用);另 bge-m3、qwen3-embedding:0.6b 为向量模型,不计入对话门槛。

```bash
bash scripts/pull_models.sh --verify   # 零下载,只校验是否满足 ≥2 对话模型
bash scripts/pull_models.sh            # 补齐缺失模型(已存在的自动跳过,不重复下载)
ollama list                            # 确认模型清单
```

脚本默认清单为轻量 8B 组(qwen3:8b / llama3.1:8b / deepseek-r1:1.5b,新机器首次约 10GB);本机已有大模型时用 `OLLAMA_MODELS="qwen3:14b deepseek-r1:14b" bash scripts/pull_models.sh` 覆盖清单,已有模型全部跳过、零下载。

框架侧按 OpenAI 兼容方言直连 `http://localhost:11434/v1`(无需 API key)。本机未装 Ollama 时,启用 compose 中注释掉的 `ollama` 服务块并重新拉模型。

## 本地方言差异(T1-4 实现输入)

以下为 2026-10-30 对 Ollama OpenAI 兼容端点的实测结论,与云端厂商存在差异,写 `_openai_compat` 时按此处理:

| 差异点 | 实测表现 | 对 T1-4 的影响 |
|---|---|---|
| 思考内容字段名 | 流式 `delta` 里是 **`reasoning`**,不是各厂商的 `reasoning_content` | reasoning 映射表需把 `reasoning` 也列入别名,否则本地 thinking 内容丢失 |
| 流式 usage | 默认末帧**无 usage**;需传 `stream_options: {"include_usage": true}` | 不传则该路径拿不到 token 用量;传后末帧为 `choices: []` + usage,符合 OpenAI 的 usage 最终帧约定,聚合器需容忍空 choices 帧 |
| `/no_think` 抑制 | 对 qwen3:14b 经兼容层**未完全生效**,仍持续输出 thinking(计入 completion_tokens) | 本地 reasoning 冒烟要留足 max_tokens,否则被思考吃光、`finish_reason=length` |
| 工具调用 | 非流式正常返回 `tool_calls`(id / name / arguments 齐全) | 本地方言连通与基础工具调用可作 T1-4 零成本冒烟 |


**验证范围限定**(见 T0-5 注意):Ollama 只做「方言连通 + 基础工具调用」;其 function calling / JSON schema / reasoning 支持弱于云端,结构化输出(T3-4)与 reasoning 矩阵(T3-9)以云端真机为准,ModelProfile 对本地模型如实降级。
