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
import { parseToolResult, parseUnifiedDiff, summarizeArgs } from "./payload";
import { itemsFromEvents, type ChatItem } from "./useChat";
import { ToolCard } from "./ToolCard";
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

function render(item: ChatItem): string {
  return item.kind === "tool" ? renderToString(<ToolCard item={item} defaultOpen />) : "";
}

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
});
