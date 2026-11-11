/**
 * todo 三态面板(T12-4)。
 *
 * 数据源口径与内核一致(T10-5):三态 pending → in_progress → completed,
 * 清单条目来自 extractTodos(最后一个携带 items 的 todo_* 工具条目,整批
 * 替换语义)。清单为空不渲染——面板出现即代表本会话有过 todo 操作。
 *
 * T16:`todo-item todo-<status>` 语义 class 保留作 SSR 结构回归锚点。
 */

import { CheckCircle2, Circle, CircleDot, ListTodo } from "lucide-react";
import { cn } from "@/lib/utils";
import type { TodoItemView } from "./useChat";

const STATUS_LABEL: Record<TodoItemView["status"], string> = {
  pending: "待办",
  in_progress: "进行中",
  completed: "已完成",
};

const STATUS_ICON: Record<TodoItemView["status"], typeof Circle> = {
  pending: Circle,
  in_progress: CircleDot,
  completed: CheckCircle2,
};

const STATUS_COLOR: Record<TodoItemView["status"], string> = {
  pending: "text-muted-foreground",
  in_progress: "text-amber-600",
  completed: "text-emerald-600",
};

export function TodoPanel({ todos }: { todos: TodoItemView[] }) {
  if (todos.length === 0) return null;
  const done = todos.filter((todo) => todo.status === "completed").length;
  return (
    <section className="todo-panel shrink-0 border-t bg-card/60 px-5 py-3" aria-label="任务清单">
      <div className="mx-auto w-full max-w-3xl">
        <div className="todo-head mb-2 flex items-center justify-between">
          <span className="todo-title flex items-center gap-2 text-xs font-semibold">
            <ListTodo className="size-4 text-primary" />
            任务清单
          </span>
          <span className="todo-progress font-code text-[11px] text-muted-foreground">
            {done}/{todos.length} 完成
          </span>
        </div>
        <div className="mb-2.5 h-1 w-full overflow-hidden rounded-full bg-muted">
          <div
            className="h-full rounded-full bg-primary transition-all"
            style={{ width: `${(done / todos.length) * 100}%` }}
          />
        </div>
        <ul className="todo-list flex flex-wrap gap-1.5">
          {todos.map((todo) => {
            const Icon = STATUS_ICON[todo.status];
            return (
              <li
                key={todo.id}
                className={cn(
                  `todo-item todo-${todo.status}`,
                  "flex items-center gap-1.5 rounded-md border bg-card px-2 py-1 text-xs",
                )}
              >
                <Icon className={cn("size-3.5 shrink-0", STATUS_COLOR[todo.status])} />
                <span className="todo-status font-medium">{STATUS_LABEL[todo.status]}</span>
                <span
                  className={cn(
                    "todo-text",
                    todo.status === "completed" && "text-muted-foreground line-through",
                  )}
                >
                  {todo.title}
                </span>
              </li>
            );
          })}
        </ul>
      </div>
    </section>
  );
}
