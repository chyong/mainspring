"""跟随现有 run 的事件流,验证分段通读(T22 补丁2 真机验收后置消费)。"""

from __future__ import annotations

import json
import sys
import time

import httpx

BASE = "http://127.0.0.1:8902"
run_id = sys.argv[1]

reads: list[dict] = []
final_text = ""
cursor = 0
start = time.monotonic()
with httpx.Client(timeout=120, trust_env=False) as client:
    while time.monotonic() - start < 1200:
        res = client.get(f"{BASE}/runs/{run_id}/events?cursor={cursor}", timeout=120)
        frames = [f for f in res.text.split("\n\n") if f.strip()]
        if not frames:
            time.sleep(2)
            continue
        done = False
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
            elif etype == "TOOL_CALL_ARGS":
                if reads and reads[-1].get("name") == "read_file":
                    reads[-1]["args"] = json.loads(event.get("arguments", "{}"))
                    args = reads[-1]["args"]
                    print(
                        f"[{time.monotonic() - start:5.0f}s] read_file path={args.get('path')} "
                        f"start_line={args.get('start_line')}",
                        flush=True,
                    )
            elif etype == "RUN_FINISHED":
                print(f"[{time.monotonic() - start:5.0f}s] RUN_FINISHED", flush=True)
                done = True
            elif etype == "RUN_ERROR":
                print(f"[{time.monotonic() - start:5.0f}s] RUN_ERROR: {event}", flush=True)
                done = True
            elif etype == "RUN_STARTED" and cursor == 0:
                print("RUN_STARTED", flush=True)
        if not frames or cursor == 0:
            # 前进 cursor:最后一个帧的 id
            last = frames[-1].split("\n")[0]
            cursor = int(last.split("id: ")[1]) + 1
        if done:
            break

print(f"\nread_file 共 {len(reads)} 次:")
for entry in reads:
    args = entry.get("args", {})
    print(f"  path={args.get('path')} start_line={args.get('start_line')}")
