/**
 * 会话侧栏(T12-4):列表 / 新建 / 选择恢复 / 删除。
 *
 * 数据源 = 会话 REST(T11-4):GET /sessions 列表条目(创建序 + 活跃态),
 * 恢复动作由父组件执行(restore → itemsFromHistory),本组件只负责选择与
 * 状态展示。运行中禁用切换:切换会整批替换条目,会撕掉正在流式渲染的现场。
 */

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
    <aside className="sidebar">
      <div className="sidebar-head">
        <span className="sidebar-title">会话</span>
        <button
          type="button"
          className="sidebar-new"
          disabled={busy}
          onClick={onCreate}
          title="新建会话"
        >
          ＋ 新会话
        </button>
      </div>
      {sessions.length === 0 ? (
        <div className="sidebar-empty">还没有会话</div>
      ) : (
        <ul className="sidebar-list">
          {sessions.map((session) => (
            <li key={session.session_id}>
              <button
                type="button"
                className={`sidebar-item${session.session_id === activeId ? " active" : ""}`}
                disabled={busy}
                onClick={() => onSelect(session.session_id)}
                title={`${session.session_id} · ${session.message_count} 条消息`}
              >
                <span className="sidebar-item-name">{session.session_id}</span>
                <span className="sidebar-item-meta">
                  {session.message_count} 条{session.active ? " · 活跃" : ""}
                </span>
              </button>
              <button
                type="button"
                className="sidebar-delete"
                disabled={busy}
                onClick={() => onDelete(session.session_id)}
                title="删除会话"
              >
                ✕
              </button>
            </li>
          ))}
        </ul>
      )}
    </aside>
  );
}
