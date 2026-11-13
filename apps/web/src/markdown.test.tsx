/**
 * T20 结构回归:助手文本的 Markdown 渲染面。
 *
 * 口径与项目其它 SSR 断言一致——锁渲染出的 HTML 结构(标签 / 属性 / 安全
 * 过滤),不做像素级比对;视觉真机复核在交付时另跑浏览器截图。
 */

import { renderToString } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { Markdown } from "./Markdown";

const render = (text: string) => renderToString(<Markdown text={text} />);

describe("Markdown:助手消息结构渲染", () => {
  it("标题 / 强调 / 删除线 / 链接 / 引用 / 水平线各归其位", () => {
    const html = render(
      "# 一级\n\n**粗体** 与 *斜体*、~~删除~~、[文档](https://example.com)\n\n> 引用\n\n---",
    );
    expect(html).toContain("<h1>一级</h1>");
    expect(html).toContain("<strong>粗体</strong>");
    expect(html).toContain("<em>斜体</em>");
    expect(html).toContain("<del>删除</del>");
    expect(html).toContain('href="https://example.com"');
    expect(html).toContain('target="_blank"');
    expect(html).toContain('rel="noopener noreferrer"');
    expect(html).toContain("<blockquote>");
    expect(html).toContain("<hr");
  });

  it("围栏代码块保留语言标记,行内 code 独立且不进 pre", () => {
    const html = render("```python\nprint('hi')\n```\n\n单里用 `x` 表示变量。");
    expect(html).toContain('<pre><code class="language-python">');
    expect(html).toContain("print(");
    expect(html).toContain("<code>x</code>");
    expect(html).not.toContain("<pre><code>x</code>");
  });

  it("GFM 表格有横向滚动容器,任务列表出复选框", () => {
    const html = render(
      "| 项 | 值 |\n| --- | --- |\n| a | 1 |\n\n- [x] 完成\n- [ ] 待办",
    );
    expect(html).toContain('class="md-table-wrap scroll-slim overflow-x-auto"');
    expect(html).toContain("<th>项</th>");
    expect(html).toContain("<td>1</td>");
    expect(html).toContain("contains-task-list");
    expect(html).toContain('type="checkbox"');
    expect(html).toContain("checked");
  });

  it("原始 HTML 不执行、危险协议链接被过滤", () => {
    const html = render("<script>alert(1)</script>\n\n<img src=x onerror=alert(2)>\n\n[点我](javascript:alert(3))");
    // 原始 HTML 按文本转义:标签尖括号被实体化,不会出现真实元素 / 事件属性。
    expect(html).not.toContain("<script");
    expect(html).not.toMatch(/<img[^>]*onerror/i);
    expect(html).toContain("&lt;script&gt;");
    expect(html).toContain("&lt;img");
    // 危险协议被默认 urlTransform 清空,不是原样进 href。
    expect(html).not.toContain("javascript:");
    expect(html).toContain('href=""');
    expect(html).toContain("markdown-body");
  });

  it("流式半截围栏不抛错;空文本与普通换行照常展示", () => {
    expect(() => render("```py\nprint(1)")).not.toThrow();
    expect(render("```py\nprint(1)")).toContain("<pre");
    expect(render("")).toContain("markdown-body");
    const plain = render("第一行\n第二行");
    expect(plain).toContain("第一行");
    expect(plain).toContain("第二行");
  });
});
