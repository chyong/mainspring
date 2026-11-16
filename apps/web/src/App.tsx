/**
 * 产品动线装配(T12-1 骨架 + T12-4 侧栏 / todo / 用量;T16 视觉层换 shadcn/ui)。
 *
 * 布局:左侧会话侧栏 + 右侧聊天主区;todo 面板挂在主区顶部(有清单才出现),
 * 用量显示在头部(最近一次 RUN_FINISHED,口径 = 内核 budget_tokens)。
 *
 * 会话口径:发送时无活跃会话则先自动创建(POST /runs 对未知 session_id
 * 显式 404,server 不做隐式建会话);恢复走历史快照(restore → itemsFromHistory),
 * 整批替换条目,运行中锁操作与审批卡片同口径。
 *
 * 视觉层:布局 / 令牌 / 组件全部走 Tailwind v4 + shadcn/ui(src/components/ui)。
 * 旧语义 class(bubble / chat-state / attach-chip 等)保留作结构回归锚点,
 * 不是样式来源——vitest 的 SSR 断言锁的是结构,不是像素。
 */

import { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Bot,
  Coins,
  Globe,
  KeyRound,
  Loader2,
  Paperclip,
  Send,
  Sparkles,
  Square,
  X,
} from "lucide-react";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import { ApprovalCard } from "./ApprovalCard";
import { Markdown } from "./Markdown";
import { SessionSidebar } from "./SessionSidebar";
import { TodoPanel } from "./TodoPanel";
import { ToolCard } from "./ToolCard";
import {
  attachmentNote,
  createSession,
  deleteSession,
  getToken,
  listSessions,
  setToken,
  type SessionSummary,
  uploadFiles,
} from "./agui";
import { extractTodos, useChat, type UsageInfo } from "./useChat";

export default function App() {
  const { items, runState, usage, send, stop, resolve, replaceItems, restore } = useChat();
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  // 附件暂存(⑤):选中未发送;发送时先 POST /uploads 落盘,相对路径拼进消息头
  const [pendingFiles, setPendingFiles] = useState<File[]>([]);
  const [uploading, setUploading] = useState(false);
  // 联网开关(⑬):每 run 随 POST /runs 下发;localStorage 持久化,缺省开
  const [webEnabled, setWebEnabled] = useState<boolean>(
    () => localStorage.getItem("mainspring.webEnabled") !== "0",
  );
  const toggleWeb = useCallback(() => {
    setWebEnabled((prev) => {
      localStorage.setItem("mainspring.webEnabled", prev ? "0" : "1");
      return !prev;
    });
  }, []);
  const listRef = useRef<HTMLDivElement>(null);
  /**
   * 贴底跟随:用户停在底部附近(距底 < 80px)时,新气泡与流式内容自动下滚;
   * 用户向上翻阅历史时不打扰。发消息强制置回 true——发送者必然想看到自己的气泡。
   */
  const atBottomRef = useRef(true);
  const busy = runState === "running" || uploading;
  const todos = extractTodos(items);

  const refreshSessions = useCallback(() => {
    void listSessions()
      .then(setSessions)
      .catch((err: unknown) => setNotice(err instanceof Error ? err.message : String(err)));
  }, []);

  useEffect(() => {
    refreshSessions();
  }, [refreshSessions]);

  // 条目变化(新气泡 / 流式 token / 工具卡)且用户贴底时,滚到最新内容。
  // rAF 等一帧让 DOM 先提交,scrollHeight 才包含刚追加的节点。
  useEffect(() => {
    if (!atBottomRef.current) return;
    requestAnimationFrame(() => {
      listRef.current?.scrollTo({ top: listRef.current.scrollHeight });
    });
  }, [items]);

  const showNotice = useCallback((err: unknown) => {
    setNotice(err instanceof Error ? err.message : String(err));
  }, []);

  /**
   * 恢复 / 裁决刷新后滚到消息末尾:审批卡追加在条目尾部(挂起通常发生在最后一轮),
   * 不滚动的话页面停在顶部、卡片又被任务清单区域切住,用户等于还是看不见。
   */
  const restoreAndScroll = useCallback(
    (sessionId: string) =>
      restore(sessionId).then(() => {
        requestAnimationFrame(() => {
          const list = listRef.current;
          if (list !== null) list.scrollTo({ top: list.scrollHeight });
        });
      }),
    [restore],
  );

  /**
   * T19:恢复态审批卡来自 history 快照,没有 SSE 订阅者。裁决成功后按快照重拉
   * 一次,把内核续跑产生的消息与审批状态同步回来;410/409 失败面不动条目
   * (过期态由 useChat.resolve 标在卡片上)。实时卡片(runId 为空)仍靠事件流。
   */
  const handleResolve = useCallback(
    async (
      callId: string,
      decision: "approve" | "deny",
      reason?: string,
      runId?: string | null,
    ) => {
      const outcome = await resolve(callId, decision, reason, runId);
      if (outcome.ok && runId && activeId !== null) {
        restoreAndScroll(activeId).catch(showNotice);
      }
      return outcome;
    },
    [resolve, activeId, restoreAndScroll, showNotice],
  );

  const selectSession = useCallback(
    (sessionId: string) => {
      if (busy) return;
      setActiveId(sessionId);
      restoreAndScroll(sessionId).catch(showNotice);
    },
    [busy, restoreAndScroll, showNotice],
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
    if ((text === "" && pendingFiles.length === 0) || busy) return;
    setDraft("");
    const files = pendingFiles;
    setPendingFiles([]);
    if (files.length > 0) setUploading(true);
    atBottomRef.current = true; // 发送即强制贴底:新气泡与回答必须看得见
    // 无活跃会话先补建:POST /runs 对未知 session_id 是显式 404,不做隐式建会话
    const ensure = activeId !== null ? Promise.resolve(activeId) : createSession().then((created) => {
      setActiveId(created.session_id);
      refreshSessions();
      return created.session_id;
    });
    void ensure
      .then((sessionId) => {
        if (files.length === 0) return { sessionId, message: text };
        // 附件先落盘 + 应用端解析(POST /uploads),消息头指向可读文本副本;
        // 不可解析的类型跳过并把原因告诉用户,不让模型读到乱码还以为读到了内容
        return uploadFiles(files).then((uploaded) => {
          const dropped = uploaded.filter((file) => file.readable === false);
          const clipped = uploaded.filter((file) => file.truncated === true);
          const warnings = [
            dropped.length > 0
              ? `以下附件无法解析,已跳过:${dropped
                  .map((file) => `${file.name}(${file.reason ?? "未知原因"})`)
                  .join("、")}`
              : "",
            clipped.length > 0
              ? `以下附件解析结果超过长度上限,只保留前部分:${clipped
                  .map((file) => file.name)
                  .join("、")}`
              : "",
          ].filter((line) => line !== "");
          if (warnings.length > 0) showNotice(new Error(warnings.join(";")));
          const note = attachmentNote(uploaded);
          if (note === "" && text === "") throw new Error("附件均无法解析,消息未发送");
          return {
            sessionId,
            message: note === "" ? text : text === "" ? note : `${note}\n${text}`,
          };
        });
      })
      .then(({ sessionId, message }) => send(message, sessionId, webEnabled))
      .then(() => {
        // 终态不再手动滚动:贴底跟随 effect 已覆盖全程(send 的 promise 要到
        // run 终态才 resolve,在这里滚会迟到整个回答的时长)
        refreshSessions(); // 消息数与活跃态变了
      })
      .catch((err: unknown) => {
        // 上传/发送失败:附件与草稿都还原,不让用户重敲
        setPendingFiles((prev) => [...files, ...prev]);
        if (text !== "") setDraft((prev) => (prev === "" ? text : prev));
        showNotice(err);
      })
      .finally(() => setUploading(false));
  }, [draft, pendingFiles, busy, activeId, send, refreshSessions, showNotice, webEnabled]);

  return (
    <div className="shell flex h-dvh w-full overflow-hidden bg-background">
      <SessionSidebar
        sessions={sessions}
        activeId={activeId}
        busy={busy}
        onSelect={selectSession}
        onCreate={newSession}
        onDelete={removeSession}
      />
      <main className="chat flex min-w-0 flex-1 flex-col">
        <header className="chat-header flex h-14 shrink-0 items-center gap-3 border-b bg-card/80 px-5 backdrop-blur-sm">
          <div className="flex size-8 items-center justify-center rounded-lg bg-primary text-primary-foreground shadow-sm">
            <Bot className="size-4" />
          </div>
          <div className="flex flex-col leading-tight">
            <span className="chat-title text-sm font-semibold tracking-tight">mainspring</span>
            <span className="text-[10px] text-muted-foreground">Agent 工作台</span>
          </div>
          <Badge variant="outline" className="ml-1 hidden font-code text-[10px] sm:inline-flex">
            AG-UI 1.0
          </Badge>
          <div className="ml-auto flex items-center gap-2">
            <UsageBadge usage={usage} />
            <TokenInput />
            <Badge
              variant={runState === "running" ? "default" : "secondary"}
              className={cn("chat-state", `chat-state-${runState}`, "gap-1.5 font-normal")}
            >
              <span
                className={cn(
                  "size-1.5 rounded-full",
                  runState === "running"
                    ? "animate-pulse bg-primary-foreground"
                    : "bg-muted-foreground",
                )}
              />
              {runState === "running" ? "运行中" : "空闲"}
            </Badge>
          </div>
        </header>

        {notice !== null && (
          <Alert variant="destructive" className="chat-notice mx-5 mt-3 py-2">
            <AlertTriangle className="size-4" />
            <AlertDescription className="flex-1">{notice}</AlertDescription>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="chat-notice-close size-6 shrink-0"
              onClick={() => setNotice(null)}
              aria-label="关闭提示"
            >
              <X className="size-3.5" />
            </Button>
          </Alert>
        )}

        <div
          className="chat-items scroll-slim flex-1 overflow-y-auto px-5 py-6"
          ref={listRef}
          onScroll={() => {
            const el = listRef.current;
            if (el !== null) {
              atBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
            }
          }}
        >
          <div className="mx-auto flex min-h-full w-full max-w-3xl flex-col gap-4">
            {items.length === 0 && (
              <div className="flex flex-1 flex-col items-center justify-center gap-4 py-10 text-center">
                <div className="flex size-14 items-center justify-center rounded-2xl border bg-card shadow-sm">
                  <Sparkles className="size-7 text-primary" />
                </div>
                <div>
                  <p className="text-base font-semibold">开始一段新对话</p>
                  <p className="mt-1 max-w-sm text-sm leading-relaxed text-muted-foreground">
                    描述任务,mainspring 会调用工具逐步完成,并把每一步过程摊开给你看
                  </p>
                </div>
              </div>
            )}
            {items.map((item, i) => {
              switch (item.kind) {
                case "user":
                  return (
                    <div key={i} className="flex justify-end">
                      <div className="bubble bubble-user max-w-[78%] rounded-2xl rounded-tr-sm bg-primary px-4 py-2.5 text-sm leading-relaxed whitespace-pre-wrap break-words text-primary-foreground shadow-sm">
                        {item.text}
                      </div>
                    </div>
                  );
                case "assistant":
                  return (
                    <div key={i} className="flex items-start gap-2.5">
                      <div className="mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-lg border bg-card text-primary shadow-sm">
                        <Bot className="size-4" />
                      </div>
                      <div
                        className={cn(
                          "bubble bubble-assistant",
                          item.streaming && "streaming streaming-caret",
                          "max-w-[78%] rounded-2xl rounded-tl-sm border bg-card px-4 py-2.5 text-sm leading-relaxed break-words shadow-sm",
                        )}
                      >
                        <Markdown text={item.text} />
                      </div>
                    </div>
                  );
                case "tool":
                  return <ToolCard key={i} item={item} />;
                case "approval":
                  return <ApprovalCard key={i} item={item} onResolve={handleResolve} />;
                case "error":
                  return (
                    <Alert key={i} variant="destructive" className="bubble bubble-error">
                      <AlertTriangle className="size-4" />
                      <AlertDescription>{item.text}</AlertDescription>
                    </Alert>
                  );
              }
            })}
          </div>
        </div>

        <TodoPanel todos={todos} />

        <footer className="chat-input shrink-0 border-t bg-card/60 px-5 py-4">
          <div className="mx-auto w-full max-w-3xl">
            <div className="overflow-hidden rounded-xl border bg-card shadow-sm transition-shadow focus-within:ring-2 focus-within:ring-ring/25">
              {pendingFiles.length > 0 && (
                <div className="attach-chips flex flex-wrap gap-2 border-b bg-muted/30 px-3 py-2.5">
                  {pendingFiles.map((file, i) => (
                    <span
                      key={`${file.name}-${i}`}
                      className="attach-chip inline-flex items-center gap-1.5 rounded-full border bg-card px-2.5 py-1 text-xs"
                    >
                      <Paperclip className="size-3 text-muted-foreground" />
                      {file.name}
                      <button
                        type="button"
                        className="cursor-pointer text-muted-foreground transition-colors hover:text-destructive"
                        onClick={() =>
                          setPendingFiles((prev) => prev.filter((_, j) => j !== i))
                        }
                        aria-label={`移除 ${file.name}`}
                      >
                        <X className="size-3" />
                      </button>
                    </span>
                  ))}
                </div>
              )}
              <Textarea
                className="min-h-[92px] w-full resize-none rounded-none border-0 bg-transparent px-4 py-3 shadow-none focus-visible:ring-0"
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
              <div className="flex flex-wrap items-center gap-2 border-t bg-muted/30 px-2.5 py-2">
                <label
                  className="attach-button inline-flex cursor-pointer items-center gap-1.5 rounded-md px-2.5 py-1.5 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground"
                  title="附加文件(发送时上传到工作区)"
                >
                  <Paperclip className="size-3.5" />
                  附件
                  <input
                    type="file"
                    multiple
                    hidden
                    onChange={(e) => {
                      const picked = Array.from(e.target.files ?? []);
                      if (picked.length > 0) setPendingFiles((prev) => [...prev, ...picked]);
                      e.target.value = ""; // 允许重复选同一个文件
                    }}
                  />
                </label>
                <div className="flex items-center gap-2 rounded-md px-1.5 py-1 text-xs text-muted-foreground">
                  <Globe className={cn("size-3.5", webEnabled && "text-primary")} />
                  <span>联网</span>
                  <Switch
                    className="web-toggle"
                    checked={webEnabled}
                    onCheckedChange={() => toggleWeb()}
                    aria-label="联网搜索"
                    title={
                      webEnabled
                        ? "联网搜索:开(点击关闭;--no-web 启动时服务端仍会拒绝)"
                        : "联网搜索:关(本次发送不带 web_search / web_fetch)"
                    }
                  />
                </div>
                <span className="ml-auto hidden text-[11px] text-muted-foreground sm:block">
                  Enter 发送 · Shift+Enter 换行
                </span>
                {runState === "running" ? (
                  <Button type="button" size="sm" variant="outline" className="h-8 gap-1.5 px-3" onClick={stop}>
                    <Square className="size-3 fill-current" />
                    断开
                  </Button>
                ) : (
                  <Button
                    type="button"
                    size="sm"
                    className="h-8 gap-1.5 px-3"
                    onClick={submit}
                    disabled={(draft.trim() === "" && pendingFiles.length === 0) || uploading}
                  >
                    {uploading ? <Loader2 className="size-3.5 animate-spin" /> : <Send className="size-3.5" />}
                    {uploading ? "上传中" : "发送"}
                  </Button>
                )}
              </div>
            </div>
            <p className="mt-2 text-center text-[11px] text-muted-foreground">
              工具调用、审批与用量都来自 AG-UI 事件流 · 令牌仅存本地
            </p>
          </div>
        </footer>
      </main>
    </div>
  );
}

/** 用量徽标:最近一次 RUN_FINISHED;budget = input + output + cache_creation + cache_read。 */
function UsageBadge({ usage }: { usage: UsageInfo | null }) {
  if (usage === null) return null;
  return (
    <Badge
      variant="secondary"
      className="usage-badge gap-1 font-code font-normal"
      title="最近一次 run 的用量(内核口径)"
    >
      <Coins className="size-3" />
      {usage.budget.toLocaleString()} tok
    </Badge>
  );
}

/**
 * 单机令牌输入(T11-6 / P0-1):server 开鉴权时填入 Bearer 令牌,存 localStorage;
 * 清空即撤销。未填 = 本地回环关闭鉴权的默认态,所有请求不带 Authorization。
 */
function TokenInput() {
  const [value, setValue] = useState<string>(() => getToken() ?? "");
  return (
    <div className="relative hidden md:block">
      <KeyRound className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
      <Input
        type="password"
        className="token-input h-8 w-[170px] pl-8 text-xs"
        placeholder="Bearer 令牌(可选)"
        aria-label="Bearer 令牌"
        value={value}
        onChange={(e) => {
          setValue(e.target.value);
          setToken(e.target.value.trim());
        }}
      />
    </div>
  );
}
