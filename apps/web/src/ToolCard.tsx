/**
 * 工具调用卡片(T12-2):结构化 payload 的五类分派 + diff 视图。
 *
 * 红线口径:payload 形状(T10-3 冻结)是唯一数据源——diff 行语义完全来自
 * payload.unified_diff 的行首字符,前端不重算 diff;错误样式由 TOOL_CALL_RESULT
 * 的 isError 扩展字段驱动,不猜内容。加载态:result === null 即运行中。
 */

import { useState } from "react";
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
    <div className={`tool-card${stateClass}${open ? " open" : ""}`}>
      <button type="button" className="tool-card-head" onClick={() => setOpen(!open)}>
        <span className="tool-card-name">{item.name}</span>
        <span className="tool-card-summary">{summarizeArgs(item.args)}</span>
        <span className="tool-card-state">
          {running ? "运行中" : item.isError ? "失败" : payload?.truncated ? "已截断" : "完成"}
        </span>
      </button>
      {open && (
        <div className="tool-card-body">
          {payload === null ? (
            <pre className="tool-plain">{item.result ?? ""}</pre>
          ) : (
            <CardBody name={payload.tool} payload={payload} />
          )}
        </div>
      )}
    </div>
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
    default:
      // 未知工具:统一回退到 text 投影(协议新增工具时前端不至于裸奔)
      return <pre className="tool-plain">{String(payload.text ?? "")}</pre>;
  }
}

function TruncatedHint({ payload }: { payload: ToolPayload }) {
  return payload.truncated === true ? (
    <div className="tool-truncated">结果超上限已截断(truncated),模型只看到部分数据</div>
  ) : null;
}

function ReadCardBody({ payload }: { payload: ToolPayload }) {
  const lines = (payload.lines ?? []) as { n: number; text: string }[];
  return (
    <div className="tool-table">
      <div className="tool-table-head">
        {String(payload.path)} · 第 {String(payload.start_line)} ~ {String(payload.end_line)} 行 /
        共 {String(payload.total_lines)} 行
      </div>
      <pre className="tool-lines">
        {lines.map((line) => (
          <div key={line.n} className="tool-line">
            <span className="tool-line-no">{line.n}</span>
            <span className="tool-line-text">{line.text}</span>
          </div>
        ))}
      </pre>
      <TruncatedHint payload={payload} />
    </div>
  );
}

function GlobCardBody({ payload }: { payload: ToolPayload }) {
  const matches = (payload.matches ?? []) as { path: string; size: number }[];
  return (
    <div className="tool-table">
      <div className="tool-table-head">
        模式 {String(payload.pattern)} · 命中 {String(payload.count)} 个文件
      </div>
      <ul className="tool-list">
        {matches.map((match) => (
          <li key={match.path}>
            {match.path}
            <span className="tool-dim">{match.size} B</span>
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
      <div className="tool-table-head">
        /{String(payload.pattern)}/ {String(payload.mode)} · 命中 {String(payload.count)} 处
      </div>
      {matches !== null ? (
        <pre className="tool-lines">
          {matches.map((match) => (
            <div key={`${match.path}:${match.line}`} className="tool-line">
              <span className="tool-line-no">
                {match.path}:{match.line}
              </span>
              <span className="tool-line-text">{match.text}</span>
            </div>
          ))}
        </pre>
      ) : files !== null ? (
        <ul className="tool-list">
          {files.map((file) => (
            <li key={file.path}>
              {file.path}
              <span className="tool-dim">{file.count} 处</span>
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
      <div className="tool-table-head">
        <code className="tool-command">$ {String(payload.command)}</code>
        <span className={`tool-badge${failed ? " bad" : " good"}`}>
          exit {exitCode}
          {payload.timed_out === true ? " · 超时" : ""} · {String(payload.duration_ms)} ms
        </span>
      </div>
      {String(payload.stdout ?? "") !== "" && (
        <pre className="tool-stream">{String(payload.stdout)}</pre>
      )}
      {String(payload.stderr ?? "") !== "" && (
        <pre className="tool-stream tool-stderr">{String(payload.stderr)}</pre>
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
      <div className="tool-table-head">
        {String(payload.path)}
        {payload.created === true ? " · 新建" : ""}
        {download !== null && (
          <button
            type="button"
            className="tool-download"
            onClick={() => saveAsLocalFile(download.name, download.content)}
            title="把写入后的内容另存到本地"
          >
            下载
          </button>
        )}
        <span className="tool-diff-stat">
          <span className="diff-add">+{added}</span> <span className="diff-del">-{removed}</span>
        </span>
      </div>
      <pre className="tool-diff">
        {lines.map((line, index) => (
          <div key={index} className={`diff-line diff-${line.kind}`}>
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
