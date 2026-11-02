"""T1-9 Quickstart:一个带 3 个工具的 agent,模型 / 预算全部来自 mainspring.yaml。

框架的最小完整闭环,演示三个机制怎么配合:
    - @tool 装饰器:普通函数 + 类型注解 + docstring 就是一个工具,schema 自动生成,
      模型看到的工具名 / 参数说明全部来自函数本身;
    - 配置驱动装配:load_config_file 读 mainspring.yaml,build_agent / build_runner /
      build_run_config 三件套把 agent、运行时、预算装配好——换厂商、调预算只改
      yaml,本文件里没有一行厂商细节;
    - run_sync:脚本顶层没有运行中的事件循环,走 asyncio.run(见 run_sync_script.py)。

运行:
    uv sync
    uv run python examples/quickstart.py

什么会坏:默认配置指向本机 Ollama(qwen3:14b),零 API key,但要求本地服务已起、
模型已拉取;切云端厂商只改 yaml 的 provider + model,再设对应 API key 环境变量。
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
    # 工具是运行时对象,由代码注入(yaml 不表达工具);其余声明全部来自配置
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
