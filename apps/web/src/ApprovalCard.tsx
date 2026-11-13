/**
 * 审批卡片(T12-3):安全闸门的人机面——按钮态 / 防重复 / 过期提示宁可保守。
 *
 * 详情(detail:name + arguments + T10-3 preview)由 hook 异步拉取填充,
 * 缺失不阻塞裁决;resolved / expired 后按钮锁定,杜绝重复提交。
 *
 * T16:视觉层换 shadcn/ui;`approval-card expired` / `approval-approve` /
 * `approval-buttons` 等语义 class 保留作 SSR 结构回归锚点。
 */

import { useState } from "react";
import { Check, Clock, ShieldAlert, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import { parseUnifiedDiff, summarizeArgs, type ToolPayload } from "./payload";
import type { ChatItem } from "./useChat";

export function ApprovalCard({
  item,
  onResolve,
}: {
  item: Extract<ChatItem, { kind: "approval" }>;
  onResolve: (
    callId: string,
    decision: "approve" | "deny",
    reason?: string,
    runId?: string | null,
  ) => Promise<unknown>;
}) {
  const [reason, setReason] = useState("");
  const [submitting, setSubmitting] = useState(false);
  // 挂起期间事件流保持打开(挂起不终止 run),不能用「运行中」锁按钮:
  // 锁 = 提交进行中 / 已裁决 / 已过期,三者任一即禁用(防重复提交宁保守)
  const locked = submitting || item.resolved !== null || item.expired;

  const act = async (decision: "approve" | "deny") => {
    setSubmitting(true);
    try {
      await onResolve(
        item.id,
        decision,
        decision === "deny" ? reason.trim() || undefined : undefined,
        item.runId, // T19:恢复态卡片把历史 run_id 交回裁决链路
      );
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Card
      className={cn(
        `approval-card${item.expired ? " expired" : ""}`,
        "gap-0 border-amber-300 bg-amber-50/60 p-4 shadow-sm",
        item.expired && "border-border bg-muted/40 opacity-80",
      )}
    >
      <div className="approval-head mb-2 flex items-center justify-between gap-2">
        <span className="approval-title flex items-center gap-2 text-sm font-semibold text-amber-900">
          <ShieldAlert className="size-4" />
          审批请求
        </span>
        <Badge
          variant="outline"
          className={cn(
            "approval-state gap-1 border-amber-300 bg-card font-normal text-amber-800",
            item.expired && "border-border text-muted-foreground",
          )}
        >
          {item.expired ? <Clock className="size-3" /> : null}
          {item.expired
            ? "审批窗已过期"
            : item.resolved === "approve"
              ? "已批准"
              : item.resolved === "deny"
                ? "已拒绝"
                : "待裁决"}
        </Badge>
      </div>
      <div className="approval-reason mb-3 text-sm leading-relaxed text-amber-900/80">
        {item.reason}
      </div>
      {item.detail !== null && <ApprovalDetail detail={item.detail} />}
      {item.resolved === null && !item.expired && (
        <div className="approval-actions">
          <Textarea
            className="approval-reason-input mb-2 min-h-16 bg-card"
            placeholder="拒绝理由(可选,会回填给模型)"
            rows={2}
            value={reason}
            onChange={(e) => setReason(e.target.value)}
          />
          <div className="approval-buttons flex gap-2">
            <Button
              type="button"
              className="approval-approve gap-1.5"
              disabled={locked}
              onClick={() => void act("approve")}
            >
              <Check className="size-4" />
              {submitting ? "提交中" : "批准"}
            </Button>
            <Button
              type="button"
              variant="destructive"
              className="approval-deny gap-1.5"
              disabled={locked}
              onClick={() => void act("deny")}
            >
              <X className="size-4" />
              {submitting ? "提交中" : "拒绝"}
            </Button>
          </div>
        </div>
      )}
    </Card>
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
    <div className="approval-detail mb-3 rounded-lg border border-amber-200 bg-card p-3">
      <div className="approval-detail-head font-code mb-2 text-xs break-all text-muted-foreground">
        {detail.name} · {summarizeArgs(detail.arguments)}
      </div>
      {diff !== "" && (
        <pre className="tool-diff approval-diff scroll-slim font-code max-h-56 overflow-auto rounded-md bg-muted/40 py-2 text-xs leading-relaxed">
          {parseUnifiedDiff(diff).map((line, index) => (
            <div key={index} className={cn(`diff-line diff-${line.kind}`, "px-3")}>
              {line.text}
            </div>
          ))}
        </pre>
      )}
    </div>
  );
}
