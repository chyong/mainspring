import { afterEach, describe, expect, it, vi } from "vitest";
import { attachmentNote, loadHistory, parseFrame, startRun, streamEvents } from "./agui";

function sseResponse(text: string): Response {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(encoder.encode(text));
      controller.close();
    },
  });
  return new Response(body, { status: 200 });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("loadHistory:审批记录 additive(T19)", () => {
  const record = {
    run_id: "run-a",
    call_id: "c1",
    reason: "写操作需人工确认",
    status: "pending",
    decision: null,
    created_at: 1,
    resolved_at: null,
  };

  it("新版 server 返回 approvals 时连消息一起透出,不丢字段", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(
          JSON.stringify({ session_id: "s1", messages: [{ id: "m1" }], approvals: [record] }),
          { status: 200 },
        ),
      ),
    );
    const view = await loadHistory("s1");
    expect(view.messages).toHaveLength(1);
    expect(view.approvals[0]?.run_id).toBe("run-a");
    expect(view.approvals[0]?.status).toBe("pending");
  });

  it("旧版 server 无 approvals 字段:降级空数组,不抛错", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ session_id: "s1", messages: [] }), { status: 200 }),
      ),
    );
    const view = await loadHistory("s1");
    expect(view.approvals).toEqual([]);
    expect(view.messages).toEqual([]);
  });
});

describe("parseFrame", () => {
  it("兼容 LF 与 CRLF,解析 id 与 data", () => {
    const payload = '{"type":"TEXT_MESSAGE_CONTENT","messageId":"m","delta":"x"}';
    const lf = parseFrame(`id: 3\nevent: TEXT_MESSAGE_CONTENT\ndata: ${payload}`);
    const crlf = parseFrame(`id: 3\r\nevent: TEXT_MESSAGE_CONTENT\r\ndata: ${payload}`);
    expect(lf).toEqual(crlf);
    expect(lf?.id).toBe(3);
    expect(lf?.data.type).toBe("TEXT_MESSAGE_CONTENT");
  });

  it("无 data 行返回 null(注释 / 心跳帧)", () => {
    expect(parseFrame(": keep-alive")).toBeNull();
  });
});

describe("streamEvents", () => {
  it("CRLF 帧可消费,非终态断线退避后按 cursor 续读", async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string | URL | Request) => {
        calls.push(String(input));
        if (calls.length === 1) {
          return sseResponse(
            'id: 0\r\nevent: TEXT_MESSAGE_CONTENT\r\ndata: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m1","delta":"hi"}\r\n\r\n',
          );
        }
        return sseResponse(
          'id: 1\r\nevent: RUN_FINISHED\r\ndata: {"type":"RUN_FINISHED","threadId":"t","runId":"r","result":null,"usage":null}\r\n\r\n',
        );
      }),
    );

    const started = Date.now();
    const types: string[] = [];
    for await (const event of streamEvents("/runs/r/events", new AbortController().signal)) {
      types.push(event.type);
    }

    expect(types).toEqual(["TEXT_MESSAGE_CONTENT", "RUN_FINISHED"]);
    expect(calls).toEqual(["/runs/r/events?cursor=0", "/runs/r/events?cursor=1"]);
    // 非终态断线必须退避(≥ 基础 500ms 的 8 成),而不是紧循环
    expect(Date.now() - started).toBeGreaterThanOrEqual(400);
  });
});

describe("startRun", () => {
  it("请求体携带联网开关:web=false 显式下发,true / 缺省都按用户选择序列化(⑬)", async () => {
    const bodies: Record<string, unknown>[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_input: string | URL | Request, init?: RequestInit) => {
        bodies.push(JSON.parse(String(init?.body)));
        return new Response(
          JSON.stringify({ run_id: "r1", thread_id: "t1", events_url: "/runs/r1/events" }),
          { status: 202 },
        );
      }),
    );

    await startRun("关网跑", "s1", false);
    await startRun("开网跑", "s1", true);
    await startRun("老客户端", "s1");

    expect(bodies[0]).toEqual({ message: "关网跑", session_id: "s1", web: false });
    expect(bodies[1]).toEqual({ message: "开网跑", session_id: "s1", web: true });
    expect(bodies[2]).toEqual({ message: "老客户端", session_id: "s1", web: null });
  });
});

describe("attachmentNote:附件消息头指向解析副本(T22)", () => {
  const base = { size: 10 };

  it("优先用 text_path(解析后的 UTF-8 副本)", () => {
    const note = attachmentNote([
      { ...base, name: "gbk.txt", path: "uploads/gbk.txt", text_path: "uploads/gbk.txt.parsed.txt", readable: true },
    ]);
    expect(note).toBe("[附件: uploads/gbk.txt.parsed.txt]");
  });

  it("没有 text_path 时退回原件路径", () => {
    const note = attachmentNote([
      { ...base, name: "a.md", path: "uploads/a.md", text_path: null, readable: true },
    ]);
    expect(note).toBe("[附件: uploads/a.md]");
  });

  it("不可解析的附件不进消息头(避免模型读到乱码)", () => {
    const note = attachmentNote([
      { ...base, name: "a.txt", path: "uploads/a.txt", text_path: "uploads/a.txt.parsed.txt", readable: true },
      { ...base, name: "pic.png", path: "uploads/pic.png", readable: false, reason: "图像解析需要多模态视觉通道" },
    ]);
    expect(note).toBe("[附件: uploads/a.txt.parsed.txt]");
  });

  it("全部不可解析时返回空串(调用方据此拦下空消息)", () => {
    expect(
      attachmentNote([{ ...base, name: "x.zip", path: "uploads/x.zip", readable: false }]),
    ).toBe("");
  });

  it("旧服务端响应(无 readable 字段)按可读处理", () => {
    expect(attachmentNote([{ ...base, name: "a.txt", path: "uploads/a.txt" }])).toBe(
      "[附件: uploads/a.txt]",
    );
  });
});

describe("attachmentNote:大附件带检索提示(T22)", () => {
  const base = { size: 10, readable: true, path: "uploads/big.txt", text_path: "uploads/big.txt.parsed.txt" };

  it("超过阈值时追加 grep 优先的提示", () => {
    const note = attachmentNote([{ ...base, name: "big.txt", chars: 61170 }]);
    expect(note).toContain("[附件: uploads/big.txt.parsed.txt]");
    expect(note).toContain("先 grep 定位");
    expect(note).toContain("61170 字符");
  });

  it("小附件不带提示,避免每轮都刷一段废话", () => {
    const note = attachmentNote([{ ...base, name: "small.txt", chars: 120 }]);
    expect(note).toBe("[附件: uploads/big.txt.parsed.txt]");
  });
});

describe("attachmentNote:预切段附件给分段清单与读完指令(T22 补丁2)", () => {
  const base = { size: 10, readable: true, path: "uploads/long.txt", text_path: "uploads/long.txt.parsed.txt" };

  it("有 parts 时输出分段清单 + 按序读完的硬指令,不再给 grep 提示", () => {
    const note = attachmentNote([
      {
        ...base,
        name: "long.txt",
        chars: 30000,
        total_lines: 700,
        parts: [
          "uploads/long.txt.parsed.part1.txt",
          "uploads/long.txt.parsed.part2.txt",
          "uploads/long.txt.parsed.part3.txt",
        ],
      },
    ]);
    expect(note).toContain("[附件: uploads/long.txt.parsed.txt(共 700 行,已切为 3 段)]");
    expect(note).toContain("uploads/long.txt.parsed.part1.txt");
    expect(note).toContain("uploads/long.txt.parsed.part3.txt");
    expect(note).toContain("按顺序逐段读完");
    expect(note).toContain("最后一段读完前不要回答");
    expect(note).not.toContain("grep");
  });

  it("切段与未切段附件混排时各自走各自的提示", () => {
    const note = attachmentNote([
      { ...base, name: "long.txt", chars: 30000, total_lines: 700, parts: ["uploads/long.txt.parsed.part1.txt", "uploads/long.txt.parsed.part2.txt"] },
      { ...base, name: "small.txt", path: "uploads/small.txt", text_path: "uploads/small.txt.parsed.txt", chars: 120 },
    ]);
    expect(note).toContain("[附件: uploads/small.txt.parsed.txt]");
    expect(note).toContain("已切为 2 段");
  });

  it("parts 只有单段(≤1)按未切段处理", () => {
    const note = attachmentNote([
      { ...base, name: "one.txt", path: "uploads/one.txt", text_path: "uploads/one.txt.parsed.txt", chars: 5000, total_lines: 40, parts: ["uploads/one.txt.parsed.part1.txt"] },
    ]);
    expect(note).toBe("[附件: uploads/one.txt.parsed.txt]");
  });
});
