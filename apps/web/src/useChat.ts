/**
 * 审批交互状态(T12-3):CUSTOM(mainspring.approval_*)事件 → 审批条目。
 *
 * 协议语义(ADR-016 第 3 条):挂起不终止 run——审批卡片出现后事件流保持打开,
 * 裁决(POST approve/deny)后同一 run_id 续跑,续跑事件继续从同一流到达。
 * 裁决走 T11-5 REST:纯转发内核;410 = TTL 过期(pending 已被内核收口),
 * 409 = 重复裁决 / 状态不对,404 = run 不存在。
 */

import { startRun, streamEvents, type AguiEvent } from "./agui";
import { useCallback, useRef, useState } from "react";

export type ChatItem =
  | { kind: "user"; text: string }
  | { kind: "assistant"; id: string; text: string; streaming: boolean }
  | {
      kind: "tool";
      id: string;
      name: string;
      args: string;
      result: string | null;
      isError: boolean;
    }
  | {
      kind: "approval";
      id: string; // call_id
      reason: string;
      resolved: "approve" | "deny" | null;
      expired: boolean;
      detail: { name: string; arguments: string; preview: unknown } | null;
    }
  | { kind: "error"; text: string };

export type RunState = "idle" | "running";

const APPROVAL_PENDING = "mainspring.approval_pending";
const APPROVAL_RESOLVED = "mainspring.approval_resolved";

/** 单事件应用到条目数组(纯变换):测试与 hook 共用。 */
export function applyEventTo(items: ChatItem[], event: AguiEvent): ChatItem[] {
  switch (event.type) {
    case "RUN_STARTED":
    case "TOOL_CALL_END":
      return items; // 框架锚点,条目状态已由 START/CONTENT 表达
    case "TEXT_MESSAGE_END":
      // 收口锚点:关消息(流式光标消失)。曾当锚点吞掉导致 streaming 永真,
      // 结构回归(录制的 END 帧)当场揪出——纯函数化让这类语义丢失可测。
      return items.map((item) =>
        item.kind === "assistant" && item.id === event.messageId
          ? { ...item, streaming: false }
          : item,
      );
    case "TEXT_MESSAGE_START":
      return [...items, { kind: "assistant", id: event.messageId, text: "", streaming: true }];
    case "TEXT_MESSAGE_CONTENT":
      return items.map((item) =>
        item.kind === "assistant" && item.id === event.messageId
          ? { ...item, text: item.text + event.delta }
          : item,
      );
    case "TOOL_CALL_START":
      return [
        ...items,
        {
          kind: "tool",
          id: event.toolCallId,
          name: event.toolCallName,
          args: "",
          result: null,
          isError: false,
        },
      ];
    case "TOOL_CALL_ARGS":
      return items.map((item) =>
        item.kind === "tool" && item.id === event.toolCallId
          ? { ...item, args: item.args + event.delta }
          : item,
      );
    case "TOOL_CALL_RESULT":
      return items.map((item) =>
        item.kind === "tool" && item.id === event.toolCallId
          ? { ...item, result: event.content, isError: event.isError }
          : item,
      );
    case "CUSTOM":
      return applyCustom(items, event);
    case "RUN_FINISHED":
      return items;
    case "RUN_ERROR":
      return [...items, { kind: "error", text: `${event.code}: ${event.message}` }];
  }
}

function applyCustom(
  items: ChatItem[],
  event: Extract<AguiEvent, { type: "CUSTOM" }>,
): ChatItem[] {
  if (event.name === APPROVAL_PENDING) {
    const callId = String(event.value.call_id ?? "");
    return items.some((item) => item.kind === "approval" && item.id === callId)
      ? items // 幂等:同一挂起的重复事件不产生第二张卡片(保守口径)
      : [
          ...items,
          {
            kind: "approval",
            id: callId,
            reason: String(event.value.reason ?? ""),
            resolved: null,
            expired: false,
            detail: null,
          },
        ];
  }
  if (event.name === APPROVAL_RESOLVED) {
    const callId = String(event.value.call_id ?? "");
    const decision = event.value.decision === "deny" ? "deny" : "approve";
    return items.map((item) =>
      item.kind === "approval" && item.id === callId ? { ...item, resolved: decision } : item,
    );
  }
  return items; // 未知 CUSTOM 扩展:忽略不丢(协议扩展点)
}

/** 事件序列 → 条目(纯函数):结构回归测试的入口(useChat 同款语义)。 */
export function itemsFromEvents(events: AguiEvent[]): ChatItem[] {
  let items: ChatItem[] = [];
  for (const event of events) items = applyEventTo(items, event);
  return items;
}

export interface ResolveOutcome {
  ok: boolean;
  expired: boolean;
  detail?: string;
}

/** 裁决 REST(T11-5):纯转发,错误按内核映射的状态码分派。 */
export async function resolveApproval(
  runId: string,
  callId: string,
  decision: "approve" | "deny",
  reason?: string,
): Promise<ResolveOutcome> {
  const res = await fetch(`/runs/${runId}/${decision}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ call_id: callId, reason: reason || null }),
  });
  if (res.ok) return { ok: true, expired: false };
  if (res.status === 410) return { ok: false, expired: true, detail: "审批窗已过期(TTL)" };
  return {
    ok: false,
    expired: false,
    detail: res.status === 409 ? "该调用已被裁决或状态不允许" : `裁决失败(${res.status})`,
  };
}

export function useChat() {
  const [items, setItems] = useState<ChatItem[]>([]);
  const [runState, setRunState] = useState<RunState>("idle");
  const abortRef = useRef<AbortController | null>(null);
  const runIdRef = useRef<string | null>(null);

  const send = useCallback(async (message: string, sessionId?: string) => {
    if (runState === "running") return;
    setItems((prev) => [...prev, { kind: "user", text: message }]);
    setRunState("running");
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      const { eventsUrl, runId } = await startRun(message, sessionId);
      runIdRef.current = runId;
      for await (const event of streamEvents(eventsUrl, controller.signal)) {
        setItems((prev) => applyEventTo(prev, event));
        if (event.type === "CUSTOM" && event.name === APPROVAL_PENDING) {
          void enrichPending(setItems, runId, String(event.value.call_id ?? ""));
        }
      }
    } catch (err) {
      const text = err instanceof Error ? err.message : String(err);
      setItems((prev) => [...prev, { kind: "error", text }]);
    } finally {
      // 流终态由服务端收尾;未终态的剩余条目(如还在 streaming 的消息)一并收口
      setItems((prev) =>
        prev.map((item) => (item.kind === "assistant" ? { ...item, streaming: false } : item)),
      );
      setRunState("idle");
      abortRef.current = null;
    }
  }, [runState]);

  const resolve = useCallback(
    async (callId: string, decision: "approve" | "deny", reason?: string): Promise<ResolveOutcome> => {
      const runId = runIdRef.current;
      if (runId === null) return { ok: false, expired: false, detail: "没有进行中的 run" };
      const outcome = await resolveApproval(runId, callId, decision, reason);
      if (!outcome.ok && outcome.expired) {
        setItems((prev) =>
          prev.map((item) =>
            item.kind === "approval" && item.id === callId ? { ...item, expired: true } : item,
          ),
        );
      }
      return outcome;
    },
    [],
  );

  const stop = useCallback(() => {
    abortRef.current?.abort(); // 只断本地订阅:server 侧 run 继续跑完(断开即停推)
  }, []);

  return { items, runState, send, stop, resolve };
}

/** 挂起后拉 GET /runs/{id}/pending 填充卡片详情(T10-3 diff 预览);失败静默。 */
async function enrichPending(
  setItems: (updater: (prev: ChatItem[]) => ChatItem[]) => void,
  runId: string,
  callId: string,
): Promise<void> {
  try {
    const res = await fetch(`/runs/${runId}/pending`);
    if (!res.ok) return;
    const body = (await res.json()) as {
      calls: { call_id: string; name: string; arguments: string; preview: unknown }[];
    };
    const call = body.calls.find((item) => item.call_id === callId);
    if (call === undefined) return;
    setItems((prev) =>
      prev.map((item) =>
        item.kind === "approval" && item.id === callId
          ? { ...item, detail: { name: call.name, arguments: call.arguments, preview: call.preview } }
          : item,
      ),
    );
  } catch {
    // 预览拉取失败不阻塞审批主链路:卡片仍可凭 reason 裁决
  }
}
