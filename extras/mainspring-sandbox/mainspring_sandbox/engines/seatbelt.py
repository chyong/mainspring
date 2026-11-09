"""SeatbeltEngine:macOS TrustedBSD MAC 隔离(ADR-014 ② 防恶意档)。

执行点在**内核**:`sandbox-exec -p <profile>` 用动态生成的 Seatbelt profile 限制
文件读写与网络,检查由 TrustedBSD MAC 框架在每次 open / socket 时完成。
profile 用 `-p` 直接传字符串,不落临时文件(避免命令结束后无人回收)。

策略翻译口径(ADR-014 §5):

- `paths` → `(allow file-write* (subpath ...))`,其余写默认拒绝;
- 解释器代码区(sys.path 真实目录 + 系统库) → `(allow file-read* (subpath ...))`;
- `allow_network=False` → `(deny network*)`;True → `(allow network*)`。
  **Seatbelt 有域名级能力但当前策略模型是布尔**,此处只做二值映射,
  不许假装支持域名白名单;
- `env_allowlist` / `timeout_s` / 资源上限仍由 `SubprocessEngine.env()` 与共享
  帧管道负责,profile 不重复实现。

真机限制:CI 无 macOS 格、本机 Windows 无 sandbox-exec。本引擎的 profile 是
**保守骨架**,`allow` 集合(mach-lookup / sysctl 等 Python 启动必需项)尚未在
macOS 真机调通——命令拼装由 mock 契约用例覆盖,**内核真拦截未验收**,
看板 T9-2 如实标注「待补 + 为什么值得单独跑」。在 macOS 上调通前请勿承诺
该引擎可用于防恶意场景。
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Any

from ..engine import SubprocessEngine
from ..errors import UnsupportedEngine
from ..policy import SandboxPolicy

__all__ = ["SeatbeltEngine"]

_SYSTEM_ROOTS = ("/usr/lib", "/System", "/Library", "/usr/bin", "/bin", "/private/tmp")


def _sb_quote(value: str) -> str:
    """SBPL 字符串字面量转义(反斜杠与双引号)。"""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _read_roots() -> tuple[str, ...]:
    """笼内可读的代码区:macOS 系统根 + Python 前缀 + sys.path 真实目录。"""
    candidates = [*_SYSTEM_ROOTS, sys.prefix, sys.base_prefix, *sys.path]
    seen: set[str] = set()
    roots: list[str] = []
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        path = str(Path(candidate))
        if os.path.isdir(path):
            roots.append(path)
    return tuple(roots)


def _build_profile(policy: SandboxPolicy) -> str:
    """按策略生成 Seatbelt profile 字符串(deny default + 显式 allow)。"""
    lines = ["(version 1)", "(deny default)", "(allow file-read-metadata)"]
    roots = " ".join(f'(subpath "{_sb_quote(root)}")' for root in _read_roots())
    if roots:
        lines.append(f"(allow file-read* {roots})")
    writes = ["/tmp", "/private/tmp", *policy.paths]
    write_parts = " ".join(f'(subpath "{_sb_quote(path)}")' for path in writes)
    lines.append(f"(allow file-write* {write_parts})")
    lines.append("(allow process-fork)")
    lines.append("(allow process-exec)")
    lines.append("(allow sysctl-read)")
    lines.append("(allow mach-lookup)")
    lines.append("(allow network*)" if policy.allow_network else "(deny network*)")
    return "\n".join(lines)


class SeatbeltEngine(SubprocessEngine):
    """macOS 强隔离引擎:worker 启动命令前面加 sandbox-exec -p。"""

    def check_available(self) -> None:
        """注册期能力探测:平台 + sandbox-exec 可执行文件。"""
        if sys.platform != "darwin":
            raise UnsupportedEngine(
                f"SeatbeltEngine 需要 macOS(当前 {sys.platform}),不静默降级到用户态引擎"
            )
        if shutil.which("sandbox-exec") is None:
            raise UnsupportedEngine("未找到 sandbox-exec(macOS 系统工具)")

    def command(self, request: dict[str, Any], policy: SandboxPolicy) -> list[str]:
        """把 SandboxPolicy 翻译成 Seatbelt profile,末尾仍是同一个 worker 模块。"""
        return [
            "sandbox-exec",
            "-p",
            _build_profile(policy),
            sys.executable,
            "-m",
            "mainspring_sandbox.worker",
        ]
