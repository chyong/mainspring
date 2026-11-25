"""配置装载与装配(T1-11;ADR-004 / §2.11 配置装配层)。

三段式:yaml → Config 纯数据模型 → 装配器 → 运行时对象(Agent / ChatModel / Runner)。

    Config 数据模型   零运行时实例,是 yaml 的唯一反序列化目标;extra="forbid" 拒绝未知字段
    ${VAR} 插值      解析后按字符串值替换;缺失变量立即报错并指明变量名与行号
    错误定位         yaml 解析 / 校验失败均给出来源、行号与字段路径(ConfigError)
    timedelta        wall_clock / approval_ttl 支持 ISO 8601 与 "90s" / "5m" / "1h30m" 简写
    装配器           build_model / build_agent / build_run_config / build_store /
                     build_sink / build_runner

yaml 解析依赖 PyYAML:core 基础依赖仍只 pydantic + httpx(T0-1 红线),PyYAML 作为
可选依赖 `mainspring[config]` 懒加载;缺失时报 MainspringError 并给出安装提示。
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)

from .agent import Agent
from .context import ContextPolicy
from .errors import ConfigError, UnsupportedCapability
from .model import ChatModel, ModelSettings, RetryPolicy
from .providers import (
    anthropic,
    baichuan,
    deepseek,
    gemini,
    glm,
    hunyuan,
    minimax,
    moonshot,
    ollama,
    openai,
    qwen,
    stepfun,
    volcengine,
)
from .providers.base import default_profile, lazy_import
from .runner import Runner
from .session import MemoryStore, RunCheckpoint, SessionStore
from .tool import Tool
from .tracing import ConsoleSink, TracingSink
from .types import RunConfig

__all__ = [
    "AgentConfig",
    "LangfuseConfig",
    "MainspringConfig",
    "McpConfig",
    "McpServerConfig",
    "ModelConfig",
    "ModelSettingsConfig",
    "RetryPolicyConfig",
    "RunSection",
    "SessionBackend",
    "SessionConfig",
    "TracingConfig",
    "WebSection",
    "build_agent",
    "build_model",
    "build_run_config",
    "build_runner",
    "build_sink",
    "build_store",
    "load_config",
    "load_config_file",
    "parse_duration",
]

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_UNIT_SECONDS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_SHORT_DURATION = re.compile(r"(\d+(?:\.\d+)?)([smhd])")
_ISO_DURATION = re.compile(
    r"P(?:(\d+(?:\.\d+)?)D)?(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?"
)


# ------------------------------------------------------------------ 时长解析


def parse_duration(value: Any) -> timedelta:
    """解析时长:timedelta 原样返回;数字按秒;ISO 8601 或 "90s"/"5m"/"1h30m" 简写。"""
    if isinstance(value, timedelta):
        return value
    if isinstance(value, bool):
        raise ValueError(f"无法解析时长:{value!r}")
    if isinstance(value, int | float):
        return timedelta(seconds=float(value))
    if not isinstance(value, str):
        raise ValueError(f"无法解析时长:{value!r}")
    text = value.strip()
    if not text:
        raise ValueError("时长不能为空")

    iso = _ISO_DURATION.fullmatch(text)
    if iso is not None:
        days, hours, minutes, seconds = (float(part) if part else 0.0 for part in iso.groups())
        if days == hours == minutes == seconds == 0.0:
            raise ValueError(f"无法解析时长:{value!r}")
        return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)

    total = 0.0
    position = 0
    for match in _SHORT_DURATION.finditer(text):
        if match.start() != position:
            break
        position = match.end()
        total += float(match.group(1)) * _UNIT_SECONDS[match.group(2)]
    if position == len(text) and position > 0:
        return timedelta(seconds=total)
    raise ValueError(f"无法解析时长:{value!r}(支持 90s / 5m / 1h30m 或 ISO 8601,如 PT90S)")


# ------------------------------------------------------------------ 纯数据模型


class RetryPolicyConfig(RetryPolicy):
    """RetryPolicy 的 yaml 目标:未知字段报错(继承来的宽松校验收紧)。"""

    model_config = ConfigDict(extra="forbid")


class ModelSettingsConfig(ModelSettings):
    """ModelSettings 的 yaml 目标:未知字段报错(防拼错参数被静默忽略)。"""

    model_config = ConfigDict(extra="forbid")

    retry: RetryPolicyConfig = RetryPolicyConfig()


class ModelConfig(BaseModel):
    """单模型配置: provider 选方言,其余字段直落 Provider / ModelSettings。

    一段配置只描述一个模型;多模型降级链不在 yaml 表达,由代码组装 FallbackModel。
    """

    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    provider: str
    model: str
    base_url: str | None = None
    api_key: SecretStr | None = None  # 只来自 ${VAR},序列化自动掩码
    settings: ModelSettingsConfig = ModelSettingsConfig()
    # 上下文窗口声明覆盖(T22):厂商 spec 里的值是保守估计(本机 Ollama 一律 8192),
    # 逐模型差异在 yaml 覆盖。**必须与服务端实际 num_ctx 对齐**:高估会让压缩不触发,
    # 而服务端仍按自己的窗口静默截断(实测 Ollama 超限时保尾部、丢头部),
    # 结果是模型对着半截上下文作答而不报错——比低估更难排查。
    context_window: int | None = Field(default=None, ge=1024)


class ContextSection(BaseModel):
    """上下文压缩段(T3-7):装配为 context.ContextPolicy。

    整段缺省 = 不压缩(与 `Agent.context_policy=None` 同义);`enabled: false` 是 yaml 层的
    显式关闭开关——运维改一行配置就能止血,不必等发版。
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    compact_threshold: float = 0.8
    keep_recent_turns: int = 2
    tool_result_max_chars: int = 8000
    summarizer_model: str | None = None  # 预留:装配层按名解析副模型(T4 接入)

    def to_policy(self) -> ContextPolicy | None:
        """装配为 ContextPolicy;enabled: false 返回 None,与整段缺省同义(不压缩)。"""
        if not self.enabled:
            return None
        return ContextPolicy(
            compact_threshold=self.compact_threshold,
            keep_recent_turns=self.keep_recent_turns,
            tool_result_max_chars=self.tool_result_max_chars,
            summarizer_model=self.summarizer_model,
        )


class WebSection(BaseModel):
    """web 工具段(T23):搜索后端选型。

    大陆网络 DDG 被墙(connect 挂起,原默认端点 100% 失败),默认 bing 直连
    可达;海外部署可切回 duckduckgo。工具参数 schema 不随之变化——后端在
    装配层闭包绑定,core 的 tools_digest 回放指纹不受影响。
    """

    model_config = ConfigDict(extra="forbid")

    search_backend: Literal["bing", "duckduckgo"] = "bing"


class AgentConfig(BaseModel):
    """Agent 中可配置的声明部分;工具 / system_sources 是运行时对象,由代码注入。"""

    model_config = ConfigDict(extra="forbid")

    name: str = "mainspring"
    instructions: str = ""
    max_turns: int = 20
    allowed_tools: list[str] | None = None  # T2-2 白名单(精确名 + 通配符);None = 不启用
    context: ContextSection | None = None  # T3-7 上下文压缩;None = 不压缩
    web: WebSection = WebSection()  # T23 搜索后端选型;缺省段 = 默认 bing


class RunSection(BaseModel):
    """run 预算段:装配为 types.RunConfig,字段语义与 None 缺省含义见彼处,不在此复述。"""

    model_config = ConfigDict(extra="forbid")

    max_turns: int | None = None
    token_budget: int | None = None
    wall_clock: timedelta | None = None
    approval_ttl: timedelta | None = None
    no_progress_steps: int = 5

    @field_validator("wall_clock", "approval_ttl", mode="before")
    @classmethod
    def _parse_duration_field(cls, value: object) -> object:
        if value is None or isinstance(value, timedelta):
            return value
        try:
            return parse_duration(value)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc


class SessionConfig(BaseModel):
    """会话后端段:内置 memory;sqlite / redis / postgres 由 extras 注册工厂。"""

    model_config = ConfigDict(extra="forbid")

    backend: str = "memory"
    path: str | None = None  # 文件型后端(sqlite)的库路径;其余后端忽略
    url: str | None = None  # 网络型后端(redis / postgres)的连接串;文件型后端忽略


class LangfuseConfig(BaseModel):
    """Langfuse 轨迹导出声明段:纯数据,导出实现在 server 装配层(trace_export)。

    enabled 三态:None(缺省)= 自动(keys 齐全即启用);true = 显式开启,
    keys 在 yaml 与环境变量里都拿不到则装配即红(点名要的能力不静默降级);
    false = 显式关闭(env 有 key 也不连)。key 来源优先级 yaml > env
    (LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY);mainspring.yaml 入 git,
    生产密钥建议写 ``${LANGFUSE_PUBLIC_KEY}`` 插值或留 env,yaml 只放本地一次性值。
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    host: str | None = None
    public_key: str | None = None
    secret_key: str | None = None


class TracingConfig(BaseModel):
    """追踪出口段:M0 内置 console;otel 随 extras 落地;langfuse 为可选导出声明面。"""

    model_config = ConfigDict(extra="forbid")

    sink: str = "console"
    langfuse: LangfuseConfig | None = None


class McpServerConfig(BaseModel):
    """单个 MCP server 的接入声明(T15-⑧):纯数据,协议实现在 mainspring-mcp 外挂。

    command / url 二选一:command = stdio 传输(本地子进程 JSONL),url = Streamable
    HTTP 传输;allow 是工具白名单(匹配 MCP 原始工具名或加前缀后的注册名,任一命中
    即保留,None = 全部);prefix 是注册名前缀(None = 用 name,`{prefix}__{工具名}`
    消歧)。core 对 MCP 零感知——本段只是 yaml 的声明面,连接与桥接全在装配层。
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    command: list[str] | None = None
    url: str | None = None
    timeout: float = 60.0
    allow: list[str] | None = None
    prefix: str | None = None

    @model_validator(mode="after")
    def _check_transport(self) -> McpServerConfig:
        if bool(self.command) == bool(self.url):
            raise ValueError("command 与 url 必须二选一(stdio / Streamable HTTP 传输)")
        return self


class McpConfig(BaseModel):
    """MCP 接入段:servers 为空 = 不接 MCP,装配层零开销(T15-⑧)。"""

    model_config = ConfigDict(extra="forbid")

    servers: list[McpServerConfig] = []


class MainspringConfig(BaseModel):
    """yaml 根对象:纯数据,不持有任何运行时实例。"""

    model_config = ConfigDict(extra="forbid")

    model: ModelConfig
    agent: AgentConfig = AgentConfig()
    run: RunSection = RunSection()
    session: SessionConfig = SessionConfig()
    tracing: TracingConfig = TracingConfig()
    mcp: McpConfig = McpConfig()


# ------------------------------------------------------------------ yaml 装载


def load_config(
    text: str,
    *,
    env: Mapping[str, str] | None = None,
    source: str = "<yaml>",
) -> MainspringConfig:
    """yaml 文本 → MainspringConfig:${VAR} 插值 + 校验(错误带行号与字段路径)。"""
    data, lines = _parse_yaml(text, source)
    if data is None:
        raise ConfigError(f"配置校验失败 {source}:<root>: 配置为空,缺少必填字段 model")
    environ = os.environ if env is None else env
    interpolated = _interpolate(data, (), environ, lines, source)
    try:
        return MainspringConfig.model_validate(interpolated)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(exc, lines, source)) from exc


def load_config_file(
    path: str | os.PathLike[str],
    *,
    env: Mapping[str, str] | None = None,
) -> MainspringConfig:
    """从文件装载配置;来源默认为文件路径,报错可定位到行。"""
    file_path = Path(path)
    text = file_path.read_text(encoding="utf-8")
    return load_config(text, env=env, source=str(file_path))


class _YamlModule(Protocol):
    """PyYAML 的最小使用面(懒加载后按此协议访问,mypy 可见其属性)。"""

    YAMLError: type[Exception]
    MappingNode: type[Any]
    SequenceNode: type[Any]

    def compose(self, stream: str) -> Any: ...

    def safe_load(self, stream: str) -> Any: ...


def _yaml_module() -> _YamlModule:
    return cast(_YamlModule, lazy_import("yaml", extra="pyyaml"))


def _parse_yaml(text: str, source: str) -> tuple[Any, dict[tuple[object, ...], int]]:
    """双遍解析(compose + safe_load):数据走 safe_load,行号索引走 compose 的节点树。

    PyYAML 没有单遍同时给出数据与节点树的 API,花两遍解析换「校验错误定位到行」。
    """
    module = _yaml_module()
    try:
        node = module.compose(text)
        data = module.safe_load(text)
    except module.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = mark.line + 1 if mark is not None else 1
        problem = getattr(exc, "problem", str(exc))
        raise ConfigError(f"配置解析失败 {source}:第 {line} 行:{problem}") from exc
    lines: dict[tuple[object, ...], int] = {}
    if node is not None:
        _collect_lines(node, (), module, lines)
    return data, lines


def _collect_lines(
    node: Any,
    path: tuple[object, ...],
    module: _YamlModule,
    out: dict[tuple[object, ...], int],
) -> None:
    """把 yaml 节点树的字段路径映射到行号,供校验错误定位。"""
    if isinstance(node, module.MappingNode):
        for key_node, value_node in node.value:
            key = str(key_node.value)
            out[(*path, key)] = key_node.start_mark.line + 1
            _collect_lines(value_node, (*path, key), module, out)
    elif isinstance(node, module.SequenceNode):
        for index, item in enumerate(node.value):
            out[(*path, index)] = item.start_mark.line + 1
            _collect_lines(item, (*path, index), module, out)


def _interpolate(
    value: Any,
    path: tuple[object, ...],
    env: Mapping[str, str],
    lines: dict[tuple[object, ...], int],
    source: str,
) -> Any:
    """递归插值:只替换字符串值中的 ${VAR};dict / list 下钻重建,其余标量原样返回。"""
    if isinstance(value, str):
        return _ENV_PATTERN.sub(lambda match: _resolve_env(match, path, env, lines, source), value)
    if isinstance(value, dict):
        return {
            str(key): _interpolate(item, (*path, str(key)), env, lines, source)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _interpolate(item, (*path, index), env, lines, source)
            for index, item in enumerate(value)
        ]
    return value


def _resolve_env(
    match: re.Match[str],
    path: tuple[object, ...],
    env: Mapping[str, str],
    lines: dict[tuple[object, ...], int],
    source: str,
) -> str:
    """解析单个 ${VAR} 引用:变量缺失即 ConfigError,消息带来源与行号定位。"""
    name = match.group(1)
    if name not in env:
        line = _line_for(lines, path)
        where = f"第 {line} 行 " if line is not None else ""
        raise ConfigError(f"配置插值失败 {source}:{where}环境变量 {name} 未设置")
    return env[name]


def _line_for(lines: dict[tuple[object, ...], int], loc: tuple[object, ...]) -> int | None:
    """取字段路径的行号;本节点未收录(如根级)则向上回溯最近已收录的祖先,均无则 None。"""
    path = loc
    while True:
        if path in lines:
            return lines[path]
        if not path:
            return None
        path = path[:-1]


def _format_validation_error(
    exc: ValidationError,
    lines: dict[tuple[object, ...], int],
    source: str,
) -> str:
    """把 pydantic 校验错误逐条转成「行号 + 字段路径 + 原因」,合成单条错误消息。"""
    parts: list[str] = []
    for error in exc.errors():
        loc = tuple(error["loc"])
        line = _line_for(lines, loc)
        where = ".".join(str(item) for item in loc) or "<root>"
        prefix = f"第 {line} 行" if line is not None else "配置"
        parts.append(f"{prefix} {where}: {error['msg']}")
    return f"配置校验失败 {source}:" + "; ".join(parts)


# ------------------------------------------------------------------ 装配器


_PROVIDER_FACTORIES: dict[str, Callable[..., ChatModel]] = {
    "anthropic": anthropic.create_model,
    "baichuan": baichuan.create_model,
    "deepseek": deepseek.create_model,
    "gemini": gemini.create_model,
    "glm": glm.create_model,
    "hunyuan": hunyuan.create_model,
    "minimax": minimax.create_model,
    "moonshot": moonshot.create_model,
    "ollama": ollama.create_model,
    "openai": openai.create_model,
    "qwen": qwen.create_model,
    "stepfun": stepfun.create_model,
    "volcengine": volcengine.create_model,
}


def build_model(config: ModelConfig) -> ChatModel:
    """ModelConfig → ChatModel:provider 名解析方言,密钥经 Provider(SecretStr / 环境变量)。"""
    name = config.provider.strip().lower()
    factory = _PROVIDER_FACTORIES.get(name)
    if factory is None:
        raise UnsupportedCapability(
            f"未知 provider:{config.provider};已知:{', '.join(sorted(_PROVIDER_FACTORIES))}"
        )
    api_key = config.api_key.get_secret_value() if config.api_key is not None else None
    profile = (
        default_profile(name, config.model, context_window=config.context_window)
        if config.context_window is not None
        else None
    )
    return factory(
        config.model,
        api_key=api_key,
        base_url=config.base_url,
        settings=config.settings,
        profile=profile,
    )


def build_agent(config: MainspringConfig, *, tools: Sequence[Tool] = ()) -> Agent:
    """MainspringConfig → 运行时 Agent:模型由装配器构建,工具由代码注入。"""
    return Agent(
        name=config.agent.name,
        instructions=config.agent.instructions,
        model=build_model(config.model),
        tools=list(tools),
        allowed_tools=config.agent.allowed_tools,
        context_policy=config.agent.context.to_policy() if config.agent.context else None,
        max_turns=config.agent.max_turns,
    )


def build_run_config(run: RunSection) -> RunConfig:
    """RunSection → types.RunConfig(预算四件套的纯数据载体)。"""
    return RunConfig(
        max_turns=run.max_turns,
        token_budget=run.token_budget,
        wall_clock=run.wall_clock,
        approval_ttl=run.approval_ttl,
        no_progress_steps=run.no_progress_steps,
    )


# Session 后端工厂:extras 把自己的实现注册进来(core 不 import 任何外挂,M-1 红线)
SessionBackend = Callable[[SessionConfig], SessionStore]


def build_store(
    config: SessionConfig,
    *,
    backends: Mapping[str, SessionBackend] | None = None,
) -> SessionStore:
    """SessionConfig → SessionStore:memory 内置,其余后端由调用方注入工厂。

    注入式装配是为了守住「core 不 import 外挂」的红线:sqlite / redis / postgres 实现在
    extras/,由其自行注册,core 只认名字——换后端仍只改 yaml,依赖方向不反转。
    """
    name = config.backend.strip().lower()
    if name == "memory":
        return MemoryStore()
    factory = (backends or {}).get(name)
    if factory is not None:
        return factory(config)
    raise UnsupportedCapability(
        f"session backend {config.backend} 未装配;内置可用 memory,"
        f"sqlite / redis / postgres 由对应 extras 提供工厂并注册进 backends"
    )


def build_sink(config: TracingConfig) -> TracingSink:
    """TracingConfig → TracingSink;M0 仅内置 console,otel 随 extras 装配。"""
    if config.sink.strip().lower() == "console":
        return ConsoleSink()
    raise UnsupportedCapability(
        f"tracing sink {config.sink} 未内置;M0 可用 console,otel 随 extras 安装后装配"
    )


def build_runner(
    config: MainspringConfig,
    *,
    backends: Mapping[str, SessionBackend] | None = None,
    checkpoint: RunCheckpoint | None = None,
) -> Runner:
    """按 yaml 装配 Runner(store / sink / checkpoint),循环与预算走 build_run_config。

    checkpoint 由调用方注入(内存默认 / SQLite 跨进程),与 store 同源:两者通常来自同一个
    外挂实例(§2.9 store 同源规则)。
    """
    return Runner(
        store=build_store(config.session, backends=backends),
        sink=build_sink(config.tracing),
        checkpoint=checkpoint,
    )
