/**
 * T12-2 结构回归:录制的 AG-UI 事件流(testdata/five-cards.json,真工具实跑)
 * 喂 itemsFromEvents 后断言五类卡片的条目形状,再 SSR 渲染断言关键 UI 面。
 *
 * 口径:「视觉回归」的协议层实现——事件形状由 Python 侧逐类型快照锁定,
 * 条目与渲染结构由本文件锁定;两侧任一漂移即红。浏览器像素级回归待 T12-6。
 */

import { describe, expect, it } from "vitest";
import { renderToString } from "react-dom/server";
import recorded from "./testdata/five-cards.json";
import approvalRecorded from "./testdata/approval-flow.json";
import { parseToolResult, parseUnifiedDiff, downloadTarget, summarizeArgs } from "./payload";
import { itemsFromEvents, type ChatItem } from "./useChat";
import { ToolCard } from "./ToolCard";
import { ApprovalCard } from "./ApprovalCard";
import type { AguiEvent } from "./agui";

const events = recorded as { data: AguiEvent }[];
const items: ChatItem[] = itemsFromEvents(events.map((frame) => frame.data));
const toolItems = items.filter((item): item is Extract<ChatItem, { kind: "tool" }> => item.kind === "tool");

describe("五类工具卡片:录制回放 → 条目形状", () => {
  it("五类工具各产生一个 tool 条目,isError 全 false", () => {
    expect(toolItems.map((item) => item.name)).toEqual([
      "read_file",
      "grep",
      "glob",
      "bash",
      "edit_file",
    ]);
    expect(toolItems.every((item) => item.isError === false)).toBe(true);
    expect(toolItems.every((item) => item.result !== null)).toBe(true);
    expect(toolItems.every((item) => item.args !== "")).toBe(true);
  });

  it("文本流聚合成最终回答(流式 delta 拼接)", () => {
    const assistants = items.filter(
      (item): item is Extract<ChatItem, { kind: "assistant" }> => item.kind === "assistant",
    );
    expect(assistants.at(-1)?.text).toBe("五个工具都跑完了,任务完成。");
    expect(assistants.every((item) => item.streaming === false)).toBe(true);
  });

  it("payload 解析:read_file 结构化、错误路径纯文本回退", () => {
    const readItem = toolItems[0];
    const { payload } = parseToolResult(readItem.result as string);
    expect(payload?.tool).toBe("read_file");
    expect((payload?.lines as { n: number }[]).length).toBeGreaterThan(0);

    const error = parseToolResult("<tool_result>\n工具执行失败:boom\n</tool_result>");
    expect(error.payload).toBeNull();
    expect(error.text).toBe("工具执行失败:boom");
  });

  it("diff 语义只来自 payload.unified_diff:+/- 行与编辑内容严格对应", () => {
    const editItem = toolItems[4];
    const { payload } = parseToolResult(editItem.result as string);
    const lines = parseUnifiedDiff(String(payload?.unified_diff));
    const added = lines.filter((line) => line.kind === "add");
    const removed = lines.filter((line) => line.kind === "del");
    expect(added).toHaveLength(1);
    expect(removed).toHaveLength(1);
    expect(added[0]?.text).toContain("'hi, '");
    expect(removed[0]?.text).toContain("'hello '");
  });

  it("参数摘要:JSON 取首键值,截断带省略号", () => {
    expect(summarizeArgs(toolItems[0].args)).toBe("path=src/app.py");
    expect(summarizeArgs("这不是 JSON")).toBe("这不是 JSON");
  });
});

/* --------------------------------------------- 文件取回入口(T15 下载按钮) */

describe("写/编辑卡片下载:payload.after → 本地另存", () => {
  const writePayload = {
    tool: "write_file",
    payload_version: 1,
    path: "out/snippet.txt",
    after: "def add(a, b):\n    return a + b\n",
    unified_diff: "--- a/out/snippet.txt\n+++ b/out/snippet.txt\n@@ -0,0 +1,2 @@\n+def add(a, b):",
  };

  it("downloadTarget:after 全文 + 路径 basename(/ 与 \\ 都兼容)", () => {
    expect(downloadTarget(writePayload)).toEqual({
      name: "snippet.txt",
      content: "def add(a, b):\n    return a + b\n",
    });
    expect(downloadTarget({ ...writePayload, path: "docs\\notes\\report.md" })).toMatchObject({
      name: "report.md",
    });
  });

  it("after 缺失(旧快照/非 diff 类)→ null,卡片不渲染下载按钮", () => {
    expect(downloadTarget({ tool: "read_file", payload_version: 1 })).toBeNull();
    const withoutAfter = render(
      toolItems[0], // read_file 卡,无 after
    );
    expect(withoutAfter).not.toContain("tool-download");
  });

  it("真实录制数据的 edit_file 卡渲染下载按钮(协议带 after)", () => {
    expect(render(toolItems[4])).toContain("tool-download");
  });
});

function render(item: ChatItem): string {
  return item.kind === "tool" ? renderToString(<ToolCard item={item} defaultOpen />) : "";
}

/* ------------------------------------------------------- 审批流(T12-3) */

const approvalFrames = (approvalRecorded as { frames: { data: AguiEvent }[] }).frames;
const approvalItems: ChatItem[] = itemsFromEvents(approvalFrames.map((frame) => frame.data));
const approvalEntries = approvalItems.filter(
  (item): item is Extract<ChatItem, { kind: "approval" }> => item.kind === "approval",
);

describe("审批交互:录制回放(挂起 → 裁决 → 继续)", () => {
  it("两次挂起各产生一张审批卡,顺序与事件流一致", () => {
    expect(approvalEntries.map((item) => item.id)).toEqual(["c-write-1", "c-write-2"]);
    expect(approvalEntries.every((item) => item.reason !== "")).toBe(true);
  });

  it("裁决状态回放:第一个 approve、第二个 deny(reason 为空=默认裁决,与 HTTP 侧一致)", () => {
    expect(approvalEntries[0]?.resolved).toBe("approve");
    expect(approvalEntries[1]?.resolved).toBe("deny");
  });

  it("deny 后模型收到理由并改道回答(端到端回放断言)", () => {
    const assistants = approvalItems.filter(
      (item): item is Extract<ChatItem, { kind: "assistant" }> => item.kind === "assistant",
    );
    expect(assistants.at(-1)?.text).toBe("好的,第二次写入已按你的意见跳过。");
  });

  it("两次交互各自独立气泡:第二轮 delta 不得追加进第一轮回答(实测 bug 回归)", () => {
    // 服务端已用 run_id 给 messageId 加命名空间(run-a-msg-1 / run-b-msg-1);
    // 此用例锁定前端契约:CONTENT 只命中同 id 条目,跨 id 绝不串气泡。
    const runA: AguiEvent[] = [
      { type: "RUN_STARTED", threadId: "t", runId: "run-a", protocolVersion: "1.0" },
      { type: "TEXT_MESSAGE_START", messageId: "run-a-msg-1", role: "assistant" },
      { type: "TEXT_MESSAGE_CONTENT", messageId: "run-a-msg-1", delta: "第一次回答" },
      { type: "TEXT_MESSAGE_END", messageId: "run-a-msg-1" },
      { type: "RUN_FINISHED", threadId: "t", runId: "run-a", result: "stop", usage: null },
    ];
    const runB: AguiEvent[] = [
      { type: "RUN_STARTED", threadId: "t", runId: "run-b", protocolVersion: "1.0" },
      { type: "TEXT_MESSAGE_START", messageId: "run-b-msg-1", role: "assistant" },
      { type: "TEXT_MESSAGE_CONTENT", messageId: "run-b-msg-1", delta: "第二次回答" },
      { type: "TEXT_MESSAGE_END", messageId: "run-b-msg-1" },
      { type: "RUN_FINISHED", threadId: "t", runId: "run-b", result: "stop", usage: null },
    ];
    const items = itemsFromEvents([...runA, ...runB]);
    const assistants = items.filter(
      (item): item is Extract<ChatItem, { kind: "assistant" }> => item.kind === "assistant",
    );
    expect(assistants.map((item) => item.id)).toEqual(["run-a-msg-1", "run-b-msg-1"]);
    expect(assistants.map((item) => item.text)).toEqual(["第一次回答", "第二次回答"]);
  });

  it("未知 messageId 的 CONTENT 是 no-op:不创建条目、不污染既有气泡", () => {
    const items = itemsFromEvents([
      { type: "TEXT_MESSAGE_START", messageId: "m-1", role: "assistant" },
      { type: "TEXT_MESSAGE_CONTENT", messageId: "m-1", delta: "hello" },
      { type: "TEXT_MESSAGE_CONTENT", messageId: "m-ghost", delta: "不应出现" },
    ]);
    const assistants = items.filter(
      (item): item is Extract<ChatItem, { kind: "assistant" }> => item.kind === "assistant",
    );
    expect(assistants).toHaveLength(1);
    expect(assistants[0]?.text).toBe("hello");
  });

  it("审批卡片渲染:待裁决按钮可用,裁决后锁定,过期态样式可辨", () => {
    const pendingCard: Extract<ChatItem, { kind: "approval" }> = {
      kind: "approval",
      id: "c-x",
      reason: "写操作需人工确认",
      resolved: null,
      expired: false,
      detail: null,
    };
    const pending = renderToString(
      <ApprovalCard item={pendingCard} onResolve={() => Promise.resolve()} />,
    );
    expect(pending).toContain("approval-approve");
    expect(pending).toContain("待裁决");
    // shadcn/ui 基础类含 `disabled:` utility,断言改为锁定 disabled 属性本身。
    expect(pending).not.toContain('disabled=""');

    const resolvedCard = { ...pendingCard, resolved: "deny" as const };
    const resolved = renderToString(
      <ApprovalCard item={resolvedCard} onResolve={() => Promise.resolve()} />,
    );
    expect(resolved).toContain("已拒绝");
    // 裁决后按钮区整个不渲染(比 disabled 更保守,杜绝重复提交入口)
    expect(resolved).not.toContain("approval-buttons");

    const expiredCard = { ...pendingCard, expired: true };
    const expired = renderToString(
      <ApprovalCard item={expiredCard} onResolve={() => Promise.resolve()} />,
    );
    expect(expired).toContain("approval-card expired");
    expect(expired).toContain("审批窗已过期");
  });

  it("恢复态审批卡(T19 带 run_id):仍按待裁决渲染,结构锚点一字不变", () => {
    const restored: Extract<ChatItem, { kind: "approval" }> = {
      kind: "approval",
      id: "c-restored",
      runId: "run-from-history",
      reason: "写操作需人工确认",
      resolved: null,
      expired: false,
      detail: null,
    };
    const html = renderToString(
      <ApprovalCard item={restored} onResolve={() => Promise.resolve()} />,
    );
    expect(html).toContain("approval-card");
    expect(html).toContain("approval-approve");
    expect(html).toContain("待裁决");
    expect(html).not.toContain('disabled=""');
  });
});

describe("五类工具卡片:SSR 渲染关键面", () => {
  it("read_file 卡片:行号表 + 行区间头", () => {
    const html = render(toolItems[0]);
    expect(html).toContain("tool-line-no");
    expect(html).toContain("共");
  });

  it("grep 卡片:模式 + 命中数", () => {
    const html = render(toolItems[1]);
    expect(html).toContain("命中");
    expect(html).toContain("def ");
  });

  it("glob 卡片:文件列表 + 大小", () => {
    const html = render(toolItems[2]);
    expect(html).toContain("todo.md");
    expect(html).toContain("B</span>");
  });

  it("bash 卡片:命令 + exit 徽章(done 态)", () => {
    const html = render(toolItems[3]);
    expect(html).toContain("echo record-ok");
    // SSR 的文本插值会被 React 注释节点(<!-- -->)分隔,断言取注释鲁棒的子串
    expect(html).toContain("tool-badge good");
    expect(html).toContain("exit");
    expect(html).toContain("tool-card done");
  });

  it("edit_file 卡片:diff 行高亮(add/del 类名)+ 统计", () => {
    const html = render(toolItems[4]);
    expect(html).toContain("diff-line diff-add");
    expect(html).toContain("diff-line diff-del");
    expect(html).toContain("diff-hunk");
    expect(html).toContain("+1");
    expect(html).toContain("-1");
  });

  it("web_fetch 卡片:分段区间头 + 正文 + 截断提示(T24 分段读)", () => {
    const fetchCard: Extract<ChatItem, { kind: "tool" }> = {
      kind: "tool",
      id: "c-fetch",
      name: "web_fetch",
      args: '{"url":"https://example.com/a","start_chars":101}',
      result:
        "<tool_result>{\"tool\":\"web_fetch\",\"payload_version\":1," +
        "\"url\":\"https://example.com/a\",\"title\":\"A\",\"text\":\"正文片段\"," +
        "\"start_chars\":101,\"end_chars\":8100,\"total_chars\":30000," +
        "\"truncated\":true,\"next_start_chars\":8101}<\/tool_result>",
      isError: false,
    };
    const html = render(fetchCard);
    expect(html).toContain("第");
    expect(html).toContain("101");
    expect(html).toContain("8100");
    expect(html).toContain("30000");
    expect(html).toContain("正文片段");
    expect(html).toContain("已截断");
  });

  it("错误卡片(isError=true)与正常卡片样式可辨", () => {
    const failed: Extract<ChatItem, { kind: "tool" }> = {
      kind: "tool",
      id: "c-err",
      name: "bash",
      args: '{"command":"exit 1"}',
      result: "工具执行失败:boom",
      isError: true,
    };
    const html = render(failed);
    expect(html).toContain("tool-card failed");
    expect(html).toContain("失败");
    expect(html).not.toContain("tool-card done");
  });

  it("web_search 卡片:查询 + 标题链接 + 摘要,不再落空 text 兜底(T23d)", () => {
    const search: Extract<ChatItem, { kind: "tool" }> = {
      kind: "tool",
      id: "c-web",
      name: "web_search",
      args: '{"query":"领克Z10 售价"}',
      result:
        "<tool_result>{\"tool\":\"web_search\",\"payload_version\":1,\"query\":\"领克Z10 售价\"," +
        "\"count\":2,\"results\":[" +
        "{\"title\":\"领克官网\",\"url\":\"https://www.lynkco.com.cn/\",\"snippet\":\"领克官方\"}," +
        "{\"title\":\"汽车之家\",\"url\":\"https://www.autohome.com.cn/\",\"snippet\":\"\"}]}<\/tool_result>",
      isError: false,
    };
    const html = render(search);
    expect(html).toContain("领克Z10 售价");
    expect(html).toContain("条结果"); // SSR 插值分隔,断言子串而非整句
    expect(html).toContain("领克官网");
    expect(html).toContain("https://www.lynkco.com.cn/");
    expect(html).toContain("领克官方");
    // 空 snippet 条目不渲染摘要 div,但标题链接仍在
    expect(html).toContain("汽车之家");
    // 降级 note 可见
    const withNote: Extract<ChatItem, { kind: "tool" }> = {
      ...search,
      id: "c-web-note",
      result:
        "<tool_result>{\"tool\":\"web_search\",\"payload_version\":1,\"query\":\"x\",\"count\":0," +
        "\"results\":[],\"note\":\"可能是引擎临时降级\"}<\/tool_result>",
    };
    const noteHtml = render(withNote);
    expect(noteHtml).toContain("无结果");
    expect(noteHtml).toContain("可能是引擎临时降级");
  });
});
