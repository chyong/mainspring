/**
 * 聊天状态与事件→条目变换(T12-2/T12-3/T12-4)。
 *
 * 协议语义(ADR-016 第 3 条):挂起不终止 run——审批卡片出现后事件流保持打开,
 * 裁决(POST approve/deny)后同一 run_id 续跑,续跑事件继续从同一流到达。
 * 裁决走 T11-5 REST:纯转发内核;410 = TTL 过期(pending 已被内核收口),
 * 409 = 重复裁决 / 状态不对,404 = run 不存在。
 * T12-4 增补:历史快照重建(itemsFromHistory)、todo 三态提取(extractTodos)、
 * 用量口径(computeUsage,= input + output + cache_creation + cache_read)。
 */

import {
  apiFetch,
  loadHistory,
  startRun,
  streamEvents,
  type AguiEvent,
  type ApprovalRecord,
  type HistoryMessage,
} from "./agui";
import { parseToolResult } from "./payload";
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
      // T19:恢复态卡片带 run_id(实时事件产生的卡没有,裁决走 runIdRef.current)。
      // 可选字段:既有的事件序列 / SSR 夹具字面量不必补这个键。
      runId?: string | null;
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

/* ---------------------------------------------------------------- T12-4:历史快照重建 */

/**
 * 历史快照 → 条目(纯函数,T12-4)。
 *
 * 口径:快照而非重放——server 的 history 端点是 store 持久化消息的结构化投影,
 * 不执行工具、不重算 diff;前端只做 tool_call_id 配对(assistant.tool_calls ↔
 * tool 消息)回填 result/isError。工具消息可能出现在 assistant 之后,所以先
 * 全量扫描建结果映射,再按消息顺序生成条目。
 *
 * T19 增补 ``approvals``:审批卡来自 apps 层日志投影(不是 store 消息),按挂起序
 * 追加在消息条目之后。挂起通常发生在最后一轮,追加末尾与真实时序一致;记录里
 * 带 run_id,恢复态的「批准 / 拒绝」因此能重新指向正确 run。
 */
export function itemsFromHistory(
  messages: HistoryMessage[],
  approvals: ApprovalRecord[] = [],
): ChatItem[] {
  const resultById = new Map<string, { content: string; isError: boolean }>();
  for (const message of messages) {
    if (message.role === "tool" && message.tool_call_id !== null) {
      resultById.set(message.tool_call_id, {
        content: message.content,
        isError: message.tool_is_error,
      });
    }
  }
  const items: ChatItem[] = [];
  for (const message of messages) {
    if (message.role === "user") {
      items.push({ kind: "user", text: message.content });
    } else if (message.role === "assistant") {
      if (message.content !== "") {
        items.push({ kind: "assistant", id: message.id, text: message.content, streaming: false });
      }
      for (const call of message.tool_calls) {
        const result = resultById.get(call.id);
        items.push({
          kind: "tool",
          id: call.id,
          name: call.name,
          args: call.arguments,
          result: result?.content ?? null,
          isError: result?.isError ?? false,
        });
      }
    }
    // 其余 role(system 等)不进聊天区:快照投影只含 user/assistant/tool
  }
  for (const record of approvals) {
    items.push({
      kind: "approval",
      id: record.call_id,
      runId: record.run_id,
      reason: record.reason,
      resolved: record.decision,
      expired: record.status === "expired",
      detail: null, // 仍 pending 的详情由 restore 拉 GET /runs/{id}/pending 回填
    });
  }
  return items;
}

/* ---------------------------------------------------------------- T12-4:todo 三态 */

export type TodoStatus = "pending" | "in_progress" | "completed";

export interface TodoItemView {
  id: string;
  title: string;
  status: TodoStatus;
}

const TODO_STATUSES: ReadonlySet<string> = new Set(["pending", "in_progress", "completed"]);

/**
 * 条目序列 → todo 清单(纯函数,T12-4)。
 *
 * 数据源口径与内核一致(T10-5):todo 变更走 todo_* 工具,TOOL_CALL_RESULT
 * payload 每次携带全量 items——所以逐条目向后扫描、整批替换,最后一个
 * 带 items 的 todo_* 条目就是当前清单。非 todo_* 工具、解析失败一律跳过。
 */
export function extractTodos(items: ChatItem[]): TodoItemView[] {
  let todos: TodoItemView[] = [];
  for (const item of items) {
    if (item.kind !== "tool" || item.result === null) continue;
    const { payload } = parseToolResult(item.result);
    if (payload === null || !payload.tool.startsWith("todo_")) continue;
    const raw = payload.items;
    if (!Array.isArray(raw)) continue;
    const parsed: TodoItemView[] = [];
    let valid = true;
    for (const entry of raw) {
      if (entry === null || typeof entry !== "object") {
        valid = false;
        break;
      }
      const record = entry as Record<string, unknown>;
      const status = String(record.status ?? "");
      if (!TODO_STATUSES.has(status)) {
        valid = false;
        break;
      }
      parsed.push({
        id: String(record.id ?? ""),
        title: String(record.title ?? ""),
        status: status as TodoStatus,
      });
    }
    if (valid) todos = parsed;
  }
  return todos;
}

/* ---------------------------------------------------------------- T12-4:用量口径 */

export interface UsageInfo {
  input: number;
  output: number;
  cacheCreation: number;
  cacheRead: number;
  /** 内核预算口径:budget = input + output + cache_creation + cache_read(reasoning 不另计) */
  budget: number;
}

/**
 * RUN_FINISHED.usage(内核 total_usage 的 model_dump)→ 展示口径(纯函数)。
 * 字段缺失按 0;整体形状不对返回 null(不猜)。
 */
export function computeUsage(raw: unknown): UsageInfo | null {
  if (raw === null || typeof raw !== "object") return null;
  const record = raw as Record<string, unknown>;
  const input = Number(record.input_tokens ?? 0);
  const output = Number(record.output_tokens ?? 0);
  const cacheCreation = Number(record.cache_creation_tokens ?? 0);
  const cacheRead = Number(record.cache_read_tokens ?? 0);
  if (![input, output, cacheCreation, cacheRead].every((value) => Number.isFinite(value))) {
    return null;
  }
  return { input, output, cacheCreation, cacheRead, budget: input + output + cacheCreation + cacheRead };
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
  const res = await apiFetch(`/runs/${runId}/${decision}`, {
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
  const [usage, setUsage] = useState<UsageInfo | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const runIdRef = useRef<string | null>(null);

  const send = useCallback(async (message: string, sessionId?: string, web?: boolean) => {
    if (runState === "running") return;
    setItems((prev) => [...prev, { kind: "user", text: message }]);
    setRunState("running");
    setUsage(null); // 新 run 的用量从零起算
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      const { eventsUrl, runId } = await startRun(message, sessionId, web);
      runIdRef.current = runId;
      for await (const event of streamEvents(eventsUrl, controller.signal)) {
        setItems((prev) => applyEventTo(prev, event));
        if (event.type === "RUN_FINISHED") {
          const parsed = computeUsage(event.usage);
          if (parsed !== null) setUsage(parsed);
        }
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

  /** 会话恢复(T12-4):整批替换条目——经历史快照重建,不与当前条目合并。 */
  const replaceItems = useCallback((next: ChatItem[]) => {
    setItems(next);
    setUsage(null); // 历史快照没有 usage:用量只在恢复后的新 run 里累计
  }, []);

  /** 恢复会话:拉快照 → 重建消息与审批卡 → 回填仍挂起卡片的详情。 */
  const restore = useCallback(
    async (sessionId: string) => {
      const view = await loadHistory(sessionId);
      replaceItems(itemsFromHistory(view.messages, view.approvals));
      // 恢复态没有 SSE 订阅,审批详情照旧经 GET /runs/{id}/pending 拉一次;
      // 已裁决 / 已过期的记录端点会 409,且详情对历史卡片无意义,不拉。
      for (const record of view.approvals) {
        if (record.status === "pending") {
          void enrichPending(setItems, record.run_id, record.call_id);
        }
      }
    },
    [replaceItems],
  );

  const resolve = useCallback(
    async (
      callId: string,
      decision: "approve" | "deny",
      reason?: string,
      runId?: string | null,
    ): Promise<ResolveOutcome> => {
      // 恢复态卡片自带 run_id;实时事件产生的卡片沿用当前 run(T19)
      const targetRun = runId ?? runIdRef.current;
      if (targetRun === null) return { ok: false, expired: false, detail: "没有进行中的 run" };
      const outcome = await resolveApproval(targetRun, callId, decision, reason);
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

  return { items, runState, usage, send, stop, resolve, replaceItems, restore };
}

/** 挂起后拉 GET /runs/{id}/pending 填充卡片详情(T10-3 diff 预览);失败静默。 */
async function enrichPending(
  setItems: (updater: (prev: ChatItem[]) => ChatItem[]) => void,
  runId: string,
  callId: string,
): Promise<void> {
  try {
    const res = await apiFetch(`/runs/${runId}/pending`);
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
