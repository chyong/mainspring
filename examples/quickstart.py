"""T1-9 Quickstart:一个带 3 个工具的 agent,模型 / 预算全部来自 mainspring.yaml。

运行:
    uv sync
    uv run python examples/quickstart.py

切换厂商只改 mainspring.yaml:provider + model,云端再设对应 API key 环境变量;
本机 Ollama 零 API key(默认配置即是)。
"""

from datetime import datetime
from pathlib import Path

from mainspring import Runner, tool
from mainspring.config import build_agent, build_run_config, build_runner, load_config_file


@tool
def add(a: int, b: int) -> int:
    """两数相加。"""
    return a + b


@tool
def now() -> str:
    """返回当前本地时间(ISO 8601)。"""
    return datetime.now().isoformat(timespec="seconds")


@tool
def word_count(text: str) -> int:
    """统计文本字符数。"""
    return len(text)


def main() -> None:
    config = load_config_file(Path(__file__).resolve().parents[1] / "mainspring.yaml")
    agent = build_agent(config, tools=[add, now, word_count])
    runner: Runner = build_runner(config)
    result = runner.run_sync(
        agent,
        "先调用 add 算 2+3,再调用 word_count 数 'mainspring' 的字符数,最后汇总回答。",
        cfg=build_run_config(config.run),
    )
    print(f"status={result.status} finish_reason={result.finish_reason}")
    if result.message is not None:
        print(result.message.text_content())


if __name__ == "__main__":
    main()
