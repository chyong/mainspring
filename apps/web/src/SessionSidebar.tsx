/**
 * 会话侧栏(T12-4):列表 / 新建 / 选择恢复 / 删除。
 *
 * 数据源 = 会话 REST(T11-4):GET /sessions 列表条目(创建序 + 活跃态),
 * 恢复动作由父组件执行(restore → itemsFromHistory),本组件只负责选择与
 * 状态展示。运行中禁用切换:切换会整批替换条目,会撕掉正在流式渲染的现场。
 *
 * T16:`sidebar-item active` 等语义 class 保留作 SSR 结构回归锚点,
 * 视觉由 Tailwind 令牌 + shadcn/ui 组件承担。
 * T17:列表只展示会话名称(首轮用户问题前缀),session_id 退为纯协议键;
 * 旧版 server 无 title 字段时降级显示「新会话」。
 */

import { MessageSquare, Plus, Sparkles, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type { SessionSummary } from "./agui";

export function SessionSidebar({
  sessions,
  activeId,
  busy,
  onSelect,
  onCreate,
  onDelete,
}: {
  sessions: SessionSummary[];
  activeId: string | null;
  /** 运行中(或加载中)时锁操作:与审批锁同口径,避免流现场被撕 */
  busy: boolean;
  onSelect: (sessionId: string) => void;
  onCreate: () => void;
  onDelete: (sessionId: string) => void;
}) {
  return (
    <aside className="sidebar flex h-dvh w-[264px] shrink-0 flex-col border-r border-sidebar-border bg-sidebar">
      <div className="flex items-center gap-2.5 px-4 py-4">
        <div className="flex size-8 items-center justify-center rounded-lg bg-primary text-primary-foreground shadow-sm">
          <Sparkles className="size-4" />
        </div>
        <div className="flex flex-col leading-tight">
          <span className="sidebar-title text-sm font-semibold">会话</span>
          <span className="text-[11px] text-muted-foreground">本地工作区</span>
        </div>
      </div>

      <div className="px-3 pb-3">
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="sidebar-new w-full justify-start gap-2"
          disabled={busy}
          onClick={onCreate}
          title="新建会话"
        >
          <Plus className="size-4" />
          新会话
        </Button>
      </div>

      <div className="px-4 pb-2 text-[10px] font-medium uppercase tracking-wider text-muted-foreground">
        最近
      </div>

      {sessions.length === 0 ? (
        <div className="sidebar-empty px-4 py-3 text-xs text-muted-foreground">还没有会话</div>
      ) : (
        <ul className="sidebar-list scroll-slim flex-1 space-y-1 overflow-y-auto px-2 pb-4">
          {sessions.map((session) => {
            const active = session.session_id === activeId;
            // 会话 ID 是协议键,不进可见文案;旧数据 / 空会话统一占位(T17)
            const name = session.title?.trim() || "新会话";
            return (
              <li key={session.session_id} className="group flex items-center gap-1">
                <button
                  type="button"
                  className={cn(
                    `sidebar-item${active ? " active" : ""}`,
                    "flex min-w-0 flex-1 flex-col items-start gap-1 rounded-lg px-2.5 py-2 text-left transition-colors",
                    active
                      ? "bg-sidebar-accent text-sidebar-accent-foreground"
                      : "hover:bg-sidebar-accent/60",
                  )}
                  disabled={busy}
                  onClick={() => onSelect(session.session_id)}
                  title={`${name} · ${session.message_count} 条消息`}
                >
                  <span className="sidebar-item-name flex w-full items-center gap-2 text-[13px]">
                    <MessageSquare className="size-3.5 shrink-0 text-muted-foreground" />
                    <span className="truncate">{name}</span>
                  </span>
                  <span className="sidebar-item-meta pl-5 text-[11px] text-muted-foreground">
                    {session.message_count} 条{session.active ? " · 活跃" : ""}
                  </span>
                </button>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  className="sidebar-delete size-7 shrink-0 text-muted-foreground opacity-0 hover:text-destructive group-hover:opacity-100 focus-visible:opacity-100"
                  disabled={busy}
                  onClick={() => onDelete(session.session_id)}
                  title="删除会话"
                >
                  <Trash2 className="size-3.5" />
                </Button>
              </li>
            );
          })}
        </ul>
      )}

      <div className="mt-auto border-t border-sidebar-border px-4 py-3 text-[11px] text-muted-foreground">
        AG-UI 1.0 · 本地回环
      </div>
    </aside>
  );
}
