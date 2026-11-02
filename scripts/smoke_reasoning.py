"""T3-9 真机冒烟矩阵:thinking 模型的工具调用 / 流式 / 视觉逐项实跑。

用法:
    uv run python scripts/smoke_reasoning.py                  # 跑所有「有 key 或本机可用」的目标
    uv run python scripts/smoke_reasoning.py --only ollama-qwen3
    uv run python scripts/smoke_reasoning.py --write docs/reasoning-matrix.md

为什么要有这个脚本:reasoning 字段名各家不统一、思考原文回不回传各家策略不同,
光靠 MockTransport 只能验证「我以为的协议」;真机才能发现「实际协议不是那样」。
T1-4 / T3-1 / T3-2 的执行记录里都留着「云端真机待补」的尾巴,这个脚本就是把尾巴收掉的那把剪刀。

三个探针(逐模型跑):
    tool_call  非流式 + 一个工具,要求模型调用它 → finish_reason 与 arguments 是否为合法 JSON
    stream     流式 + 同一个工具 → 聚合后 arguments 是否完整(分片拼接最容易在这里翻车)
    vision     发一张左右双色图 → url 与 base64 两条路径各问一次颜色

没有 key 的目标**不静默跳过**,而是打一行「跳过(无 key)」— 表格里少一行和「跑过了但没记」
长得一模一样,那种含糊比缺行更坑。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import struct
import sys
import threading
import time
import zlib
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mainspring.model import ModelSettings, StreamAggregator
from mainspring.providers._openai_compat import OpenAICompatibleModel
from mainspring.providers.anthropic import AnthropicModel
from mainspring.providers.base import build_provider, default_profile
from mainspring.providers.gemini import GeminiModel
from mainspring.types import ImagePart, Message, ModelResponse, TextPart, ToolSpec

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Target:
    """一个待验模型:方言 / 端点 / 能力标志都显式写死,不靠厂商默认值猜。"""

    key: str
    vendor: str  # PROVIDER_SPECS 里的名字,决定默认端点与密钥环境变量
    model: str
    label: str
    reasoning: bool = True
    vision: bool = False
    tools: bool = True  # 模型是否支持工具;False 的模型只跑思考探针
    note: str = ""
    key_env: str | None = None


TARGETS: list[Target] = [
    # 本机 Ollama(T0-5):零密钥,先在这里把协议跑通,再上云端
    Target("ollama-qwen3", "ollama", "qwen3:14b", "本机 Ollama · qwen3:14b", note="零密钥"),
    # 实测:Ollama 仓库的 deepseek-r1:14b 没有工具模板,带 tools 直接 400。
    # 所以只给它跑思考探针——「能用思考」和「能调工具」是两件事,能力标志必须分开写。
    Target(
        "ollama-r1",
        "ollama",
        "deepseek-r1:14b",
        "本机 Ollama · deepseek-r1:14b",
        tools=False,
        note="零密钥;无工具模板",
    ),
    Target("ollama-qwen35", "ollama", "qwen3.5:9b", "本机 Ollama · qwen3.5:9b", note="零密钥"),
    Target(
        "ollama-minicpm-v",
        "ollama",
        "minicpm-v:latest",
        "本机 Ollama · minicpm-v",
        reasoning=False,
        tools=False,
        vision=True,
        note="零密钥",
    ),
    # 云端 thinking 款(有 key 才跑)
    Target(
        "deepseek-reasoner",
        "deepseek",
        "deepseek-reasoner",
        "DeepSeek · deepseek-reasoner",
        key_env="DEEPSEEK_API_KEY",
    ),
    Target(
        "qwen-plus",
        "qwen",
        "qwen-plus-latest",
        "Qwen · qwen-plus-latest(thinking)",
        key_env="DASHSCOPE_API_KEY",
    ),
    Target(
        "glm-z1",
        "glm",
        "glm-z1-air",
        "GLM · glm-z1-air",
        key_env="ZHIPUAI_API_KEY",
    ),
    Target("openai-o4-mini", "openai", "o4-mini", "OpenAI · o4-mini", key_env="OPENAI_API_KEY"),
    Target(
        "anthropic-sonnet",
        "anthropic",
        "claude-sonnet-4-5",
        "Anthropic · claude-sonnet-4-5",
        vision=True,
        key_env="ANTHROPIC_API_KEY",
    ),
    Target(
        "gemini-flash",
        "gemini",
        "gemini-2.5-flash",
        "Gemini · gemini-2.5-flash",
        vision=True,
        key_env="GOOGLE_API_KEY",
    ),
    # T3-12 新增的五家国内厂商。模型 id 只是示例:厂商改名比框架发版快得多,
    # 真机第一件事就是用 404 / 400 把榜单对一遍,别把示例 id 当成承诺。
    Target(
        "ark-doubao",
        "volcengine",
        "doubao-seed-2-1-pro-260915",
        "火山方舟 · doubao-seed-2-1-pro",
        vision=True,
        key_env="ARK_API_KEY",
        note="模型 id 常换,先用官方列表核对;接入点 id(ep-...)可固定版本",
    ),
    # 混元按模型名区分思考款与非思考款,这里取非思考款:思考款(t1)另开一行,
    # 「同一端点两种行为」正是能力标志必须按模型而非按厂商声明的原因。
    Target(
        "hunyuan-turbos",
        "hunyuan",
        "hunyuan-turbos-latest",
        "腾讯混元 · hunyuan-turbos-latest",
        reasoning=False,
        key_env="HUNYUAN_API_KEY",
    ),
    Target(
        "minimax-m2",
        "minimax",
        "MiniMax-M2",
        "MiniMax · M2",
        key_env="MINIMAX_API_KEY",
    ),
    Target(
        "baichuan4",
        "baichuan",
        "Baichuan4-Turbo",
        "百川 · Baichuan4-Turbo",
        reasoning=False,
        key_env="BAICHUAN_API_KEY",
    ),
    Target(
        "step-3",
        "stepfun",
        "step-3",
        "阶跃星辰 · step-3",
        reasoning=False,
        vision=True,
        key_env="STEPFUN_API_KEY",
    ),
]

ADD_TOOL = ToolSpec(
    name="add",
    description="两数相加。任何加法都必须用这个工具,不要自己算。",
    parameters={
        "type": "object",
        "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
        "required": ["a", "b"],
    },
)

VISION_QUESTION = "这张图左半边是什么颜色?右半边是什么颜色?只回答两个颜色词,用逗号分隔。"


# --------------------------------------------------------------- 探针结果


@dataclass
class ProbeResult:
    name: str
    status: str  # 通过 / 部分通过 / 失败 / 跳过
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def _build_model(target: Target) -> Any:
    """按方言名构建实例;能力标志逐模型给,不从厂商默认值继承。"""
    profile = default_profile(
        target.vendor,
        target.model,
        supports_tools=target.tools,
        supports_reasoning=target.reasoning,
        supports_vision=target.vision,
        supports_json="json_object",
    )
    provider = build_provider(target.vendor)
    settings = ModelSettings(max_output_tokens=1024)
    if target.vendor == "anthropic":
        return AnthropicModel(profile=profile, provider=provider, settings=settings)
    if target.vendor == "gemini":
        return GeminiModel(profile=profile, provider=provider, settings=settings)
    return OpenAICompatibleModel(profile=profile, provider=provider, settings=settings)


def _arguments_ok(raw: str) -> bool:
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, dict) and {"a", "b"} <= set(parsed)


async def probe_tool_call(model: Any) -> ProbeResult:
    """非流式 + 工具:能不能真的把工具调起来。"""
    try:
        response: ModelResponse = await model.chat(
            [
                Message(role="system", content="你是计算器。任何加法都必须调用 add 工具。"),
                Message(role="user", content="帮我算 17 加 25,用工具算。"),
            ],
            [ADD_TOOL],
            ModelSettings(max_output_tokens=1024),
        )
    except Exception as exc:  # 真机失败要如实记录,不能中断整轮矩阵
        return ProbeResult("tool_call(非流式)", "失败", f"{type(exc).__name__}: {exc}")
    calls = response.message.tool_calls
    if not calls:
        return ProbeResult(
            "tool_call(非流式)", "失败", f"未调用工具(finish={response.finish_reason})"
        )
    call = calls[0]
    ok = call.name == "add" and _arguments_ok(call.arguments)
    return ProbeResult(
        "tool_call(非流式)",
        "通过" if ok else "失败",
        f"{call.name}({call.arguments})",
        {
            "thinking_chars": len(response.message.thinking or ""),
            "usage": response.usage.model_dump(),
        },
    )


async def probe_stream(model: Any) -> ProbeResult:
    """流式 + 工具:分片拼出来的 arguments 是否还是合法 JSON。"""
    aggregator = StreamAggregator()
    try:
        async for event in model.stream(
            [
                Message(role="system", content="你是计算器。任何加法都必须调用 add 工具。"),
                Message(role="user", content="帮我算 8 加 9,用工具算。"),
            ],
            [ADD_TOOL],
            ModelSettings(max_output_tokens=1024),
        ):
            aggregator.feed(event)
        response = aggregator.result()
    except Exception as exc:
        return ProbeResult("tool_call(流式)", "失败", f"{type(exc).__name__}: {exc}")
    calls = response.message.tool_calls
    if not calls:
        return ProbeResult(
            "tool_call(流式)", "失败", f"未调用工具(finish={response.finish_reason})"
        )
    ok = calls[0].name == "add" and _arguments_ok(calls[0].arguments)
    return ProbeResult(
        "tool_call(流式)",
        "通过" if ok else "失败",
        f"{calls[0].name}({calls[0].arguments})",
        {"thinking_chars": len(response.message.thinking or "")},
    )


async def probe_thinking(model: Any, *, reasoning: bool) -> ProbeResult:
    """不带工具的思考探针:这个模型到底会不会产出思考、思考进不进 usage。

    单独成一个探针,是因为「会思考」和「能调工具」是两件独立的事:本机 deepseek-r1
    能思考但没有工具模板,拿工具探针去验它只会得到一条 400,掩盖掉「思考是好的」。

    thinking 模型的 `max_tokens` **必须含思考**:实测 qwen3:14b 在 1024 预算下思考吃掉
    全部额度,可见回答为空——不是模型不行,是预算没给够。这类「部分通过」单列一档,
    和「调用失败」分开记,否则真机上分不清是框架错还是参数错。
    """
    budget = 4096 if reasoning else 512
    try:
        response: ModelResponse = await model.chat(
            [Message(role="user", content="一个笼子有鸡和兔,共 10 个头、28 只脚,各几只?")],
            [],
            ModelSettings(max_output_tokens=budget),
        )
    except Exception as exc:
        return ProbeResult("thinking(无工具)", "失败", f"{type(exc).__name__}: {exc}")
    thinking = len(response.message.thinking or "")
    answer = response.message.text_content().strip()
    facts: dict[str, Any] = {"thinking_chars": thinking, "usage": response.usage.model_dump()}
    if not answer:
        if thinking:
            return ProbeResult(
                "thinking(无工具)",
                "部分通过",
                f"思考 {thinking} 字吃满 max_tokens={budget},可见回答为空(预算要含思考)",
                facts,
            )
        return ProbeResult("thinking(无工具)", "失败", "既无思考也无回答")
    return ProbeResult("thinking(无工具)", "通过", f"思考 {thinking} 字 · 答 {answer[:40]}", facts)


async def _ask_about_image(model: Any, part: ImagePart) -> str:
    response = await model.chat(
        [Message(role="user", content=[TextPart(text=VISION_QUESTION), part])],
        [],
        ModelSettings(max_output_tokens=256),
    )
    return response.message.text_content().strip()


async def probe_vision(model: Any, *, url: str) -> list[ProbeResult]:
    """视觉双路径:base64 与 url 各发一次。两条路径的失败原因完全不同,必须分开记。"""
    results: list[ProbeResult] = []
    for label, part in (
        ("vision(base64)", ImagePart(data=_PNG_BASE64, media_type="image/png")),
        ("vision(url)", ImagePart(url=url)),
    ):
        started = time.monotonic()
        try:
            answer = await _ask_about_image(model, part)
        except Exception as exc:
            results.append(ProbeResult(label, "失败", f"{type(exc).__name__}: {exc}"))
            continue
        elapsed = time.monotonic() - started
        hit = "红" in answer and "蓝" in answer
        results.append(
            ProbeResult(
                label,
                "通过" if hit else "失败",
                f"{elapsed:.1f}s · {answer[:60] or '(空回答)'}",
            )
        )
    return results


# ------------------------------------------------------ 左右双色 PNG 生成


def _make_two_tone_png(width: int = 96, height: int = 48) -> bytes:
    """左红右蓝的 PNG:纯 stdlib 生成,不引 Pillow(core 依赖红线)。

    颜色问题比「描述这张图」稳定得多——前者有唯一正确答案,后者每次措辞都不同,
    没法当断言用。
    """
    rows = bytearray()
    for _ in range(height):
        rows.append(0)  # 每行的 filter 字节
        for x in range(width):
            rows.extend((220, 20, 20) if x < width // 2 else (20, 20, 220))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + chunk(b"IEND", b"")
    )


_PNG_BYTES = _make_two_tone_png()
_PNG_BASE64 = base64.b64encode(_PNG_BYTES).decode()


class _ImageHandler(BaseHTTPRequestHandler):
    """最小图床:GET 任意路径都回同一张双色 PNG,专供 vision(url) 探针抓取。"""

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(_PNG_BYTES)))
        self.end_headers()
        self.wfile.write(_PNG_BYTES)

    def log_message(self, *args: Any) -> None:
        pass  # 静音访问日志,矩阵输出才看得清


def _serve_image() -> tuple[ThreadingHTTPServer, str]:
    """在 127.0.0.1 随机端口起图床,返回 (server, 图片 url);调用方负责 shutdown。

    不依赖外网图床:url 探针的结论才只取决于厂商的 url 下行链路,不被第三方可用性污染。
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ImageHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    return server, f"http://127.0.0.1:{port}/two-tone.png"


# ------------------------------------------------------------------ 主流程


async def run_target(target: Target, image_url: str) -> list[ProbeResult]:
    """跑一个目标的探针组合:无 key 整行跳过(不静默);工具 / 流式 / 视觉探针按能力
    标志裁剪,thinking 探针无论如何都跑(预算差异见 probe_thinking)。
    """
    if target.key_env is not None and not os.environ.get(target.key_env):
        return [ProbeResult("全部探针", "跳过", f"无 {target.key_env}")]
    model = _build_model(target)
    results: list[ProbeResult] = [await probe_thinking(model, reasoning=target.reasoning)]
    if target.tools:
        results.extend([await probe_tool_call(model), await probe_stream(model)])
    if target.vision:
        results.extend(await probe_vision(model, url=image_url))
    return results


def _status_cell(status: str) -> str:
    return {"通过": "通过", "部分通过": "部分通过", "失败": "**失败**", "跳过": "跳过"}.get(
        status, status
    )


async def main() -> int:
    """入口:起本地图床 → 逐目标跑探针矩阵,控制台逐行打结果;--write 落盘 Markdown。

    退出码:失败探针为 0 条返回 0,否则 1;--only 没匹配到目标返回 2(参数错误)。
    """
    parser = argparse.ArgumentParser(description="T3-9 reason 模型真机矩阵")
    parser.add_argument("--only", help="只跑 key 匹配的目标(前缀匹配)")
    parser.add_argument("--write", help="把结果表写到指定 Markdown 文件")
    args = parser.parse_args()

    targets = [t for t in TARGETS if not args.only or t.key.startswith(args.only)]
    if not targets:
        print(f"没有匹配 --only {args.only} 的目标")
        return 2

    server, image_url = _serve_image()
    lines: list[str] = []
    failures = 0
    try:
        for target in targets:
            print(f"\n=== {target.label} ===")
            started = time.monotonic()
            results = await run_target(target, image_url)
            elapsed = time.monotonic() - started
            for result in results:
                if result.status == "失败":
                    failures += 1
                print(f"  {result.name:<18} {result.status:<4} {result.detail}")
                thinking = result.extra.get("thinking_chars")
                if thinking is not None:
                    print(f"  {'':<18} {'':<4} 思考 {thinking} 字")
            lines.append(f"### {target.label}")
            lines.append("")
            lines.append(f"耗时 {elapsed:.1f}s{('·' + target.note) if target.note else ''}")
            lines.append("")
            lines.append("| 探针 | 结果 | 细节 |")
            lines.append("|---|---|---|")
            for result in results:
                # 换行会把 Markdown 表格拆散,先把单元格压成一行
                detail = result.detail.replace("\r", " ").replace("\n", " ")
                detail = detail.replace("|", "\\|")[:120]
                lines.append(f"| {result.name} | {_status_cell(result.status)} | {detail} |")
            lines.append("")
    finally:
        server.shutdown()

    if args.write:
        path = Path(args.write)
        path.write_text("\n".join(lines), encoding="utf-8")
        print(f"\n结果表已写入 {path}")
    print(f"\n失败探针 {failures} 条;下一步看 docs/reasoning-matrix.md 的逐行结论。")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
