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
| `0.x.y`(当前 `0.1.0`) | `minor` 可以破坏,但必须先弃用一轮;`patch` 只修 bug / 补文档,不改公开 API | 同一 `minor` 内,公开 API 的调用方式不变 |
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

先 TestPyPI 走通全部 Trusted Publisher,再发正式 PyPI。

```bash
# 1. 本地 dry-run:构建 + 元数据校验 + 隔离环境安装
uv build
uv run --no-sync --with twine twine check dist/*
uv run --isolated --with "dist/mainspring_agent-0.1.0-py3-none-any.whl" python examples/support_triage.py
```

```text
# 2. TestPyPI 演练(受 pending publisher 数量限制,按批进行)
#    GitHub → Actions → Release → Run workflow
#      dry_run = false
#      test_pypi = true
#      packages = mainspring-agent,mainspring-session-redis,mainspring-session-postgres
#    这一批 3 个包上传成功后,pending publisher 自动转成正式 publisher、名额释放,
#    再配下一批 3 个,重复 4 轮覆盖全部 12 个包。

# 3. 从 TestPyPI 真实安装验证
pip install --index-url https://test.pypi.org/simple/ \
  --extra-index-url https://pypi.org/simple mainspring-agent
python -c "import mainspring; print(mainspring.__version__, len(mainspring.__all__))"

# 4. 正式发布:推 tag 只跑 build + verify,发布在 tag ref 上手动触发,同样 3 个一批
git tag -a v0.1.0 -m "mainspring v0.1.0"
git push origin v0.1.0
#    GitHub → Actions → Release → Run workflow → 选 tag v0.1.0
#      dry_run = false, test_pypi = false, packages = 当前批 3 个
```

> PyPI 对同一账号的 pending trusted publisher 有硬限制:
> **"You can't register more than 3 pending trusted publishers at once."**
> 且一个 environment 只能绑定一个项目,所以 12 个包必须分 4 批发布。workflow 的
> `packages` 输入用于指定当前批,`skip-existing: true` 让重复运行只补缺失文件。

workflow 的职责:

- **build**:`uv build` 逐包产出 sdist + 纯 Python wheel(`py3-none-any`),`twine check`
  校验元数据,产物上传为 artifact;
- **verify**:ubuntu + windows × Python 3.11 / 3.12 / 3.13 / 3.14,在**隔离环境**里安装
  构建出的 wheel,断言公开 API 快照(20 个顶层符号)并跑一个录制回放示例;
- **publish-testpypi**:仅手动触发且 `test_pypi=true`、`dry_run=false` 时上传
  `https://test.pypi.org/legacy/`;每个包独立 job,environment 为 `testpypi-<包名>`;
- **publish**:仅手动触发(`test_pypi=false`、`dry_run=false`、ref 为 tag)时上传正式
  PyPI,environment 为 `pypi-<包名>`;两者都用 OIDC trusted publishing,不存 token。
  tag push 只跑 build + verify,避免首轮 pending 不足导致整批失败。

> **为什么每个包一个 environment**:PyPI 的 trusted publisher 以
> `(仓库, workflow, environment)` 为唯一键,同一个环境只能绑定一个项目。12 个包共用
> `pypi` 会报 `A pending trusted publisher matching this configuration has already
> been registered for a different project name`。因此 workflow 用矩阵为每个包指定
> `environment: <目标>-<包名>`,publisher 侧也必须逐字匹配。

> **发行名与导入名**:PyPI 上 `mainspring` 已被第三方占用,本项目的发行名是
> `mainspring-agent`(`pip install mainspring-agent`),导入名仍是 `mainspring`。
> 首次发布前,需在 TestPyPI 与 PyPI 各建 12 个 **pending publisher**,字段完全一致
> (仅 environment 不同):
>
> | 字段 | 值 |
> |---|---|
> | PyPI Project Name | 下列 12 个包名 |
> | Owner | 仓库所属用户或组织 |
> | Repository name | `mainspring` |
> | Workflow name | `release.yml` |
> | Environment name | TestPyPI 填 `testpypi-<包名>`,PyPI 填 `pypi-<包名>` |
>
> 包清单:`mainspring-agent` / `mainspring-mcp` / `mainspring-workflow` /
> `mainspring-session-sqlite` / `mainspring-session-redis` /
> `mainspring-session-postgres` / `mainspring-otel` / `mainspring-memory` /
> `mainspring-sandbox` / `mainspring-coding-tools` / `mainspring-langfuse` /
> `mainspring-eval-online`。
>
> 注意:TestPyPI 与 PyPI 是两套独立账号与独立 pending publisher,不能只配一边;
> `mainspring-agent` 在 TestPyPI 上尚未被占用(已核对)。

## 发版检查清单

- [ ] `CHANGELOG.md` 的 `[Unreleased]` 已归并、改版本号、补日期;
- [ ] `pyproject.toml` 的 `version` 与 tag 一致(tag 只带 `v`,不带 `0.` 前缀差异);
- [ ] 全量门禁绿:ruff / ruff format / mypy strict / import-linter / pytest(覆盖率 100%);
- [ ] 文档站 `mkdocs build --strict` 绿,API 参考 `--check` 无漂移;
- [ ] 本地 `uv build` + 隔离安装跑通,再打 tag;
- [ ] TestPyPI 演练分 4 批(每批 3 个)全部上传成功,并从 TestPyPI 安装验证通过;
- [ ] 发版后核对 PyPI 页面元数据(readme、LICENSE、requires-python)。
