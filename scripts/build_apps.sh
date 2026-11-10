#!/usr/bin/env bash
# 应用制品构建(T13-2):可重复产出 web / server / desktop 制品。
# 缺工具链的环节探测后如实跳过并标「待补」,不假装通过(口径沿 M8 纪律)。
# 用法:bash scripts/build_apps.sh
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== [1/4] web 构建(npm,零业务逻辑静态产物) =="
(cd apps/web && npm run build)

echo "== [2/4] server wheel(uv,应用交付不发 PyPI) =="
uv build --package mainspring-server --out-dir dist-apps

echo "== [3/4] desktop(Tauri,需 Rust 工具链) =="
if command -v cargo >/dev/null 2>&1 && cargo tauri --help >/dev/null 2>&1; then
  (cd apps/desktop && cargo tauri build)
else
  echo "SKIP:cargo / tauri-cli 不在 PATH——桌面制品待补(装 Rust 工具链后重跑本脚本)"
fi

echo "== [4/4] 发布物密钥残留扫描 =="
uv run python scripts/scan_release_secrets.py apps/web/dist dist-apps

echo "完成:apps/web/dist、dist-apps/(desktop 视工具链而定)"
