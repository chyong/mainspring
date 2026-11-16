/**
 * 工具调用卡片(T12-2):结构化 payload 的五类分派 + diff 视图。
 *
 * 红线口径:payload 形状(T10-3 冻结)是唯一数据源——diff 行语义完全来自
 * payload.unified_diff 的行首字符,前端不重算 diff;错误样式由 TOOL_CALL_RESULT
 * 的 isError 扩展字段驱动,不猜内容。加载态:result === null 即运行中。
 *
 * T16:视觉层换 shadcn/ui;旧语义 class(tool-card done / tool-badge good /
 * diff-line diff-add 等)保留作 SSR 结构回归锚点,不是样式来源。
 */

import { useState } from "react";
import { CheckCircle2, ChevronDown, Download, Loader2, XCircle } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { cn } from "@/lib/utils";
import {
  downloadTarget,
  parseToolResult,
  parseUnifiedDiff,
  summarizeArgs,
  type DiffLine,
  type ToolPayload,
} from "./payload";
import type { ChatItem } from "./useChat";

export function ToolCard({
  item,
  defaultOpen = false,
}: {
  item: Extract<ChatItem, { kind: "tool" }>;
  /** 折叠态缺省收起;恢复会话 / 测试渲染可传 true 直接展开 */
  defaultOpen?: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const running = item.result === null;
  const { payload } = item.result !== null ? parseToolResult(item.result) : { payload: null };
  const stateClass = running ? " running" : item.isError ? " failed" : " done";

  return (
    <Card
      className={cn(
        `tool-card${stateClass}${open ? " open" : ""}`,
        "overflow-hidden rounded-xl border-l-[3px] py-0 shadow-sm",
        running
          ? "border-l-amber-400"
          : item.isError
            ? "border-l-destructive"
            : "border-l-emerald-500",
      )}
    >
      <button
        type="button"
        className="tool-card-head flex w-full items-center gap-2.5 px-3 py-2.5 text-left transition-colors hover:bg-muted/50"
        onClick={() => setOpen(!open)}
      >
        <ChevronDown
          className={cn(
            "size-4 shrink-0 text-muted-foreground transition-transform",
            open && "rotate-180",
          )}
        />
        <span className="tool-card-name shrink-0 text-[13px] font-medium">{item.name}</span>
        <span className="tool-card-summary font-code min-w-0 flex-1 truncate text-xs text-muted-foreground">
          {summarizeArgs(item.args)}
        </span>
        <Badge
          variant={item.isError ? "destructive" : "secondary"}
          className={cn(
            "tool-card-state shrink-0 gap-1 font-normal",
            running && "bg-amber-100 text-amber-800",
          )}
        >
          {running ? (
            <>
              <Loader2 className="size-3 animate-spin" />
              运行中
            </>
          ) : item.isError ? (
            <>
              <XCircle className="size-3" />
              失败
            </>
          ) : payload?.truncated ? (
            "已截断"
          ) : (
            <>
              <CheckCircle2 className="size-3 text-emerald-600" />
              完成
            </>
          )}
        </Badge>
      </button>
      {open && (
        <div className="tool-card-body scroll-slim border-t bg-muted/20 p-3">
          {payload === null ? (
            <pre className="tool-plain scroll-slim overflow-auto rounded-lg border bg-card p-3 font-code text-xs whitespace-pre-wrap break-all">
              {item.result ?? ""}
            </pre>
          ) : (
            <CardBody name={payload.tool} payload={payload} />
          )}
        </div>
      )}
    </Card>
  );
}

function CardBody({ name, payload }: { name: string; payload: ToolPayload }) {
  switch (name) {
    case "read_file":
      return <ReadCardBody payload={payload} />;
    case "glob":
      return <GlobCardBody payload={payload} />;
    case "grep":
      return <GrepCardBody payload={payload} />;
    case "bash":
      return <BashCardBody payload={payload} />;
    case "write_file":
    case "edit_file":
      return <DiffCardBody payload={payload} />;
    case "web_search":
      return <SearchCardBody payload={payload} />;
    case "web_fetch":
      return <FetchCardBody payload={payload} />;
    default:
      // 未知工具:统一回退到 text 投影(协议新增工具时前端不至于裸奔)
      return (
        <pre className="tool-plain scroll-slim overflow-auto rounded-lg border bg-card p-3 font-code text-xs whitespace-pre-wrap break-all">
          {String(payload.text ?? "")}
        </pre>
      );
  }
}

function TruncatedHint({ payload }: { payload: ToolPayload }) {
  return payload.truncated === true ? (
    <div className="tool-truncated mt-2 rounded-md bg-amber-50 px-2 py-1 text-xs text-amber-800">
      结果超上限已截断(truncated),模型只看到部分数据
    </div>
  ) : null;
}

function ReadCardBody({ payload }: { payload: ToolPayload }) {
  const lines = (payload.lines ?? []) as { n: number; text: string }[];
  return (
    <div className="tool-table">
      <div className="tool-table-head mb-2 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        {String(payload.path)} · 第 {String(payload.start_line)} ~ {String(payload.end_line)} 行 /
        共 {String(payload.total_lines)} 行
      </div>
      <pre className="tool-lines scroll-slim max-h-80 overflow-auto rounded-lg border bg-card p-3 font-code text-xs leading-relaxed">
        {lines.map((line) => (
          <div key={line.n} className="tool-line flex gap-3 whitespace-pre-wrap break-all">
            <span className="tool-line-no w-16 shrink-0 select-none text-right text-muted-foreground">
              {line.n}
            </span>
            <span className="tool-line-text flex-1">{line.text}</span>
          </div>
        ))}
      </pre>
      <TruncatedHint payload={payload} />
    </div>
  );
}

/** web_search 结果(T23d):query + 标题链接 + 摘要;降级空窗带 note 提示。 */
function SearchCardBody({ payload }: { payload: ToolPayload }) {
  const results = (payload.results ?? []) as { title: string; url: string; snippet: string }[];
  const note = typeof payload.note === "string" ? payload.note : null;
  return (
    <div className="tool-table">
      <div className="tool-table-head mb-2 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        查询 {String(payload.query ?? "")} · {String(payload.count ?? results.length)} 条结果
      </div>
      {results.length === 0 ? (
        <div className="rounded-lg border bg-card px-3 py-2 text-xs text-muted-foreground">
          无结果
        </div>
      ) : (
        <ul className="tool-list scroll-slim max-h-80 space-y-2 overflow-auto rounded-lg border bg-card px-3 py-2 text-xs">
          {results.map((r, i) => (
            <li key={`${r.url}-${i}`} className="leading-relaxed">
              <a
                href={r.url}
                target="_blank"
                rel="noreferrer"
                className="font-medium text-sky-700 underline-offset-2 hover:underline dark:text-sky-400"
              >
                {r.title}
              </a>
              {r.snippet ? (
                <div className="mt-0.5 text-muted-foreground">{r.snippet}</div>
              ) : null}
            </li>
          ))}
        </ul>
      )}
      {note ? (
        <div className="mt-2 rounded-md bg-amber-50 px-2 py-1 text-xs text-amber-800">{note}</div>
      ) : null}
      <TruncatedHint payload={payload} />
    </div>
  );
}

/** web_fetch 结果(T24 分段读):分段区间头 + 正文;truncated 与续读句柄可视化。 */
function FetchCardBody({ payload }: { payload: ToolPayload }) {
  const segmented =
    payload.start_chars !== undefined && payload.total_chars !== undefined;
  return (
    <div className="tool-table">
      {segmented ? (
        <div className="tool-table-head mb-2 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
          第 {String(payload.start_chars)} ~ {String(payload.end_chars)} 字符 / 共{" "}
          {String(payload.total_chars)} 字符
        </div>
      ) : null}
      <pre className="tool-plain scroll-slim overflow-auto rounded-lg border bg-card p-3 font-code text-xs whitespace-pre-wrap break-all">
        {String(payload.text ?? "")}
      </pre>
      <TruncatedHint payload={payload} />
    </div>
  );
}

function GlobCardBody({ payload }: { payload: ToolPayload }) {  const matches = (payload.matches ?? []) as { path: string; size: number }[];
  return (
    <div className="tool-table">
      <div className="tool-table-head mb-2 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        模式 {String(payload.pattern)} · 命中 {String(payload.count)} 个文件
      </div>
      <ul className="tool-list scroll-slim font-code max-h-80 overflow-auto rounded-lg border bg-card px-3 py-2 text-xs">
        {matches.map((match) => (
          <li key={match.path} className="flex justify-between gap-3 py-0.5">
            {match.path}
            <span className="tool-dim text-muted-foreground">{match.size} B</span>
          </li>
        ))}
      </ul>
      <TruncatedHint payload={payload} />
    </div>
  );
}

function GrepCardBody({ payload }: { payload: ToolPayload }) {
  const matches = (payload.matches ?? null) as { path: string; line: number; text: string }[] | null;
  const files = (payload.files ?? null) as { path: string; count: number }[] | null;
  return (
    <div className="tool-table">
      <div className="tool-table-head mb-2 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        /{String(payload.pattern)}/ {String(payload.mode)} · 命中 {String(payload.count)} 处
      </div>
      {matches !== null ? (
        <pre className="tool-lines scroll-slim max-h-80 overflow-auto rounded-lg border bg-card p-3 font-code text-xs leading-relaxed">
          {matches.map((match) => (
            <div
              key={`${match.path}:${match.line}`}
              className="tool-line flex gap-3 whitespace-pre-wrap break-all"
            >
              <span className="tool-line-no w-40 shrink-0 truncate text-right text-muted-foreground">
                {match.path}:{match.line}
              </span>
              <span className="tool-line-text flex-1">{match.text}</span>
            </div>
          ))}
        </pre>
      ) : files !== null ? (
        <ul className="tool-list scroll-slim font-code max-h-80 overflow-auto rounded-lg border bg-card px-3 py-2 text-xs">
          {files.map((file) => (
            <li key={file.path} className="flex justify-between gap-3 py-0.5">
              {file.path}
              <span className="tool-dim text-muted-foreground">{file.count} 处</span>
            </li>
          ))}
        </ul>
      ) : null}
      <TruncatedHint payload={payload} />
    </div>
  );
}

function BashCardBody({ payload }: { payload: ToolPayload }) {
  const exitCode = Number(payload.exit_code);
  const failed = exitCode !== 0 || payload.timed_out === true;
  return (
    <div className="tool-table">
      <div className="tool-table-head mb-2 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <code className="tool-command font-code break-all text-foreground">
          $ {String(payload.command)}
        </code>
        <span
          className={cn(
            `tool-badge${failed ? " bad" : " good"}`,
            "inline-flex items-center gap-1 rounded-full px-2 py-0.5 font-code text-[11px]",
            failed ? "bg-rose-50 text-rose-700" : "bg-emerald-50 text-emerald-700",
          )}
        >
          exit {exitCode}
          {payload.timed_out === true ? " · 超时" : ""} · {String(payload.duration_ms)} ms
        </span>
      </div>
      {String(payload.stdout ?? "") !== "" && (
        <pre className="tool-stream scroll-slim max-h-60 overflow-auto rounded-lg border bg-card p-3 font-code text-xs whitespace-pre-wrap break-all">
          {String(payload.stdout)}
        </pre>
      )}
      {String(payload.stderr ?? "") !== "" && (
        <pre className="tool-stream tool-stderr scroll-slim max-h-60 overflow-auto rounded-lg border border-rose-200 bg-rose-50 p-3 font-code text-xs whitespace-pre-wrap break-all text-rose-700">
          {String(payload.stderr)}
        </pre>
      )}
      <TruncatedHint payload={payload} />
    </div>
  );
}

function DiffCardBody({ payload }: { payload: ToolPayload }) {
  const diff = String(payload.unified_diff ?? "");
  const lines: DiffLine[] = diff === "" ? [] : parseUnifiedDiff(diff);
  const added = lines.filter((line) => line.kind === "add").length;
  const removed = lines.filter((line) => line.kind === "del").length;
  const download = downloadTarget(payload);
  return (
    <div className="tool-table">
      <div className="tool-table-head mb-2 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <span className="font-code break-all">{String(payload.path)}</span>
        {payload.created === true ? " · 新建" : ""}
        {download !== null && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="tool-download h-6 gap-1 px-2 text-[11px]"
            onClick={() => saveAsLocalFile(download.name, download.content)}
            title="把写入后的内容另存到本地"
          >
            <Download className="size-3" />
            下载
          </Button>
        )}
        <span className="tool-diff-stat font-code ml-auto">
          <span className="diff-add">+{added}</span> <span className="diff-del">-{removed}</span>
        </span>
      </div>
      <pre className="tool-diff scroll-slim font-code max-h-[360px] overflow-auto rounded-lg border bg-card py-2 text-xs leading-relaxed">
        {lines.map((line, index) => (
          <div key={index} className={cn(`diff-line diff-${line.kind}`, "px-3")}>
            {line.text}
          </div>
        ))}
      </pre>
      <TruncatedHint payload={payload} />
    </div>
  );
}

/** after 全文 → Blob 另存:服务端落在自己的磁盘上,浏览器侧唯一取回通道。 */
function saveAsLocalFile(name: string, content: string): void {
  const url = URL.createObjectURL(new Blob([content], { type: "text/plain;charset=utf-8" }));
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = name;
  anchor.click();
  URL.revokeObjectURL(url);
}
