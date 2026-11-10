/**
 * 聊天会话 hook(T12-1/T12-2):AG-UI 事件 → 聊天条目流的唯一装配点。
 *
 * 状态模型与协议一一对应:TEXT_MESSAGE_* 按 messageId 聚合成 assistant 条目
 * (delta 追加 = 流式渲染,无整段突兀);TOOL_CALL_* 按 toolCallId 聚合成工具
 * 条目(isError 经 AG-UI 扩展字段透出,错误卡片样式据此分派);CUSTOM(approval)
 * T12-3 接手,本阶段忽略不丢。
 *
 * 事件 → 条目的变换是纯函数(itemsFromEvents),vitest 结构回归直接喂录制的
 * AG-UI 帧(testdata/five-cards.json),hook 只是给纯函数接上了 React 状态。
 */

import { useCallback, useRef, useState } from "react";
import { startRun, streamEvents, type AguiEvent } from "./agui";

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
  | { kind: "error"; text: string };

export type RunState = "idle" | "running";

/** 单事件应用到条目数组(纯变换):applyEvent 的数组版,测试与 hook 共用。 */
export function applyEventTo(items: ChatItem[], event: AguiEvent): ChatItem[] {
  switch (event.type) {
    case "RUN_STARTED":
    case "TOOL_CALL_END":
      return items; // 框架锚点,条目状态已由 START/CONTENT 表达
    case "TEXT_MESSAGE_END":
      // 收口锚点:关消息(流式光标消失)。重构时曾当锚点吞掉导致 streaming 永真,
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
        { kind: "tool", id: event.toolCallId, name: event.toolCallName, args: "", result: null, isError: false },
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
      return items; // 审批 CUSTOM 事件:T12-3 交付审批 UI,本阶段不渲染不丢失
    case "RUN_FINISHED":
      return items;
    case "RUN_ERROR":
      return [...items, { kind: "error", text: `${event.code}: ${event.message}` }];
  }
}

/** 事件序列 → 条目(纯函数):结构回归测试的入口(useChat 同款语义)。 */
export function itemsFromEvents(events: AguiEvent[]): ChatItem[] {
  let items: ChatItem[] = [];
  for (const event of events) items = applyEventTo(items, event);
  return items;
}

export function useChat() {
  const [items, setItems] = useState<ChatItem[]>([]);
  const [runState, setRunState] = useState<RunState>("idle");
  const abortRef = useRef<AbortController | null>(null);

  const send = useCallback(async (message: string, sessionId?: string) => {
    if (runState === "running") return;
    setItems((prev) => [...prev, { kind: "user", text: message }]);
    setRunState("running");
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      const { eventsUrl } = await startRun(message, sessionId);
      for await (const event of streamEvents(eventsUrl, controller.signal)) {
        setItems((prev) => applyEventTo(prev, event));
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

  const stop = useCallback(() => {
    abortRef.current?.abort(); // 只断本地订阅:server 侧 run 继续跑完(断开即停推)
  }, []);

  return { items, runState, send, stop };
}
