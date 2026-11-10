"""发布物密钥残留扫描(T13-2):对构建产物做密钥形状扫描,发现即退出码 1。

只扫「发布物」(构建产物目录),不扫源码——源码侧另有守卫用例
(test_server_auth 扫 apps/**/*.py)。模式按已知密钥形状(OpenAI/AWS/GitHub/
Slack/私钥块/Bearer 长令牌),宁漏勿误:形状匹配是兜底,不是秘密管理方案。

用法:uv run python scripts/scan_release_secrets.py <目录>...
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("私钥块", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("OpenAI 形状", re.compile(r"\bsk-[A-Za-z0-9]{16,}")),
    ("AWS AKIA", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\bghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,}")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("Bearer 长令牌", re.compile(r"Bearer [A-Za-z0-9_\-.=]{32,}")),
    (
        "密钥赋值长串",
        re.compile(r"(?i)(api[_-]?key|secret|token)[\"'\s:=]{1,3}[A-Za-z0-9_\-]{32,}"),
    ),
]

SKIP_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".zip",
    ".exe",
    ".dll",
}


def scan(target: Path) -> list[str]:
    findings: list[str] = []
    for path in sorted(target.rglob("*")):
        if not path.is_file() or path.suffix.lower() in SKIP_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for name, pattern in PATTERNS:
            for match in pattern.finditer(text):
                findings.append(
                    f"{path.relative_to(target.parent)}: {name} -> {match.group(0)[:24]}…"
                )
    return findings


def main(argv: list[str]) -> int:
    targets = [Path(a) for a in argv] or [Path("apps/web/dist"), Path("dist")]
    all_findings: list[str] = []
    for target in targets:
        if not target.exists():
            print(f"(跳过,目录不存在:{target})")
            continue
        findings = scan(target)
        print(f"{target}:{'CLEAN' if not findings else f'{len(findings)} 处可疑'}")
        all_findings.extend(findings)
    for finding in all_findings:
        print("  !!", finding)
    if all_findings:
        print("密钥残留扫描:FAIL")
        return 1
    print("密钥残留扫描:CLEAN")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
