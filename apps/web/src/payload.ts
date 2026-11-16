/**
 * T10-3 结构化 payload 的前端消费面(T12-2)。
 *
 * 协议口径(ADR-016 + M9 payload 契约):TOOL_CALL_RESULT.content 是
 * ``<tool_result>`` 包裹的 JSON(结构化工具)或纯文本(错误 / 非结构化结果)。
 * 前端只做「剥包裹 + 解析」,不做任何工具语义判断;diff 渲染的数据源是
 * payload.unified_diff 文本,前端解析成行高亮,不自行计算 diff。
 */

export interface ToolPayload {
  tool: string;
  payload_version: number;
  truncated?: boolean;
  text?: string;
  query?: string;
  results?: unknown;
  start_chars?: number;
  end_chars?: number;
  total_chars?: number;
  next_start_chars?: number;
  [key: string]: unknown;
}

const OPEN = "<tool_result>";
const CLOSE = "</tool_result>";

/** 剥掉内核防注入包裹标记;没有包裹(错误路径)时原样返回。 */
export function stripResultWrapper(content: string): string {
  let inner = content;
  if (inner.startsWith(OPEN)) inner = inner.slice(OPEN.length);
  if (inner.endsWith(CLOSE)) inner = inner.slice(0, -CLOSE.length);
  return inner.trim();
}

/** TOOL_CALL_RESULT.content → 结构化 payload(可空)+ 兜底文本。 */
export function parseToolResult(content: string): { payload: ToolPayload | null; text: string } {
  const inner = stripResultWrapper(content);
  try {
    const parsed = JSON.parse(inner) as ToolPayload;
    if (parsed && typeof parsed.tool === "string") return { payload: parsed, text: inner };
    return { payload: null, text: inner };
  } catch {
    return { payload: null, text: inner };
  }
}

export interface DiffLine {
  kind: "meta" | "hunk" | "add" | "del" | "context";
  text: string;
}

/**
 * unified diff 文本 → 逐行渲染模型(git 风格):
 * ---/+++ 元信息弱化、@@ hunk 头、+/-/空格 三态行。前端不重算 diff,
 * 行语义完全由 payload.unified_diff 的行首字符决定。
 */
export function parseUnifiedDiff(diff: string): DiffLine[] {
  return diff.split("\n").map((line) => {
    if (line.startsWith("@@")) return { kind: "hunk", text: line };
    if (line.startsWith("+++") || line.startsWith("---")) return { kind: "meta", text: line };
    if (line.startsWith("+")) return { kind: "add", text: line };
    if (line.startsWith("-")) return { kind: "del", text: line };
    return { kind: "context", text: line };
  });
}

/** 参数摘要(折叠态头部):首键值截断;解析失败原样截断。 */
export function summarizeArgs(args: string, max = 60): string {
  let summary = args;
  try {
    const parsed = JSON.parse(args) as Record<string, unknown>;
    const first = Object.entries(parsed)[0];
    if (first) summary = `${first[0]}=${String(first[1])}`;
  } catch {
    // 非流式无模型流时 ARGS 缺省(ADR-016 第 4 条),原样展示
  }
  return summary.length > max ? `${summary.slice(0, max)}...` : summary;
}

/**
 * 写 / 编辑类卡片的本地下载目标(T15 文件取回入口)。
 *
 * payload.after 是写入后的全文(write/edit 共用 _diff_payload,协议保证),
 * 落盘发生在用户磁盘的服务端侧,浏览器够不着那个文件——取回的唯一正解是
 * 把 after 变成 Blob 让用户「另存」。文件名取路径 basename(/ 与 \ 都兼容,
 * Windows 相对路径也进得来);after 缺失(旧快照 / 非 diff 类)返回 null,
 * 卡片相应不渲染下载按钮。
 */
export function downloadTarget(payload: ToolPayload): { name: string; content: string } | null {
  const content = payload.after;
  if (typeof content !== "string") return null;
  const path = typeof payload.path === "string" ? payload.path : "";
  const name = path.split(/[\\/]/).pop() ?? "";
  return { name: name === "" ? "file.txt" : name, content };
}
