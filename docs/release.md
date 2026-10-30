# 版本与发布策略(T5-3)

这份文档是 mainspring 对使用者的**兼容承诺**:什么改动能升级、什么改动会响、想推翻公开 API
要走多长的路。发布流程本身在 `.github/workflows/release.yml`。

## 公开 API 的边界

只有下面两层定义**公开 API**,其余一律内部实现,不承诺兼容:

1. **顶层符号**:`mainspring.__all__` 里的 20 个名字(`Agent` / `Runner` / `tool` /
   `Message` / `RunResult` …)。从 `mainspring` 直接导入的都算。
2. **模块符号**:`tests/test_public_api.py` 中 `EXPECTED_MODULE_ALL` 列出的 16 个模块
   (`mainspring.types` / `model` / `tool` / `agent` / `runner` / `session` / `tokens` /
   `context` / `guardrails` / `output` / `hooks` / `tracing` / `testing` / `providers` /
   `config` / `errors`)及其各自 `__all__`。

公开 API 与文档同源守卫:`scripts/gen_api_docs.py --check` 从实际模块与 `__all__` 生成
`docs/api/*.md`,`tests/test_docs.py` 逐字比对;两者任一漂移,CI 即红。**双快照**意味着
「悄悄加个符号」也会被抓到——公开面是有意维护的,不是顺手长出来的。

以下**不是**公开 API:

- 带下划线的名字(`_openai_compat` / `_SECRET_PATTERN`),即使被别的模块 import;
- `mainspring.providers.*` 的具体方言实现(只保证 `providers.base` 与 `providers.create` 契约);
- 事件 payload 里未在文档表格中列出的字段(事件类型与已列字段是稳定面);
- 外挂包(`mainspring-mcp` / `mainspring-workflow` / `mainspring-session-*` /
  `mainspring-otel`)内部的非 `__all__` 符号。

## 语义化版本

版本号按 [SemVer](https://semver.org/lang/zh-CN/),但对 `0.x` 阶段说清楚差异:

| 版本 | 允许的破坏性变更 | 兼容承诺 |
|---|---|---|
| `0.x.y`(当前 `0.1.0a0`) | `minor` 可以破坏,但必须先弃用一轮;`patch` 只修 bug / 补文档,不改公开 API | 同一 `minor` 内,公开 API 的调用方式不变 |
| `1.0.0` 及以后 | 只有 `major` 可以破坏 | `minor` 只加功能,`patch` 只修 bug |

具体到本项目:

- **新增**符号 / 可选参数(带默认值)/ 新事件类型 / 新 Provider 方言 → `minor`(0.x 下也走
  `minor`),不破坏;
- **删除或改名**公开符号、收紧参数类型、改默认值、改事件语义 → `major`(1.0 前是突破性
  `minor`),且必须走完弃用流程;
- **修 bug** 允许改变行为,但必须在 `CHANGELOG` 的 `Fixed` 段写清「旧行为 → 新行为」,
  不能悄悄改语义;
- **内部实现**随便改,不算版本事件。

## 弃用流程

公开 API 退役要经过三步,缺一步都不合规范:

1. **标记**:代码里发出 `DeprecationWarning`,docstring 首行写 `.. deprecated:: <版本>`,
   并在 `docs/api` 的对应条目上留说明。警告里写明替代方案,不能只写「已弃用」。
2. **记录**:`CHANGELOG.md` 的 `Deprecated` 段登记,给出计划移除的版本号。
3. **保留期**:至少保留**一个 `minor` 版本且不少于 90 天**(以先到者为准),期间功能照常
   可用;到期后在 `Removed` 段宣告移除,并升 `major`(0.x 下升 `minor`)。

紧急安全修复是唯一例外:可以立即收紧行为,但需在 `Security` 段说明原因与影响面。

## CHANGELOG 约定

`CHANGELOG.md` 按 Keep a Changelog 组织,`[Unreleased]` 永远在最前:

```markdown
## [Unreleased]

### <主题>(T<卡片号>)

#### 新增 / 变更 / 弃用 / 移除 / 修复 / 安全
```

- **按主题分组,不按提交分组**:使用者关心「哪块能力变了」,不关心内部重构顺序;
- 段落固定用六个小标题,没有的段省略;每段内容写成「能力 + 使用者需要做的动作」;
- 每个条目尽量带卡片号(`T1-4` / `T5-2`),方便回到执行看板查上下文;
- 破坏性变更必须放在 `变更(可能需要适配)` 或独立小节,并给出迁移示例;
- 发版时把 `[Unreleased]` 改名成 `[0.x.y] - YYYY-MM-DD`,并补版本间链接;
- 目标版本内容由人工归并,自动生成的分段只能作草稿。

## 发布流程

```bash
# 1. 本地 dry-run:构建 + 元数据校验 + 隔离环境安装
uv build
uv run --no-sync --with twine twine check dist/*
uv run --isolated --with "dist/mainspring-0.1.0a0-py3-none-any.whl" python examples/support_triage.py

# 2. 打 tag 触发 Release workflow(build → verify 矩阵 → publish)
git tag -a v0.1.0 -m "mainspring v0.1.0"
git push origin v0.1.0
```

workflow 的三段职责:

- **build**:`uv build` 产出 sdist + 一个纯 Python wheel(`py3-none-any`),`twine check`
  校验元数据,产物上传为 artifact;
- **verify**:ubuntu + windows × Python 3.11 / 3.12 / 3.13 / 3.14,在**隔离环境**里安装
  构建出的 wheel,断言公开 API 快照(20 个顶层符号)并跑一个录制回放示例;
- **publish**:仅 tag 触发,用 OIDC trusted publishing 上传,不存 PyPI token;
  `workflow_dispatch` 默认 `dry_run=true` 只跑 build + verify。

## 发版检查清单

- [ ] `CHANGELOG.md` 的 `[Unreleased]` 已归并、改版本号、补日期;
- [ ] `pyproject.toml` 的 `version` 与 tag 一致(tag 只带 `v`,不带 `0.` 前缀差异);
- [ ] 全量门禁绿:ruff / ruff format / mypy strict / import-linter / pytest(覆盖率 100%);
- [ ] 文档站 `mkdocs build --strict` 绿,API 参考 `--check` 无漂移;
- [ ] 本地 `uv build` + 隔离安装跑通,再打 tag;
- [ ] 发版后核对 PyPI 页面元数据(readme、LICENSE、requires-python)。
