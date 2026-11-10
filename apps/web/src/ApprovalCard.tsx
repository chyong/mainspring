/**
 * 审批卡片(T12-3):安全闸门的人机面——按钮态 / 防重复 / 过期提示宁可保守。
 *
 * 详情(detail:name + arguments + T10-3 preview)由 hook 异步拉取填充,
 * 缺失不阻塞裁决;resolved / expired 后按钮锁定,杜绝重复提交。
 */

import { useState } from "react";
import { parseUnifiedDiff, summarizeArgs, type ToolPayload } from "./payload";
import type { ChatItem } from "./useChat";

export function ApprovalCard({
  item,
  onResolve,
}: {
  item: Extract<ChatItem, { kind: "approval" }>;
  onResolve: (callId: string, decision: "approve" | "deny", reason?: string) => Promise<unknown>;
}) {
  const [reason, setReason] = useState("");
  const [submitting, setSubmitting] = useState(false);
  // 挂起期间事件流保持打开(挂起不终止 run),不能用「运行中」锁按钮:
  // 锁 = 提交进行中 / 已裁决 / 已过期,三者任一即禁用(防重复提交宁保守)
  const locked = submitting || item.resolved !== null || item.expired;

  const act = async (decision: "approve" | "deny") => {
    setSubmitting(true);
    try {
      await onResolve(item.id, decision, decision === "deny" ? reason.trim() || undefined : undefined);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className={`approval-card${item.expired ? " expired" : ""}`}>
      <div className="approval-head">
        <span className="approval-title">审批请求</span>
        <span className="approval-state">
          {item.expired
            ? "审批窗已过期"
            : item.resolved === "approve"
              ? "已批准"
              : item.resolved === "deny"
                ? "已拒绝"
                : "待裁决"}
        </span>
      </div>
      <div className="approval-reason">{item.reason}</div>
      {item.detail !== null && <ApprovalDetail detail={item.detail} />}
      {item.resolved === null && !item.expired && (
        <div className="approval-actions">
          <textarea
            className="approval-reason-input"
            placeholder="拒绝理由(可选,会回填给模型)"
            rows={2}
            value={reason}
            onChange={(e) => setReason(e.target.value)}
          />
          <div className="approval-buttons">
            <button
              type="button"
              className="approval-approve"
              disabled={locked}
              onClick={() => void act("approve")}
            >
              {submitting ? "提交中" : "批准"}
            </button>
            <button
              type="button"
              className="approval-deny"
              disabled={locked}
              onClick={() => void act("deny")}
            >
              {submitting ? "提交中" : "拒绝"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function ApprovalDetail({
  detail,
}: {
  detail: { name: string; arguments: string; preview: unknown };
}) {
  const payload = detail.preview as ToolPayload | null;
  const diff = payload !== null && typeof payload.unified_diff === "string" ? payload.unified_diff : "";
  return (
    <div className="approval-detail">
      <div className="approval-detail-head">
        {detail.name} · {summarizeArgs(detail.arguments)}
      </div>
      {diff !== "" && (
        <pre className="tool-diff approval-diff">
          {parseUnifiedDiff(diff).map((line, index) => (
            <div key={index} className={`diff-line diff-${line.kind}`}>
              {line.text}
            </div>
          ))}
        </pre>
      )}
    </div>
  );
}
