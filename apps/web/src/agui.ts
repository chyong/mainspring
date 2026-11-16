/**
 * AG-UI 1.0 协议客户端(T12-1)。
 *
 * wire 形状以 server 侧 mainspring_server/agui.py 为唯一权威(ADR-016 冻结,
 * 逐类型快照测试锁定),本文件按它手写最小客户端:
 * - POST /runs 触发运行 → 拿 {runId, eventsUrl};
 * - GET eventsUrl?cursor=N 收 SSE 帧(id 行 = 缓冲索引,断线重连从最后 id+1 续读);
 * - 流生命周期绑定 run 终态(RUN_FINISHED / RUN_ERROR 后服务端关闭,不再重连)。
 *
 * 不引 CopilotKit / ag-ui SDK:其 runtime 契约(单端点流式 POST + /info 握手)与
 * 本协议的两段式编排(run 触发 → run_id 认领 → SSE 订阅)+ 审批 REST 不同构,
 * 硬接要么改协议要么加翻译层,见 T12-1 执行记录。
 */

export type AguiEvent =
  | { type: "RUN_STARTED"; threadId: string; runId: string; protocolVersion: string }
  | { type: "TEXT_MESSAGE_START"; messageId: string; role: string }
  | { type: "TEXT_MESSAGE_CONTENT"; messageId: string; delta: string }
  | { type: "TEXT_MESSAGE_END"; messageId: string }
  | { type: "TOOL_CALL_START"; toolCallId: string; toolCallName: string }
  | { type: "TOOL_CALL_ARGS"; toolCallId: string; delta: string }
  | { type: "TOOL_CALL_END"; toolCallId: string }
  | { type: "TOOL_CALL_RESULT"; toolCallId: string; content: string; role: string; isError: boolean }
  | { type: "CUSTOM"; name: string; value: Record<string, unknown> }
  | { type: "RUN_FINISHED"; threadId: string; runId: string; result: unknown; usage: unknown }
  | { type: "RUN_ERROR"; message: string; code: string };

export interface StartRunResult {
  runId: string;
  eventsUrl: string;
  threadId: string;
}

/**
 * 会话 REST(T11-4):列表条目(创建序,含活跃态与消息数)。
 * title(T17)= 第一轮用户问题的前缀,首轮定名后不再改写;旧版 server 无此字段
 * (或尚无用户问题时为空),前端统一降级为「新会话」。session_id 只作选择 / 删除
 * 的键,不进可见文案。
 */
export interface SessionSummary {
  session_id: string;
  title?: string | null;
  created_at: string;
  message_count: number;
  active: boolean;
}

/** 历史快照端点(T12-4):持久化消息的结构化投影,只读重建数据源。 */
export interface HistoryMessage {
  id: string;
  role: string;
  content: string;
  tool_calls: { id: string; name: string; arguments: string }[];
  tool_call_id: string | null;
  tool_is_error: boolean;
}

/**
 * 会话审批记录(T19,additive):server 的 apps 层日志投影,不是 AG-UI 事件。
 * `run_id` 让恢复态卡片能重新指向正确 run;`status=expired` 覆盖了 TTL 收口
 * 与 checkpoint 已不在两种情形。旧版 server 无此字段 → 前端按空数组降级。
 */
export interface ApprovalRecord {
  run_id: string;
  call_id: string;
  reason: string;
  status: "pending" | "resolved" | "expired";
  decision: "approve" | "deny" | null;
  created_at: number;
  resolved_at: number | null;
}

export interface HistoryView {
  messages: HistoryMessage[];
  approvals: ApprovalRecord[];
}

/* ---------------------------------------------------------------- 单机令牌(T11-6) */

/**
 * 令牌存 localStorage(只进浏览器本地,不进仓库):server 开鉴权时协议面
 * 要求 ``Authorization: Bearer <token>``。未设置 = 本地回环关闭鉴权的默认态。
 */
const TOKEN_KEY = "mainspring_auth_token";

export function getToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null; // SSR / 存储被禁用:按未配置处理,由 server 401 显式反馈
  }
}

export function setToken(token: string): void {
  try {
    if (token === "") localStorage.removeItem(TOKEN_KEY);
    else localStorage.setItem(TOKEN_KEY, token);
  } catch {
    // 存储不可用:静默(下次请求仍无令牌,错误由 401 显式暴露)
  }
}

/** 统一 API 请求入口:自动附 Bearer 头(未配置令牌则不加)。 */
export async function apiFetch(input: string, init: RequestInit = {}): Promise<Response> {
  const token = getToken();
  const headers = new Headers(init.headers);
  if (token !== null) headers.set("Authorization", `Bearer ${token}`);
  return fetch(input, { ...init, headers });
}

export async function listSessions(): Promise<SessionSummary[]> {
  const res = await apiFetch("/sessions");
  if (!res.ok) throw new Error(`GET /sessions 失败(${res.status})`);
  const body = (await res.json()) as { sessions: SessionSummary[] };
  return body.sessions;
}

export async function createSession(sessionId?: string): Promise<SessionSummary> {
  const res = await apiFetch("/sessions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId ?? null }),
  });
  if (!res.ok) throw new Error(`POST /sessions 失败(${res.status})`);
  return (await res.json()) as SessionSummary;
}

export async function deleteSession(sessionId: string): Promise<void> {
  const res = await apiFetch(`/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" });
  if (!res.ok) throw new Error(`DELETE /sessions 失败(${res.status})`);
}

export async function loadHistory(sessionId: string): Promise<HistoryView> {
  const res = await apiFetch(`/sessions/${encodeURIComponent(sessionId)}/history`);
  if (!res.ok) throw new Error(`GET history 失败(${res.status})`);
  const body = (await res.json()) as {
    messages: HistoryMessage[];
    approvals?: ApprovalRecord[];
  };
  // additive 字段缺省 = 旧版 server:审批卡片为空,其余恢复行为不变
  return { messages: body.messages, approvals: body.approvals ?? [] };
}

/** 触发运行:202 返回 run_id + events_url(REST 语义,T11-3 冻结)。 */
export async function startRun(
  message: string,
  sessionId?: string,
  web?: boolean,
): Promise<StartRunResult> {
  const res = await apiFetch("/runs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    // web(T15-⑬ 联网开关):undefined 发 null = 服务器默认;false 路由无 web 变体
    body: JSON.stringify({ message, session_id: sessionId ?? null, web: web ?? null }),
  });
  if (!res.ok) {
    const detail = await res.text();
    throw new Error(`POST /runs 失败(${res.status}):${detail}`);
  }
  const body = (await res.json()) as { run_id: string; thread_id: string; events_url: string };
  return { runId: body.run_id, eventsUrl: body.events_url, threadId: body.thread_id };
}

/** 上传结果:server 落盘 + 应用端解析后的逐文件信息(T15-⑤ / T22)。 */
export interface UploadedFile {
  name: string;
  path: string;
  size: number;
  /** text / pdf / docx / xlsx / unsupported(解析器判定的来源类型)。 */
  kind?: string;
  /** false = 解析器给不出文本(二进制 / 扫描件 / 旧格式),`reason` 说明原因。 */
  readable?: boolean;
  encoding?: string | null;
  /** 解析后的 UTF-8 副本(模型读它);不可解析时为 null。 */
  text_path?: string | null;
  chars?: number;
  /** 原文件总行数;不可解析时为 0。 */
  total_lines?: number;
  /**
   * 预切段文件相对路径(T22 补丁2):每段是一次 read_file 的完整内容,
   * 段头自描述行号范围与续读指令;空 = 未切段(短文直读 / 超限走 grep 模式)。
   */
  parts?: string[];
  truncated?: boolean;
  reason?: string | null;
}

/**
 * 附件消息头:优先指向解析后的 UTF-8 副本(`text_path`),没有副本退回原件。
 * 不可解析的附件不进消息头——模型读它只会拿到乱码,白烧一轮工具调用。
 *
 * 长文本读取闭环(T22 补丁2):已预切段的附件,消息头不再是「先 grep 定位」
 * 的检索提示,而是完整的分段清单 + 按序读完的硬指令。实测本地 14B 模型靠
 * read_file 截断提示里的 next_start_line 自主续读不可靠——读两段就下结论;
 * 把「要读哪些文件、按什么顺序、什么时候才能答」写成静态清单,模型照单
 * 执行,读到尾不再需要人工催读。消息头是唯一每轮都被看到的位置。
 */
export function attachmentNote(files: UploadedFile[], largeChars = 20000): string {
  const readable = files.filter((file) => file.readable !== false);
  if (readable.length === 0) return "";
  const segmented = readable.filter((file) => (file.parts?.length ?? 0) > 1);
  const plain = readable.filter((file) => (file.parts?.length ?? 0) <= 1);
  const pieces: string[] = [];
  if (plain.length > 0) {
    pieces.push(`[附件: ${plain.map((file) => file.text_path ?? file.path).join("、")}]`);
    const large = plain.filter((file) => (file.chars ?? 0) > largeChars);
    if (large.length > 0) {
      const sizes = large.map((file) => `${file.name} 共 ${file.chars} 字符`).join("、");
      pieces.push(
        `(附件较大:${sizes}。问哪个点就先 grep 定位再 read_file 局部读;需要通读时按 next_start_line 读到 total_lines 为止)`,
      );
    }
  }
  for (const file of segmented) {
    const partList = (file.parts ?? []).join("、");
    pieces.push(
      `[附件: ${file.text_path ?? file.path}(共 ${file.total_lines ?? "?"} 行,已切为 ${(file.parts ?? []).length} 段)]\n` +
        `(通读全文:用 read_file 按顺序逐段读完 ${partList};` +
        `每段是一次完整内容,最后一段读完前不要回答任何结论)`,
    );
  }
  return pieces.join("\n");
}

/** 上传附件(⑤):multipart 多文件,201 返回逐文件落盘信息,失败抛错带 detail。 */
export async function uploadFiles(files: File[]): Promise<UploadedFile[]> {
  if (files.length === 0) return [];
  const form = new FormData();
  for (const file of files) form.append("files", file, file.name);
  const res = await apiFetch("/uploads", { method: "POST", body: form });
  if (!res.ok) {
    const detail = await res.text();
    throw new Error(`POST /uploads 失败(${res.status}):${detail}`);
  }
  const body = (await res.json()) as { files: UploadedFile[] };
  return body.files;
}

interface SseFrame {
  id: number | null;
  data: AguiEvent;
}

/** 解析单帧:`\r?\n` 同时兼容 LF 与 CRLF(Windows 代理 / 中间件会改写换行)。 */
export function parseFrame(frame: string): SseFrame | null {
  let id: number | null = null;
  let data: string | null = null;
  for (const line of frame.split(/\r?\n/)) {
    if (line.startsWith("id:")) id = Number.parseInt(line.slice(3).trim(), 10);
    else if (line.startsWith("data:")) data = line.slice(5).trim();
  }
  if (data === null) return null;
  return { id, data: JSON.parse(data) as AguiEvent };
}

const TERMINAL: ReadonlySet<string> = new Set(["RUN_FINISHED", "RUN_ERROR"]);

/** 帧边界:空行分隔,兼容 `\n\n` 与 `\r\n\r\n`。 */
function nextFrameBoundary(buffer: string): { index: number; length: number } | null {
  const match = /\r?\n\r?\n/.exec(buffer);
  return match === null ? null : { index: match.index, length: match[0].length };
}

function sleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) {
      resolve();
      return;
    }
    const timer = setTimeout(done, ms);
    function done(): void {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    }
    signal.addEventListener("abort", done, { once: true });
  });
}

const RETRY_BASE_MS = 500;
const RETRY_MAX_MS = 10_000;

/**
 * 订阅事件流直至 run 终态:断线用 cursor 自动续读,无重无丢(T11-3 游标语义)。
 * 非终态断线按指数退避(0.5s 起、10s 封顶)重连,避免服务不可用时热循环;
 * 收到过帧后退避归零,恢复常态重连节奏。事件经 async generator 逐条吐出,
 * 消费方在 finally 里 abort 即可停止。
 */
export async function* streamEvents(
  eventsUrl: string,
  signal: AbortSignal,
): AsyncGenerator<AguiEvent> {
  let cursor = 0;
  let retryMs = 0;
  while (!signal.aborted) {
    const sep = eventsUrl.includes("?") ? "&" : "?";
    let res: Response;
    try {
      res = await apiFetch(`${eventsUrl}${sep}cursor=${cursor}`, { signal });
    } catch {
      if (signal.aborted) return; // abort:正常取消,不是错误
      // 网络闪断 / 服务重启:退避后续读,不把瞬时故障升级成终态错误
      retryMs = retryMs === 0 ? RETRY_BASE_MS : Math.min(RETRY_MAX_MS, retryMs * 2);
      await sleep(retryMs, signal);
      continue;
    }
    if (!res.ok || res.body === null) {
      throw new Error(`SSE 订阅失败(${res.status}):${eventsUrl}`);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let sawTerminal = false;
    let sawFrame = false;
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        for (let boundary = nextFrameBoundary(buffer); boundary !== null; ) {
          const frame = parseFrame(buffer.slice(0, boundary.index));
          buffer = buffer.slice(boundary.index + boundary.length);
          if (frame !== null) {
            sawFrame = true;
            if (frame.id !== null) cursor = frame.id + 1;
            if (TERMINAL.has(frame.data.type)) sawTerminal = true;
            yield frame.data;
          }
          boundary = nextFrameBoundary(buffer);
        }
      }
    } finally {
      reader.releaseLock();
    }
    if (sawTerminal) return; // 终态:服务端收尾,不重连
    // 非终态断线(网络闪断 / 服务重启):cursor 从最后 id+1 续,重放段与实时段无缝
    retryMs = sawFrame
      ? RETRY_BASE_MS // 链路刚有数据,说明服务正常:下次断线按最小退避起步
      : retryMs === 0
        ? RETRY_BASE_MS
        : Math.min(RETRY_MAX_MS, retryMs * 2);
    await sleep(retryMs, signal);
  }
}
