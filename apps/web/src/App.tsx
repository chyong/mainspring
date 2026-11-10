import { useCallback, useRef, useState } from "react";
import { ApprovalCard } from "./ApprovalCard";
import { ToolCard } from "./ToolCard";
import { useChat } from "./useChat";

export default function App() {
  const { items, runState, send, stop, resolve } = useChat();
  const [draft, setDraft] = useState("");
  const listRef = useRef<HTMLDivElement>(null);

  const submit = useCallback(() => {
    const text = draft.trim();
    if (text === "" || runState === "running") return;
    setDraft("");
    void send(text).then(() => {
      listRef.current?.scrollTo({ top: listRef.current.scrollHeight });
    });
  }, [draft, runState, send]);

  return (
    <div className="chat">
      <header className="chat-header">
        <span className="chat-title">mainspring</span>
        <span className={`chat-state chat-state-${runState}`}>
          {runState === "running" ? "运行中" : "空闲"}
        </span>
      </header>
      <div className="chat-items" ref={listRef}>
        {items.map((item, i) => {
          switch (item.kind) {
            case "user":
              return (
                <div key={i} className="bubble bubble-user">
                  {item.text}
                </div>
              );
            case "assistant":
              return (
                <div key={i} className={`bubble bubble-assistant${item.streaming ? " streaming" : ""}`}>
                  {item.text}
                  {item.streaming && <span className="cursor" />}
                </div>
              );
            case "tool":
              return <ToolCard key={i} item={item} />;
            case "approval":
              return <ApprovalCard key={i} item={item} onResolve={resolve} />;
            case "error":
              return (
                <div key={i} className="bubble bubble-error">
                  {item.text}
                </div>
              );
          }
        })}
      </div>
      <footer className="chat-input">
        <textarea
          value={draft}
          placeholder="输入消息,Enter 发送,Shift+Enter 换行"
          rows={2}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              submit();
            }
          }}
        />
        {runState === "running" ? (
          <button type="button" onClick={stop}>
            断开
          </button>
        ) : (
          <button type="button" onClick={submit} disabled={draft.trim() === ""}>
            发送
          </button>
        )}
      </footer>
    </div>
  );
}
