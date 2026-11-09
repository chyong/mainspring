"""bwrap 强隔离引擎真机冒烟(ADR-014 ②档,T9-3 交付)。

两种模式:

    uv run python scripts/smoke_sandbox_bwrap.py --probe    # 只探能力,CI 用这步
    uv run python scripts/smoke_sandbox_bwrap.py            # 具备条件才真跑拦截

`--probe` 只打印平台 / bwrap / user namespace 是否具备,**不代替真机拦截验收**;
不带参数时若能力不齐,打印「待补 + 原因」并跳过(不算通过)。具备条件时真跑三项:
宿主存在但白名单外的文件在笼内应不可见(证明 mount namespace 生效)、白名单内
可写、白名单外写入被拒。任一不符即退出码 1——红了就要修,不静默放过。

纪律:工具函数模块级定义(worker 按 qualname 坐标重放宿主脚本定位);
宿主脚本顶层 import-only,副作用收进 main guard(multiprocessing spawn 同款)。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from mainspring_sandbox import BwrapEngine, SandboxPolicy, UnsupportedEngine, sandboxed


def probe_exists(path: str) -> bool:
    """笼内视角:这个宿主路径是否存在。"""
    return Path(path).exists()


def write_marker(path: str, text: str) -> str:
    """笼内视角:写文件(白名单内应成功,白名单外应被拦)。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return "written"


def _probe() -> str | None:
    """返回不可用原因;可用则返回 None。"""
    try:
        BwrapEngine().check_available()
    except UnsupportedEngine as exc:
        return str(exc)
    return None


def main() -> int:
    reason = _probe()
    if "--probe" in sys.argv:
        if reason:
            print(f"bwrap 真机拦截待补: {reason}")
        else:
            print("bwrap 能力齐备;真机拦截冒烟需手动运行(不带 --probe)")
        return 0
    if reason:
        print(f"跳过真机冒烟(待补): {reason}")
        print("为什么值得单独跑:mock 只证明命令拼装,证明不了内核真拦住越权 open/connect")
        return 0

    root = Path(tempfile.mkdtemp(prefix="mainspring_bwrap_smoke_"))
    inside = root / "inside"
    outside = root / "outside"
    inside.mkdir()
    outside.mkdir()
    secret = outside / "host_secret.txt"
    secret.write_text("host-only", encoding="utf-8")  # 宿主真实存在,白名单外
    policy = SandboxPolicy(paths=(str(inside),), allow_network=False, timeout_s=15.0)
    engine = BwrapEngine()

    visible = sandboxed(policy, engine=engine)(probe_exists)
    write_in = sandboxed(policy, engine=engine)(write_marker)
    write_out = sandboxed(policy, engine=engine)(write_marker)

    checks: list[tuple[str, bool]] = []
    try:
        checks.append(("白名单外宿主文件在笼内不可见", visible(path=str(secret)) is False))
    except Exception as exc:  # 真机冒烟要如实报出任何失败
        checks.append((f"白名单外宿主文件在笼内不可见(异常:{exc})", False))
    try:
        result = write_in(path=str(inside / "ok.txt"), text="sandboxed")
        checks.append(("白名单内写入落盘", (inside / "ok.txt").exists() and result == "written"))
    except Exception as exc:  # 真机冒烟要如实报出任何失败
        checks.append((f"白名单内写入落盘(异常:{exc})", False))
    try:
        write_out(path=str(outside / "blocked.txt"), text="escape")
        checks.append(("白名单外写入被拦截", False))
    except Exception:
        checks.append(("白名单外写入被拦截", not (outside / "blocked.txt").exists()))

    for label, passed in checks:
        print(f"  [{'通过' if passed else '失败'}] {label}")
    return 0 if all(passed for _, passed in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
