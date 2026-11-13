/**
 * 助手消息的 Markdown 渲染(T20)。
 *
 * 此前 App 的气泡直接插值文本 + `whitespace-pre-wrap`,模型回的标题 / 列表 /
 * 粗体 / 代码块 / 表格全都带着原始标记显示。这一层只负责把 **assistant 文本**
 * 变成可读结构:用户消息是原文、工具结果是代码 / diff / 日志、审批理由是短句,
 * 三者继续按纯文本展示,渲染 markdown 反而会破坏语义。
 *
 * 安全口径:不装 rehype-raw,原始 HTML 一律按文本转义;react-markdown 默认
 * urlTransform 过滤 `javascript:` 等危险协议;外链统一 noopener/noreferrer。
 * GFM(表格 / 删除线 / 任务列表 / 自动链接)由 remark-gfm 提供。
 */

import { memo } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";

const remarkPlugins = [remarkGfm];

const components: Components = {
  // 只取渲染需要的属性:透传整个 props 会把 AST 的 `node` 塞进 DOM 属性。
  a: ({ href, title, children }) => (
    <a href={href} title={title} target="_blank" rel="noopener noreferrer">
      {children}
    </a>
  ),
  // 宽表格在 78% 宽的气泡里会撑破布局,单独给一层横向滚动。
  table: ({ children }) => (
    <div className="md-table-wrap scroll-slim overflow-x-auto">
      <table>{children}</table>
    </div>
  ),
};

/**
 * 流式期间也走同一套解析(每来一个 token 重解析这一条消息):未闭合的围栏
 * 由 remark 直接当代码块渲染,不会出现「结束后突然跳变」。memo 让同内容
 * 的历史条目在 App 重渲染时不必重复解析。
 */
export const Markdown = memo(function Markdown({ text }: { text: string }) {
  return (
    <div className="markdown-body">
      <ReactMarkdown remarkPlugins={remarkPlugins} components={components}>
        {text}
      </ReactMarkdown>
    </div>
  );
});
