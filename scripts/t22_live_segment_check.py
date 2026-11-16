"""T22 补丁2 真机验收:长文本附件分段通读闭环。

造一份 3 万字符、埋 3 处密钥的长文本(约 4 段),上传 → 触发 run →
抓事件流里的 read_file 调用与最终回答,验证模型按段全部读完再作答。
"""

from __future__ import annotations

import contextlib
import json
import time
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:8902"

# 长文本:每行 20 字符量级 x 1600 行 ≈ 33k 字符,SEGMENT_CHARS=8000 → 约 4-5 段
lines = []
for i in range(1, 1601):
    if i == 400:
        lines.append("数据库主密钥是 CANGWU-DB-8848,请勿外传,本行属于第一半文件。")
    elif i == 900:
        lines.append("备份密钥是 CANGWU-BAK-2077,仅限运维组使用,本行属于文件中段。")
    elif i == 1400:
        lines.append("归档密钥是 CANGWU-ARC-9001,泄露需上报安全组,本行接近文件末尾。")
    else:
        lines.append(f"第{i}行:苍梧项目周报流水记录,本周无新增风险项,各项指标平稳推进中。")
content = "\n".join(lines)
tmp = Path("/tmp/t22_long.txt")
tmp.write_text(content, encoding="utf-8")
total_chars = len(content)
print(f"[1] 生成 {total_chars} 字符 / {len(lines)} 行长文本")

with httpx.Client(timeout=600, trust_env=False) as client:
    # 上传
    resp = client.post(
        f"{BASE}/uploads",
        files=[("files", ("t22_long.txt", tmp.read_bytes(), "text/plain"))],
    )
    item = resp.json()["files"][0]
    print(
        f"[2] 上传 201: chars={item['chars']} total_lines={item['total_lines']}"
        f" parts={len(item['parts'])}"
    )
    assert len(item["parts"]) >= 3, "段数不足,SEGMENT_CHARS 与文本规模不匹配"

    # 组消息头(与前端 attachmentNote 同款格式)
    part_list = "、".join(item["parts"])
    note = (
        f"[附件: {item['text_path']}(共 {item['total_lines']} 行,已切为 {len(item['parts'])} 段)]\n"
        f"(通读全文:用 read_file 按顺序逐段读完 {part_list};"
        f"每段是一次完整内容,最后一段读完前不要回答任何结论)"
    )

    # 建 session + run
    session = client.post(f"{BASE}/sessions", json={}).json()["session_id"]
    print(f"[3] session={session} 触发 run...")
    run = client.post(
        f"{BASE}/runs",
        json={
            "message": (
                f"{note}\n\n请通读上面附件全文,然后一次性给出:三个密钥分别是什么、文件总行数是多少。"
            ),
            "session_id": session,
        },
    )
    events_url = f"{BASE}{run.json()['events_url']}"
    thread = run.json()["run_id"]
    print(f"[3.5] events_url={events_url} run_id={thread}")

    # 消费 SSE(帧 = id/event/data 三行,解析时找帧内的 data: 行)
    reads: list[dict] = []
    final_text = ""
    cursor = 0
    etype = ""
    start = time.monotonic()
    while time.monotonic() - start < 900:
        res = client.get(f"{events_url}?cursor={cursor}", timeout=120)
        frames = [f for f in res.text.split("\n\n") if f.strip()]
        if not frames:
            time.sleep(2)
            continue
        for frame in frames:
            data_line = next(
                (line for line in frame.split("\n") if line.startswith("data: ")), None
            )
            if data_line is None:
                continue
            event = json.loads(data_line[6:])
            etype = event.get("type", "")
            if etype == "TOOL_CALL_START":
                reads.append({"name": event.get("toolCallName")})
                print(f"    tool_call: {event.get('toolCallName')}", flush=True)
            elif etype == "TOOL_CALL_ARGS" and reads:
                with contextlib.suppress(json.JSONDecodeError):
                    reads[-1]["args"] = json.loads(
                        event.get("delta") or event.get("arguments") or "{}"
                    )
            elif etype == "TEXT_MESSAGE_CONTENT":
                final_text += event.get("delta", "")
            elif etype in ("RUN_FINISHED", "RUN_ERROR"):
                print(f"[4] 终态 {etype} 耗时 {time.monotonic() - start:.0f}s", flush=True)
                break
        cursor = int(frames[-1].split("\n")[0].split("id: ")[1]) + 1
        if etype in ("RUN_FINISHED", "RUN_ERROR"):
            break

read_count = len([r for r in reads if r["name"] == "read_file"])
print(f"[5] read_file 共调用 {read_count} 次,目标 {len(item['parts'])} 段")
for needle in ("CANGWU-DB-8848", "CANGWU-BAK-2077", "CANGWU-ARC-9001"):
    print(f"    密钥 {needle}: {'答出' if needle in final_text else '未答出'}")
tail = final_text.strip()[-400:]
print(f"[6] 最终回答尾部:\n{tail}")
