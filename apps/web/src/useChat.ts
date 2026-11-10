/**
 * 聊天会话 hook(T12-1):AG-UI 事件 → 聊天条目流的唯一装配点。
 *
 * 状态模型与协议一一对应:TEXT_MESSAGE_* 按 messageId 聚合成 assistant 条目
 * (delta 追加 = 流式渲染,无整段突兀);TOOL_CALL_* 按 toolCallId 聚合成工具条目;
 * CUSTOM(approval)本卡不处理(T12-3 交付审批 UI),先忽略不丢。
 */

import {
  useCallback,
  useRef,
  useState,
  type Dispatch,
  type SetStateAction,
} from "react";
import { startRun, streamEvents, type AguiEvent } from "./agui";

export type ChatItem =
  | { kind: "user"; text: string }
  | { kind: "assistant"; id: string; text: string; streaming: boolean }
  | { kind: "tool"; id: string; name: string; args: string; result: string | null }
  | { kind: "error"; text: string };

export type RunState = "idle" | "running";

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
        applyEvent(setItems, event);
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

function applyEvent(
  setItems: Dispatch<SetStateAction<ChatItem[]>>,
  event: AguiEvent,
): void {
  switch (event.type) {
    case "RUN_STARTED":
    case "TEXT_MESSAGE_END":
    case "TOOL_CALL_END":
      return; // 框架锚点,条目状态已由 START/CONTENT 表达
    case "TEXT_MESSAGE_START":
      setItems((prev) => [
        ...prev,
        { kind: "assistant", id: event.messageId, text: "", streaming: true },
      ]);
      return;
    case "TEXT_MESSAGE_CONTENT":
      setItems((prev) =>
        prev.map((item) =>
          item.kind === "assistant" && item.id === event.messageId
            ? { ...item, text: item.text + event.delta }
            : item,
        ),
      );
      return;
    case "TOOL_CALL_START":
      setItems((prev) => [
        ...prev,
        { kind: "tool", id: event.toolCallId, name: event.toolCallName, args: "", result: null },
      ]);
      return;
    case "TOOL_CALL_ARGS":
      setItems((prev) =>
        prev.map((item) =>
          item.kind === "tool" && item.id === event.toolCallId
            ? { ...item, args: item.args + event.delta }
            : item,
        ),
      );
      return;
    case "TOOL_CALL_RESULT":
      setItems((prev) =>
        prev.map((item) =>
          item.kind === "tool" && item.id === event.toolCallId
            ? { ...item, result: event.content }
            : item,
        ),
      );
      return;
    case "CUSTOM":
      return; // 审批 CUSTOM 事件:T12-3 交付审批 UI,本卡不渲染不丢失
    case "RUN_FINISHED":
      return;
    case "RUN_ERROR":
      setItems((prev) => [...prev, { kind: "error", text: `${event.code}: ${event.message}` }]);
      return;
  }
}
