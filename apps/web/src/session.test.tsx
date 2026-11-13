/**
 * T12-4 结构回归:历史快照重建、todo 三态提取、用量口径、侧栏面板渲染。
 *
 * 口径:
 * - itemsFromHistory 是「快照而非重放」——server history 端点是 store 持久化
 *   消息的结构化投影(不执行工具、不重算 diff),前端只做 tool_call_id 配对;
 * - extractTodos 与内核 T10-5 同源:todo_* 工具 payload 每次携带全量 items,
 *   整批替换,最后一个有效条目即当前清单;
 * - computeUsage 与内核 Usage.budget_tokens 公式一致:
 *   input + output + cache_creation + cache_read(reasoning 不另计)。
 */

import { describe, expect, it } from "vitest";
import { renderToString } from "react-dom/server";
import type { ApprovalRecord, HistoryMessage, SessionSummary } from "./agui";
import { computeUsage, extractTodos, itemsFromEvents, itemsFromHistory, type ChatItem, type TodoItemView } from "./useChat";
import { SessionSidebar } from "./SessionSidebar";
import { TodoPanel } from "./TodoPanel";
import { parseToolResult, parseUnifiedDiff } from "./payload";
import historyRecorded from "./testdata/history-restore.json";
import type { AguiEvent } from "./agui";

/* ------------------------------------------------------- 历史快照重建 */

const history: HistoryMessage[] = [
  {
    id: "m1",
    role: "user",
    content: "看看 src/app.py 再改成打招呼",
    tool_calls: [],
    tool_call_id: null,
    tool_is_error: false,
  },
  {
    id: "m2",
    role: "assistant",
    content: "",
    tool_calls: [
      { id: "c-read", name: "read_file", arguments: '{"path":"src/app.py"}' },
      { id: "c-edit", name: "edit_file", arguments: '{"path":"src/app.py"}' },
    ],
    tool_call_id: null,
    tool_is_error: false,
  },
  {
    id: "m3",
    role: "tool",
    content: '<tool_result>{"tool":"read_file","payload_version":1,"lines":[{"n":1,"text":"print(\'hello \')"}]}</tool_result>',
    tool_calls: [],
    tool_call_id: "c-read",
    tool_is_error: false,
  },
  {
    id: "m4",
    role: "tool",
    content: "工具执行失败:boom",
    tool_calls: [],
    tool_call_id: "c-edit",
    tool_is_error: true,
  },
  {
    id: "m5",
    role: "assistant",
    content: "改好了。",
    tool_calls: [],
    tool_call_id: null,
    tool_is_error: false,
  },
];

describe("itemsFromHistory:快照 → 条目(tool_call_id 配对)", () => {
  const items = itemsFromHistory(history);

  it("条目顺序与消息序一致:user → 两个 tool → assistant 收尾", () => {
    expect(items.map((item) => item.kind)).toEqual(["user", "tool", "tool", "assistant"]);
  });

  it("tool 条目经配对回填 result 与 isError;空 content 的 assistant 不产生气泡", () => {
    const tools = items.filter(
      (item): item is Extract<ChatItem, { kind: "tool" }> => item.kind === "tool",
    );
    expect(tools.map((item) => item.name)).toEqual(["read_file", "edit_file"]);
    expect(tools[0]?.result).toContain("read_file");
    expect(tools[0]?.isError).toBe(false);
    expect(tools[1]?.result).toBe("工具执行失败:boom");
    expect(tools[1]?.isError).toBe(true);
  });

  it("无配对结果的 tool_call(被中断的调用)result 为 null = 恢复后仍可辨运行中", () => {
    const truncated: HistoryMessage[] = [
      history[0] as HistoryMessage,
      {
        ...(history[1] as HistoryMessage),
        tool_calls: [(history[1] as HistoryMessage).tool_calls[0] as { id: string; name: string; arguments: string }],
      },
      // 对应的 tool 消息缺失
    ];
    const items = itemsFromHistory(truncated);
    const tool = items.find(
      (item): item is Extract<ChatItem, { kind: "tool" }> => item.kind === "tool",
    );
    expect(tool?.result).toBeNull();
  });

  it("未知 role(system 等)不进聊天区", () => {
    const withSystem: HistoryMessage[] = [
      {
        id: "m0",
        role: "system",
        content: "你是编码助手",
        tool_calls: [],
        tool_call_id: null,
        tool_is_error: false,
      },
      ...history,
    ];
    const kinds = itemsFromHistory(withSystem).map((item) => item.kind);
    expect(kinds).not.toContain("error");
    expect(kinds[0]).toBe("user");
  });
});

/* ------------------------------------------------------- T19:审批记录恢复 */

const approvalRecords: ApprovalRecord[] = [
  {
    run_id: "run-a",
    call_id: "c-pending",
    reason: "写操作需人工确认",
    status: "pending",
    decision: null,
    created_at: 1,
    resolved_at: null,
  },
  {
    run_id: "run-a",
    call_id: "c-approved",
    reason: "删除需确认",
    status: "resolved",
    decision: "approve",
    created_at: 2,
    resolved_at: 3,
  },
  {
    run_id: "run-b",
    call_id: "c-expired",
    reason: "审批窗已过期",
    status: "expired",
    decision: "deny",
    created_at: 4,
    resolved_at: 5,
  },
];

describe("itemsFromHistory:审批记录投影(T19,快照 additive)", () => {
  const items = itemsFromHistory(history, approvalRecords);
  const cards = items.filter(
    (item): item is Extract<ChatItem, { kind: "approval" }> => item.kind === "approval",
  );

  it("记录按挂起序追加在消息条目之后,每张卡带 run_id 供恢复态裁决", () => {
    expect(items.map((item) => item.kind)).toEqual([
      "user",
      "tool",
      "tool",
      "assistant",
      "approval",
      "approval",
      "approval",
    ]);
    expect(cards.map((item) => item.id)).toEqual(["c-pending", "c-approved", "c-expired"]);
    expect(cards.map((item) => item.runId)).toEqual(["run-a", "run-a", "run-b"]);
    expect(cards.every((item) => item.detail === null && item.reason !== "")).toBe(true);
  });

  it("pending / resolved / expired 三态各就位:待裁决可点,已裁决与过期只读", () => {
    expect([cards[0]?.resolved, cards[0]?.expired]).toEqual([null, false]);
    expect([cards[1]?.resolved, cards[1]?.expired]).toEqual(["approve", false]);
    expect([cards[2]?.resolved, cards[2]?.expired]).toEqual(["deny", true]);
  });

  it("旧版 server 无 approvals 字段:缺省空数组,消息恢复行为一字不变", () => {
    const legacy = itemsFromHistory(history);
    expect(legacy.some((item) => item.kind === "approval")).toBe(false);
    expect(legacy.map((item) => item.kind)).toEqual(["user", "tool", "tool", "assistant"]);
  });
});

/* ------------------------------------------------------- todo 三态提取 */

function todoToolItem(id: string, items: TodoItemView[]): Extract<ChatItem, { kind: "tool" }> {
  return {
    kind: "tool",
    id,
    name: "todo_update",
    args: "{}",
    result: `<tool_result>${JSON.stringify({
      tool: "todo_update",
      payload_version: 1,
      event: "update",
      items,
      count: items.length,
      text: "projection",
    })}</tool_result>`,
    isError: false,
  };
}

const boardA: TodoItemView[] = [
  { id: "t1", title: "读代码", status: "completed" },
  { id: "t2", title: "改代码", status: "in_progress" },
];
const boardB: TodoItemView[] = [
  { id: "t1", title: "读代码", status: "completed" },
  { id: "t2", title: "改代码", status: "completed" },
  { id: "t3", title: "写测试", status: "pending" },
];

describe("extractTodos:整批替换语义(与内核 T10-5 同源)", () => {
  it("最后一个携带有效 items 的 todo_* 条目即当前清单(三态严格保留)", () => {
    const items: ChatItem[] = [
      todoToolItem("t-a", boardA),
      { kind: "user", text: "继续" },
      todoToolItem("t-b", boardB),
    ];
    expect(extractTodos(items)).toEqual(boardB);
  });

  it("非 todo_* 工具与无 items 的 payload 不干扰清单", () => {
    const items: ChatItem[] = [
      todoToolItem("t-a", boardA),
      {
        kind: "tool",
        id: "c-bash",
        name: "bash",
        args: "{}",
        result: "<tool_result>{\"tool\":\"bash\",\"payload_version\":1,\"exit_code\":0}</tool_result>",
        isError: false,
      },
    ];
    expect(extractTodos(items)).toEqual(boardA);
  });

  it("畸形 items(状态不在三态内)整批拒绝,保留上一个有效清单", () => {
    const items: ChatItem[] = [
      todoToolItem("t-a", boardA),
      todoToolItem("t-b", [{ id: "t9", title: "坏数据", status: "cancelled" } as unknown as TodoItemView]),
    ];
    expect(extractTodos(items)).toEqual(boardA);
  });

  it("清单为空返回空数组(面板随之隐藏)", () => {
    expect(extractTodos([{ kind: "user", text: "hi" }])).toEqual([]);
  });
});

/* ------------------------------------------------------- 用量口径 */

describe("computeUsage:与内核 Usage.budget_tokens 公式一致", () => {
  it("budget = input + output + cache_creation + cache_read(reasoning 不另计)", () => {
    const usage = computeUsage({
      input_tokens: 100,
      output_tokens: 40,
      cache_creation_tokens: 30,
      cache_read_tokens: 200,
      reasoning_tokens: 15,
    });
    expect(usage).toEqual({
      input: 100,
      output: 40,
      cacheCreation: 30,
      cacheRead: 200,
      budget: 370, // 100 + 40 + 30 + 200;reasoning 15 不进预算
    });
  });

  it("字段缺失按 0;形状不对返回 null(不猜)", () => {
    expect(computeUsage({ input_tokens: 5 })).toEqual({
      input: 5,
      output: 0,
      cacheCreation: 0,
      cacheRead: 0,
      budget: 5,
    });
    expect(computeUsage(null)).toBeNull();
    expect(computeUsage("usage")).toBeNull();
    expect(computeUsage({ input_tokens: "abc" })).toBeNull();
  });
});

/* ------------------------------------------------------- 真实录制:恢复动线端到端 */

/**
 * T12-4 硬验收的录制回放:scripts/record_history_fixture.py 以 TestModel 驱动
 * 真工具(read/edit/todo)实跑,同一会话同时采集「直播 AG-UI 帧」与「history
 * 快照投影」两路数据;本组用例断言恢复路径重建出的事实与直播路径一致。
 */
const restoreFixture = historyRecorded as {
  frames: { data: AguiEvent }[];
  history: HistoryMessage[];
};
const liveItems: ChatItem[] = itemsFromEvents(restoreFixture.frames.map((frame) => frame.data));
const rebuiltItems: ChatItem[] = itemsFromHistory(restoreFixture.history);

const isTool = (item: ChatItem): item is Extract<ChatItem, { kind: "tool" }> => item.kind === "tool";

describe("会话恢复:真实录制快照 → 全量重建(快照而非重放)", () => {
  it("重建条目与直播路径的工具事实一致(名 / 参数 / 结果 / 错误位)", () => {
    const facts = (items: ChatItem[]) =>
      items.filter(isTool).map((item) => [item.name, item.args, item.result, item.isError]);
    expect(facts(rebuiltItems)).toEqual(facts(liveItems));
  });

  it("diff 全量重建:edit_file 的 unified_diff 原文进快照,行语义可完整解析", () => {
    const rebuiltEdit = rebuiltItems.filter(isTool).find((item) => item.name === "edit_file");
    expect(rebuiltEdit).toBeDefined();
    const { payload } = parseToolResult(rebuiltEdit?.result as string);
    const lines = parseUnifiedDiff(String(payload?.unified_diff));
    expect(lines.filter((line) => line.kind === "add").length).toBeGreaterThan(0);
    expect(lines.some((line) => line.text.includes("'hi, '"))).toBe(true);
    expect(lines.some((line) => line.text.includes("'hello '"))).toBe(true);
  });

  it("恢复后 todo 三态与清单事件严格一致(直播提取 == 快照提取)", () => {
    const todos = extractTodos(rebuiltItems);
    expect(todos.length).toBeGreaterThan(0);
    expect(todos.every((todo) => ["pending", "in_progress", "completed"].includes(todo.status))).toBe(
      true,
    );
    expect(todos).toEqual(extractTodos(liveItems));
    expect(todos.some((todo) => todo.title === "恢复后继续写测试")).toBe(true);
  });

  it("重建条目可辨文本轮次:最终回答进 assistant 条目且非流式", () => {
    const assistants = rebuiltItems.filter(
      (item): item is Extract<ChatItem, { kind: "assistant" }> => item.kind === "assistant",
    );
    expect(assistants).toHaveLength(1);
    expect(assistants[0]?.streaming).toBe(false);
    expect(assistants[0]?.text).not.toBe("");
  });
});

/* ------------------------------------------------------- 组件渲染关键面 */

describe("侧栏与 todo 面板:SSR 渲染关键面", () => {
  const sessions: SessionSummary[] = [
    {
      session_id: "s-abc",
      title: "读取项目结构",
      created_at: "2026-11-10T00:00:00",
      message_count: 4,
      active: false,
    },
    {
      session_id: "s-def",
      title: null, // 新会话尚无用户问题:降级占位
      created_at: "2026-11-10T01:00:00",
      message_count: 9,
      active: true,
    },
  ];

  it("侧栏:只展示会话名称 + 活跃高亮 + 消息数", () => {
    const html = renderToString(
      <SessionSidebar
        sessions={sessions}
        activeId="s-def"
        busy={false}
        onSelect={() => {}}
        onCreate={() => {}}
        onDelete={() => {}}
      />,
    );
    expect(html).toContain("读取项目结构");
    expect(html).toContain("新会话"); // title 为空:占位而非 ID
    // 会话 ID 不出现在可见文案或 tooltip:文本与 title 属性都不带
    expect(html).not.toContain("s-abc");
    expect(html).not.toContain("s-def");
    expect(html).toContain("sidebar-item active");
    expect(html).toContain("9 条");
    // shadcn/ui 基础类含 `disabled:` utility(出现在 class 里),断言锁的是
    // 「按钮未被禁用」这个属性,而不是 HTML 里有没有 disabled 这个子串。
    expect(html).not.toContain('disabled=""');
  });

  it("侧栏:旧版 server 无 title 字段时显示占位,不回退到会话 ID", () => {
    const legacy: SessionSummary[] = [
      {
        session_id: "sess_9f8e7d6c",
        created_at: "2026-11-10T00:00:00",
        message_count: 0,
        active: false,
      },
    ];
    const html = renderToString(
      <SessionSidebar
        sessions={legacy}
        activeId={null}
        busy={false}
        onSelect={() => {}}
        onCreate={() => {}}
        onDelete={() => {}}
      />,
    );
    expect(html).toContain("新会话");
    expect(html).not.toContain("sess_9f8e7d6c");
  });

  it("侧栏:运行中锁全部操作按钮;空列表有占位文案", () => {
    const html = renderToString(
      <SessionSidebar
        sessions={[]}
        activeId={null}
        busy={true}
        onSelect={() => {}}
        onCreate={() => {}}
        onDelete={() => {}}
      />,
    );
    expect(html).toContain("还没有会话");
    expect(html).toContain("disabled");
  });

  it("todo 面板:三态标签 + 进度计数;清单为空不渲染", () => {
    const mixed: TodoItemView[] = [
      { id: "t1", title: "读代码", status: "completed" },
      { id: "t2", title: "改代码", status: "in_progress" },
      { id: "t3", title: "写测试", status: "pending" },
    ];
    const html = renderToString(<TodoPanel todos={mixed} />);
    expect(html).toContain("待办");
    expect(html).toContain("进行中");
    expect(html).toContain("已完成");
    // SSR 文本插值被 React 注释节点(<!-- -->)分隔,断言用注释鲁棒的正则
    expect(html).toMatch(/1<!-- -->\/<!-- -->3<!-- --> 完成/);
    expect(html).toContain("todo-completed");

    expect(TodoPanel({ todos: [] })).toBeNull();
  });
});
