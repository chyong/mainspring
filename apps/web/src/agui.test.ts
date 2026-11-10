import { afterEach, describe, expect, it, vi } from "vitest";
import { parseFrame, streamEvents } from "./agui";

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
