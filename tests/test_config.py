"""T1-11:配置装载与装配(yaml → Config → 运行时对象)。

配置是用户与框架的第一个接触面,两条底线各一组用例:

① **报错必须可行动**:未知字段 / 缺必填 / 类型不符 / 时长写错 / 环境变量缺失 /
   yaml 语法错,每类错误都带行号与字段路径——「第 4 行 model.temprature」能让用户
   一次改对,裸异常只会让人在 yaml 里逐行找错;yaml 库不给 mark 时也要兜底报行;
② **装配只由配置驱动**:换厂商 / 换后端 / 关上下文,全部只改 yaml 文本不动代码;
   未知 provider、不支持的 backend 在 build_* 阶段明确拒绝,不留半装配的中间态。

安全底线:环境变量插值进来的密钥入 SecretStr,任何序列化输出里只允许出现掩码。
"""

from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from mainspring.config import (
    MainspringConfig,
    ModelConfig,
    build_agent,
    build_model,
    build_run_config,
    build_runner,
    build_sink,
    build_store,
    load_config,
    load_config_file,
    parse_duration,
)
from mainspring.errors import ConfigError, MainspringError, UnsupportedCapability
from mainspring.model import ChatModel
from mainspring.session import MemoryStore
from mainspring.tracing import ConsoleSink
from mainspring.types import RunConfig

ROOT = Path(__file__).resolve().parents[1]

MINIMAL = """
model:
  provider: ollama
  model: qwen3:14b
agent:
  name: demo
  instructions: 用一句话回答。
"""


def test_load_minimal_config_and_build_agent() -> None:
    config = load_config(MINIMAL, env={})
    agent = build_agent(config)

    assert isinstance(config, MainspringConfig)
    assert isinstance(config.model, ModelConfig)
    assert agent.name == "demo"
    assert agent.instructions == "用一句话回答。"
    assert agent.max_turns == 20
    assert agent.model.provider.name == "ollama"
    assert agent.model.provider.base_url == "http://127.0.0.1:11434/v1"
    assert agent.model.provider.api_key is None


def test_config_defaults_fill_missing_sections() -> None:
    config = load_config("model:\n  provider: ollama\n  model: qwen3\n", env={})

    assert config.agent.name == "mainspring"
    assert config.agent.instructions == ""
    assert config.run.no_progress_steps == 5
    assert config.session.backend == "memory"
    assert config.tracing.sink == "console"


def test_env_interpolation_and_secret_not_serialized() -> None:
    text = """
model:
  provider: deepseek
  model: deepseek-chat
  api_key: ${DEEPSEEK_API_KEY}
"""
    config = load_config(text, env={"DEEPSEEK_API_KEY": "sk-secret-value"})

    assert config.model.api_key is not None
    assert config.model.api_key.get_secret_value() == "sk-secret-value"
    dumped = config.model_dump_json()
    assert "sk-secret-value" not in dumped
    assert "**********" in dumped
    model = build_model(config.model)
    assert model.provider.name == "deepseek"
    assert model.provider.api_key is not None


def test_missing_env_var_reports_name_and_line() -> None:
    text = "model:\n  provider: deepseek\n  model: deepseek-chat\n  api_key: ${DEEPSEEK_API_KEY}\n"

    with pytest.raises(ConfigError) as info:
        load_config(text, env={})

    message = str(info.value)
    assert "DEEPSEEK_API_KEY" in message
    assert "第 4 行" in message


def test_unknown_field_reports_line_and_path() -> None:
    """拼写错的字段名必须被拒:静默忽略未知字段会让配置项失效且无从察觉。"""
    text = "model:\n  provider: ollama\n  model: qwen3\n  temprature: 0.7\n"

    with pytest.raises(ConfigError) as info:
        load_config(text, env={})

    message = str(info.value)
    assert "第 4 行" in message
    assert "model.temprature" in message


def test_type_error_reports_line_and_path() -> None:
    text = 'run:\n  max_turns: "abc"\n'

    with pytest.raises(ConfigError) as info:
        load_config(text, env={})

    message = str(info.value)
    assert "第 2 行" in message
    assert "run.max_turns" in message


def test_invalid_duration_reports_field() -> None:
    text = 'run:\n  wall_clock: "90x"\n'

    with pytest.raises(ConfigError) as info:
        load_config(text, env={})

    message = str(info.value)
    assert "第 2 行" in message
    assert "run.wall_clock" in message
    assert "无法解析时长" in message


def test_missing_required_field_reports_parent_line() -> None:
    """缺必填时报父级所在行:字段整条缺失,行号只能锚到 section 的位置。"""
    with pytest.raises(ConfigError) as info:
        load_config("model:\n  model: qwen3\n", env={})

    message = str(info.value)
    assert "model.provider" in message
    assert "第 1 行" in message


def test_empty_yaml_reports_root_error() -> None:
    with pytest.raises(ConfigError) as info:
        load_config("", env={})

    assert "配置校验失败" in str(info.value)
    assert "model" in str(info.value)


def test_yaml_syntax_error_reports_line() -> None:
    with pytest.raises(ConfigError) as info:
        load_config("model: [\n", env={})

    message = str(info.value)
    assert "配置解析失败" in message
    assert "第 " in message


def test_yaml_error_without_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    """yaml 库抛不带 mark 的异常也要兜底:报错口径不能因解析器差异退化成裸异常。"""

    class FakeYaml:
        YAMLError = yaml.YAMLError

        @staticmethod
        def compose(text: str) -> None:
            raise yaml.YAMLError("boom")

        @staticmethod
        def safe_load(text: str) -> None:
            return None

    monkeypatch.setattr("mainspring.config._yaml_module", lambda: FakeYaml)

    with pytest.raises(ConfigError) as info:
        load_config("x: 1")

    assert "配置解析失败" in str(info.value)
    assert "第 1 行" in str(info.value)


def test_load_config_file(tmp_path: Path) -> None:
    path = tmp_path / "mainspring.yaml"
    path.write_text("model:\n  provider: ollama\n  model: qwen3\n", encoding="utf-8")

    config = load_config_file(path, env={})

    assert config.model.provider == "ollama"


def test_load_config_file_error_includes_source(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("model:\n  provider: ollama\n  unknown: 1\n", encoding="utf-8")

    with pytest.raises(ConfigError) as info:
        load_config_file(path, env={})

    assert str(path) in str(info.value)


def test_repository_yaml_loads_without_env() -> None:
    """仓库自带的 mainspring.yaml 必须零环境变量可加载:clone 下来即可跑是文档承诺。"""
    config = load_config_file(ROOT / "mainspring.yaml", env={})

    assert config.agent.name == "mainspring"
    assert config.model.provider == "ollama"
    assert config.model.model == "qwen3:14b"
    assert config.run.wall_clock is None


@pytest.mark.parametrize(
    ("provider", "model", "env_name"),
    [
        ("openai", "gpt-4o-mini", "OPENAI_API_KEY"),
        ("deepseek", "deepseek-chat", "DEEPSEEK_API_KEY"),
        ("qwen", "qwen-plus", "DASHSCOPE_API_KEY"),
    ],
)
def test_switch_vendor_only_by_yaml(
    provider: str, model: str, env_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """三家厂商各认各的环境变量(qwen → DASHSCOPE_API_KEY):换厂只改 yaml 两行。"""
    monkeypatch.setenv(env_name, "sk-test")
    text = f"model:\n  provider: {provider}\n  model: {model}\n"
    agent = build_agent(load_config(text, env={}))

    assert agent.model.provider.name == provider
    assert agent.model.profile.model == model


def test_context_section_is_wired_into_agent() -> None:
    """T3-7:yaml 里声明 context 段即生效,阈值等字段直落 ContextPolicy。"""
    text = (
        MINIMAL
        + """  context:
    compact_threshold: 0.5
    keep_recent_turns: 3
    tool_result_max_chars: 1000
"""
    )
    agent = build_agent(load_config(text, env={}))

    policy = agent.context_policy
    assert policy is not None
    assert policy.compact_threshold == 0.5
    assert policy.keep_recent_turns == 3
    assert policy.tool_result_max_chars == 1000


def test_context_section_can_be_disabled_from_yaml() -> None:
    """enabled: false 是 yaml 层的止血开关:改一行就退回不压缩,不必发版。"""
    text = MINIMAL + "  context:\n    enabled: false\n"
    agent = build_agent(load_config(text, env={}))

    assert agent.context_policy is None


def test_context_section_is_off_by_default() -> None:
    assert build_agent(load_config(MINIMAL, env={})).context_policy is None


def test_web_section_defaults_to_bing_and_validates_backend() -> None:
    """T23:web 段缺省 = bing(大陆 DDG 被墙);未知后端 yaml 层即拒。"""
    from mainspring.config import WebSection

    config = load_config(MINIMAL, env={})
    assert config.agent.web.search_backend == "bing"

    explicit = load_config(MINIMAL + "  web:\n    search_backend: duckduckgo\n", env={})
    assert explicit.agent.web.search_backend == "duckduckgo"

    with pytest.raises(Exception, match="search_backend"):
        load_config(MINIMAL + "  web:\n    search_backend: baidu\n", env={})

    assert WebSection().search_backend == "bing"  # 直接构造同样默认 bing


def test_unknown_provider_is_rejected() -> None:
    config = load_config("model:\n  provider: unknown-vendor\n  model: x\n", env={})

    with pytest.raises(UnsupportedCapability) as info:
        build_model(config.model)

    assert "未知 provider" in str(info.value)


def test_native_dialects_are_wired_into_config(monkeypatch: pytest.MonkeyPatch) -> None:
    # T3-1 / T3-2 之后 anthropic 与 gemini 都是可用方言,yaml 只改 provider 名即可
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k-ant")
    monkeypatch.setenv("GOOGLE_API_KEY", "k-goog")
    for provider, model in (("anthropic", "claude-test"), ("gemini", "gemini-test")):
        agent = build_agent(
            load_config(f"model:\n  provider: {provider}\n  model: {model}\n", env={})
        )
        assert agent.model.provider.name == provider
        assert agent.model.profile.model == model


def test_cloud_provider_missing_key_names_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("MAINSPRING_OPENAI_API_KEY", raising=False)
    config = load_config("model:\n  provider: openai\n  model: gpt-4o-mini\n", env={})

    with pytest.raises(MainspringError) as info:
        build_model(config.model)

    assert "OPENAI_API_KEY" in str(info.value)


def test_build_run_config_maps_all_fields() -> None:
    text = """
model:
  provider: ollama
  model: qwen3
run:
  max_turns: 7
  token_budget: 1000
  wall_clock: 5m
  approval_ttl: PT30S
  no_progress_steps: 3
"""
    config = load_config(text, env={})
    run = build_run_config(config.run)

    assert isinstance(run, RunConfig)
    assert run.max_turns == 7
    assert run.token_budget == 1000
    assert run.wall_clock == timedelta(minutes=5)
    assert run.approval_ttl == timedelta(seconds=30)
    assert run.no_progress_steps == 3


def test_build_store_and_sink() -> None:
    config = load_config(MINIMAL, env={})
    store = build_store(config.session)
    sink = build_sink(config.tracing)
    runner = build_runner(config)

    assert isinstance(store, MemoryStore)
    assert isinstance(sink, ConsoleSink)
    assert isinstance(runner.store, MemoryStore)
    assert isinstance(runner.sink, ConsoleSink)


def test_unsupported_backends_are_rejected() -> None:
    store_text = "model:\n  provider: ollama\n  model: q\nsession:\n  backend: redis\n"
    sink_text = "model:\n  provider: ollama\n  model: q\ntracing:\n  sink: otel\n"
    store_config = load_config(store_text, env={})
    sink_config = load_config(sink_text, env={})

    with pytest.raises(UnsupportedCapability):
        build_store(store_config.session)
    with pytest.raises(UnsupportedCapability):
        build_sink(sink_config.tracing)


def test_tracing_langfuse_section_parses() -> None:
    """tracing.langfuse 声明段:enabled/host/keys 全字段解析;缺段 = None。"""
    text = """
model:
  provider: ollama
  model: qwen3
tracing:
  sink: console
  langfuse:
    enabled: true
    host: http://127.0.0.1:3001
    public_key: pk-lf-local-mainspring
    secret_key: sk-lf-local-mainspring
"""
    config = load_config(text, env={})
    langfuse = config.tracing.langfuse
    assert langfuse is not None
    assert langfuse.enabled is True
    assert langfuse.host == "http://127.0.0.1:3001"
    assert langfuse.public_key == "pk-lf-local-mainspring"
    assert langfuse.secret_key == "sk-lf-local-mainspring"
    assert load_config(MINIMAL, env={}).tracing.langfuse is None


def test_list_values_are_collected_for_line_mapping() -> None:
    text = """
model:
  provider: ollama
  model: qwen3
  settings:
    stop:
      - END
"""
    config = load_config(text, env={})

    assert config.model.settings.stop == ["END"]
    assert not isinstance(config.model.settings, ChatModel)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("90s", timedelta(seconds=90)),
        ("5m", timedelta(minutes=5)),
        ("2h", timedelta(hours=2)),
        ("1h30m", timedelta(hours=1, minutes=30)),
        ("PT90S", timedelta(seconds=90)),
        ("PT5M", timedelta(minutes=5)),
        ("P1DT2H", timedelta(days=1, hours=2)),
        (90, timedelta(seconds=90)),
        (90.5, timedelta(seconds=90.5)),
        (timedelta(minutes=3), timedelta(minutes=3)),
    ],
)
def test_parse_duration_accepts(value: object, expected: timedelta) -> None:
    """三种记法并存:简写(可组合)、ISO 8601(P/PT 前缀)、裸数字与 timedelta 直传。"""
    assert parse_duration(value) == expected


@pytest.mark.parametrize("value", ["", "abc", "P", "PT", "10x", "1h30", "10x5m", ["x"], True])
def test_parse_duration_rejects(value: object) -> None:
    """写不清的时长(「1h30」缺单位)宁可报错:猜错值在预算与超时场景都是隐患。"""
    with pytest.raises(ValueError):
        parse_duration(value)


def test_context_window_override_reaches_model_profile() -> None:
    """T22:yaml 可覆盖厂商保守窗口估计,直落 ModelProfile(压缩阈值据此计算)。"""
    text = """
model:
  provider: ollama
  model: qwen3:14b
  context_window: 40960
"""
    config = load_config(text, env={})
    model = build_model(config.model)
    assert model.profile.context_window == 40960


def test_context_window_absent_keeps_vendor_estimate() -> None:
    """没写就沿用厂商 spec 的保守值,不隐式放大(高估比低估更难排查)。"""
    config = load_config(MINIMAL, env={})
    assert config.model.context_window is None
    model = build_model(config.model)
    assert model.profile.context_window == 8192


def test_context_window_too_small_rejected() -> None:
    """小于 1024 的窗口没有实际意义,配置期就拒,不留到运行期压缩出怪行为。"""
    text = "model:\n  provider: ollama\n  model: qwen3:14b\n  context_window: 512\n"
    with pytest.raises(ConfigError) as info:
        load_config(text, env={})
    assert "context_window" in str(info.value)
