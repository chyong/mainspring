"""BwrapEngine:Linux 内核 namespace 隔离(ADR-014 ② 防恶意档)。

执行点在**内核**:bubblewrap 用 user / mount / pid / net namespace 与 seccomp
把 worker 子进程关进笼子,白名单外的宿主文件树在笼内根本不存在,C 扩展也绕不过。
与用户态 audit hook 的差别正是②档的价值(防主动逃逸而非只防误伤)。

策略翻译口径(ADR-014 §5,不许静默放宽):

- `paths` → `--bind`(可写);解释器代码区(sys.path 真实目录 + 系统库) → `--ro-bind`
  (只读)。这与默认引擎「读放行白名单 + 解释器代码区」对齐,不额外放宽读权限;
- `allow_network=False` → `--unshare-net`(全禁);`True` → 不 unshare(全放)。
  **bwrap 没有域名级白名单**,布尔策略只能这么映射,不许假装支持域名过滤;
- `env_allowlist` → `--clearenv` + 逐项 `--setenv`,宿主其余变量笼内不可见;
- `cpu_seconds` / `memory_mb` 由 worker 内 rlimit 兜底(默认引擎同款),此处不重复;
- `timeout_s` 由共享帧管道的墙钟 + terminate 保证,不进 bwrap 命令。

真机限制:bwrap 需要 Linux + 可用 user namespace;本机 Windows 与 CI windows 格
均无此环境,命令拼装由 mock 契约用例覆盖,**内核真拦截未验收**(需 Linux 主机单独冒烟)。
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

__all__ = ["BwrapEngine"]

# 只读挂载的系统区:动态链接器 / shell / 基础配置。与 sys.path 合并后去重。
_SYSTEM_ROOTS = ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc")

# user namespace 可用性开关,不同发行版路径不同;读得到且为 0 才判不可用。
_USERNS_PROBES = (
    "/proc/sys/kernel/unprivileged_userns_clone",
    "/proc/sys/user/max_user_namespaces",
)


def _read_roots() -> tuple[str, ...]:
    """笼内可见的只读代码区:系统根 + Python 前缀 + sys.path 中的真实目录。

    用 `isdir` 过滤而非硬编码:venv / uv 环境下解释器与 site-packages 路径各异,
    挂少了 worker 连 `mainspring_sandbox` 都 import 不到。测试用 monkeypatch
    替换本函数拿到确定值,不依赖宿主机目录结构。
    """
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


class BwrapEngine(SubprocessEngine):
    """Linux 强隔离引擎:worker 启动命令前面加一段 bwrap 参数。"""

    def check_available(self) -> None:
        """注册期能力探测:平台 + bwrap 可执行文件 + user namespace 开关。"""
        if not sys.platform.startswith("linux"):
            raise UnsupportedEngine(
                f"BwrapEngine 需要 Linux(当前 {sys.platform}),不静默降级到用户态引擎"
            )
        if shutil.which("bwrap") is None:
            raise UnsupportedEngine("未找到 bwrap 可执行文件(需系统安装 bubblewrap)")
        for probe in _USERNS_PROBES:
            try:
                if Path(probe).read_text(encoding="utf-8").strip() == "0":
                    raise UnsupportedEngine(f"内核禁用 user namespace({probe}=0)")
            except OSError:  # 不同发行版路径不同,读不到就交给 bwrap 自己判定
                continue

    def command(self, request: dict[str, Any], policy: SandboxPolicy) -> list[str]:
        """把 SandboxPolicy 翻译成 bwrap 参数,末尾仍是同一个 worker 模块。

        `request` 保留在签名里供未来引擎按函数坐标细化挂载(当前无需使用)。
        """
        argv = ["bwrap"]
        for root in _read_roots():
            argv += ["--ro-bind", root, root]
        for path in policy.paths:
            argv += ["--bind", path, path]
        argv += [
            "--tmpfs",
            "/tmp",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--unshare-pid",
            "--die-with-parent",
            "--clearenv",
        ]
        for key, value in self.env(policy).items():
            argv += ["--setenv", key, value]
        if not policy.allow_network:
            argv.append("--unshare-net")
        argv.append("--")
        return [*argv, sys.executable, "-m", "mainspring_sandbox.worker"]
