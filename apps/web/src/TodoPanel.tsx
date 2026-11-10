/**
 * todo 三态面板(T12-4)。
 *
 * 数据源口径与内核一致(T10-5):三态 pending → in_progress → completed,
 * 清单条目来自 extractTodos(最后一个携带 items 的 todo_* 工具条目,整批
 * 替换语义)。清单为空不渲染——面板出现即代表本会话有过 todo 操作。
 */

import type { TodoItemView } from "./useChat";

const STATUS_LABEL: Record<TodoItemView["status"], string> = {
  pending: "待办",
  in_progress: "进行中",
  completed: "已完成",
};

export function TodoPanel({ todos }: { todos: TodoItemView[] }) {
  if (todos.length === 0) return null;
  const done = todos.filter((todo) => todo.status === "completed").length;
  return (
    <section className="todo-panel" aria-label="任务清单">
      <div className="todo-head">
        <span className="todo-title">任务清单</span>
        <span className="todo-progress">
          {done}/{todos.length} 完成
        </span>
      </div>
      <ul className="todo-list">
        {todos.map((todo) => (
          <li key={todo.id} className={`todo-item todo-${todo.status}`}>
            <span className="todo-status">{STATUS_LABEL[todo.status]}</span>
            <span className="todo-text">{todo.title}</span>
          </li>
        ))}
      </ul>
    </section>
  );
}
