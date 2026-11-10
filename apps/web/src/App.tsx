/**
 * 产品动线装配(T12-1 骨架 + T12-4 侧栏 / todo / 用量)。
 *
 * 布局:左侧会话侧栏 + 右侧聊天主区;todo 面板挂在主区顶部(有清单才出现),
 * 用量显示在头部(最近一次 RUN_FINISHED,口径 = 内核 budget_tokens)。
 *
 * 会话口径:发送时无活跃会话则先自动创建(POST /runs 对未知 session_id
 * 显式 404,server 不做隐式建会话);恢复走历史快照(restore → itemsFromHistory),
 * 整批替换条目,运行中锁操作与审批卡片同口径。
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { ApprovalCard } from "./ApprovalCard";
import { SessionSidebar } from "./SessionSidebar";
import { TodoPanel } from "./TodoPanel";
import { ToolCard } from "./ToolCard";
import { createSession, deleteSession, getToken, listSessions, setToken, type SessionSummary } from "./agui";
import { extractTodos, useChat, type UsageInfo } from "./useChat";

export default function App() {
  const { items, runState, usage, send, stop, resolve, replaceItems, restore } = useChat();
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const listRef = useRef<HTMLDivElement>(null);
  const busy = runState === "running";
  const todos = extractTodos(items);

  const refreshSessions = useCallback(() => {
    void listSessions()
      .then(setSessions)
      .catch((err: unknown) => setNotice(err instanceof Error ? err.message : String(err)));
  }, []);

  useEffect(() => {
    refreshSessions();
  }, [refreshSessions]);

  const showNotice = useCallback((err: unknown) => {
    setNotice(err instanceof Error ? err.message : String(err));
  }, []);

  const selectSession = useCallback(
    (sessionId: string) => {
      if (busy) return;
      setActiveId(sessionId);
      restore(sessionId).catch(showNotice);
    },
    [busy, restore, showNotice],
  );

  const newSession = useCallback(() => {
    if (busy) return;
    void createSession()
      .then((created) => {
        setActiveId(created.session_id);
        replaceItems([]);
        refreshSessions();
      })
      .catch(showNotice);
  }, [busy, replaceItems, refreshSessions, showNotice]);

  const removeSession = useCallback(
    (sessionId: string) => {
      if (busy) return;
      void deleteSession(sessionId)
        .then(() => {
          if (sessionId === activeId) {
            setActiveId(null);
            replaceItems([]);
          }
          refreshSessions();
        })
        .catch(showNotice);
    },
    [busy, activeId, replaceItems, refreshSessions, showNotice],
  );

  const submit = useCallback(() => {
    const text = draft.trim();
    if (text === "" || busy) return;
    setDraft("");
    // 无活跃会话先补建:POST /runs 对未知 session_id 是显式 404,不做隐式建会话
    const ensure = activeId !== null ? Promise.resolve(activeId) : createSession().then((created) => {
      setActiveId(created.session_id);
      refreshSessions();
      return created.session_id;
    });
    void ensure
      .then((sessionId) => send(text, sessionId))
      .then(() => {
        listRef.current?.scrollTo({ top: listRef.current.scrollHeight });
        refreshSessions(); // 消息数与活跃态变了
      })
      .catch(showNotice);
  }, [draft, busy, activeId, send, refreshSessions, showNotice]);

  return (
    <div className="shell">
      <SessionSidebar
        sessions={sessions}
        activeId={activeId}
        busy={busy}
        onSelect={selectSession}
        onCreate={newSession}
        onDelete={removeSession}
      />
      <div className="chat">
        <header className="chat-header">
          <span className="chat-title">mainspring</span>
          <TokenInput />
          <UsageBadge usage={usage} />
          <span className={`chat-state chat-state-${runState}`}>
            {runState === "running" ? "运行中" : "空闲"}
          </span>
        </header>
        {notice !== null && (
          <div className="chat-notice" role="alert">
            {notice}
            <button
              type="button"
              className="chat-notice-close"
              onClick={() => setNotice(null)}
              aria-label="关闭提示"
            >
              ✕
            </button>
          </div>
        )}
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
                  <div
                    key={i}
                    className={`bubble bubble-assistant${item.streaming ? " streaming" : ""}`}
                  >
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
        <TodoPanel todos={todos} />
        <footer className="chat-input">
          <textarea
            value={draft}
            placeholder={
              activeId === null
                ? "输入消息(将自动新建会话),Enter 发送,Shift+Enter 换行"
                : "输入消息,Enter 发送,Shift+Enter 换行"
            }
            rows={2}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                submit();
              }
            }}
          />
          {busy ? (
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
    </div>
  );
}

/** 用量徽标:最近一次 RUN_FINISHED;budget = input + output + cache_creation + cache_read。 */
function UsageBadge({ usage }: { usage: UsageInfo | null }) {
  if (usage === null) return null;
  return (
    <span className="usage-badge" title="最近一次 run 的用量(内核口径)">
      {usage.budget.toLocaleString()} tok
    </span>
  );
}

/**
 * 单机令牌输入(T11-6 / P0-1):server 开鉴权时填入 Bearer 令牌,存 localStorage;
 * 清空即撤销。未填 = 本地回环关闭鉴权的默认态,所有请求不带 Authorization。
 */
function TokenInput() {
  const [value, setValue] = useState<string>(() => getToken() ?? "");
  return (
    <input
      type="password"
      className="token-input"
      placeholder="Bearer 令牌(可选)"
      aria-label="Bearer 令牌"
      value={value}
      onChange={(e) => {
        setValue(e.target.value);
        setToken(e.target.value.trim());
      }}
    />
  );
}
