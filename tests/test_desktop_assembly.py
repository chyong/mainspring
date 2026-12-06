"""桌面壳接线验收(T15-⑦):desktop.json 契约形状 + server_command 真跑。

壳本体是 Rust(T13-1,本机无 cargo 不编译),能在本机锁定的接线面是 Python 侧:
desktop.json 的命令形状,以及该形状真实拉起 server 后 healthz / 自持 UI /
上传端点就绪——壳探活逻辑(裸 TCP GET /healthz 读 200 行)消费的就是这条链。
真跑用空闲端口替换固定 8900,防与开发中的 server 冲突;首元素换 venv 解释器,
desktop.json 的裸 `python` 在打包态由发布物环境保证;`--config` 换一份关掉
Langfuse 导出的 yaml 副本(理由见该用例 docstring)。
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

DESKTOP_DIR = Path(__file__).resolve().parents[1] / "apps" / "desktop"
WEB_DIST = DESKTOP_DIR.parent / "web" / "dist"
RUNTIME_CONFIG = DESKTOP_DIR.parents[1] / "mainspring.yaml"


def _load_desktop_json() -> dict[str, Any]:
    return json.loads((DESKTOP_DIR / "desktop.json").read_text(encoding="utf-8"))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _config_without_langfuse(tmp_path: Path) -> Path:
    """把仓库根的默认 yaml 关掉 Langfuse 导出后写到 tmp(见用例 docstring 第三处注入)。"""
    data = yaml.safe_load(RUNTIME_CONFIG.read_text(encoding="utf-8"))
    data["tracing"]["langfuse"]["enabled"] = False
    target = tmp_path / "mainspring.no-langfuse.yaml"
    target.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return target


def test_desktop_json_contract_shape() -> None:
    """desktop.json 契约:local 模式 + 回环地址 + 自持 UI 的启动命令形状。"""
    config = _load_desktop_json()
    assert config["mode"] == "local"
    assert config["server_url"].startswith("http://127.0.0.1:")
    assert config["server_cwd"] == "."  # 相对路径锚点显式声明(⑦a)
    command = config["server_command"]
    assert command[1:3] == ["-m", "mainspring_server"]
    assert "--web-dist" in command and "../web/dist" in command
    # yaml 与工作区根都在仓库根:cwd 锚 apps/desktop 后全部相对可达
    assert "--config" in command and "../../mainspring.yaml" in command
    assert "--root" in command and "../.." in command


@pytest.mark.skipif(not WEB_DIST.is_dir(), reason="web dist 未构建(先 npm run build)")
def test_server_command_boots_and_serves_ui(tmp_path: Path) -> None:
    """模拟壳拉起:desktop.json 命令形状真跑,healthz → SPA 入口 → /uploads 就绪。

    三处测试环境注入:首元素换 venv 解释器、端口换空闲、`--config` 换一份关掉
    Langfuse 导出的副本(SDK 刻意不进默认 dev 依赖,而「配了导出缺 SDK = 启动
    硬失败」是产品纪律;本用例验的是壳的接线,不该由装没装 SDK 决定能不能验)。
    其余命令形状与 desktop.json 一字不差;cwd=apps/desktop 正是 ⑦a 锚定的 server_cwd。
    """
    # 默认装配的两个外挂:入库引擎(sandbox)与 yaml 里的 session 档(postgres)
    pytest.importorskip("mainspring_sandbox")
    pytest.importorskip("mainspring_session_postgres")
    config = _load_desktop_json()
    command = [*config["server_command"]]
    command[0] = sys.executable
    command[command.index("--config") + 1] = str(_config_without_langfuse(tmp_path))
    command += ["--port", str(_free_port())]
    port = int(command[-1])
    base = f"http://127.0.0.1:{port}"
    # 起服输出落文件而不是 DEVNULL:装配期硬失败(缺外挂 / yaml 不合法)必须能在
    # 失败信息里看见原因,否则只剩一句「30s 未就绪」误导排查方向。
    log_path = tmp_path / "server.log"
    log = log_path.open("wb")
    proc = subprocess.Popen(
        command,
        cwd=DESKTOP_DIR,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 30.0
        while True:
            try:
                if httpx.get(f"{base}/healthz", timeout=2).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            if time.monotonic() > deadline:
                log.flush()
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-1500:]
                pytest.fail(f"server 30s 未就绪;起服输出如下:\n{tail}")
            time.sleep(0.2)

        # 自持 UI:壳开窗加载的就是这个入口;web 产物由 ⑤b 构建含上传按钮
        index = httpx.get(f"{base}/", timeout=5)
        assert index.status_code == 200

        # T15-⑤ 上传端点经同一条命令就绪:uploads_dir 锚在 --root(仓库根)下;
        # 名字可能与历史冒烟文件递增冲突(不覆盖语义),按响应名校验落盘
        upload = httpx.post(
            f"{base}/uploads", files={"files": ("smoke.txt", b"desktop-wiring", "text/plain")}
        )
        assert upload.status_code == 201
        saved = upload.json()["files"][0]
        assert saved["path"] == f"uploads/{saved['name']}"
        assert saved["name"].startswith("smoke") and saved["name"].endswith(".txt")
        workspace_uploads = DESKTOP_DIR.parents[1] / "uploads"
        assert (workspace_uploads / saved["name"]).read_bytes() == b"desktop-wiring"
    finally:
        proc.kill()
        proc.wait()
        # 冒烟产物清理:删本测试上传的文件(含上一轮残留),空目录一并回收
        workspace_uploads = DESKTOP_DIR.parents[1] / "uploads"
        if workspace_uploads.is_dir():
            for leftover in workspace_uploads.glob("smoke*.txt"):
                leftover.unlink()
            if not any(workspace_uploads.iterdir()):
                workspace_uploads.rmdir()
