# ADR-015:应用层引入与 extras 边界

- 状态:已接受(2026-11-10,T11-1)
- 背景:M9 交付了 CLI 形态,其装配层放在 `examples/`(因为 CLI 需要 session-sqlite 外挂,
  而 import-linter 的 independence 契约禁止 extras 互 import)。M10 要交付 HTTP 服务层
  (FastAPI + AG-UI),它需要同时装配 core、coding-tools、session-sqlite,并且会长期演进、
  有路由 / 中间件 / 鉴权等应用级结构。继续把装配代码塞 `examples/` 会产生三个问题:
  1. `examples/` 语义是「可跑的示例」,不是产品代码;放 HTTP 服务会模糊发布边界;
  2. 无独立依赖声明,fastapi / uvicorn 只能偷偷塞进根 `dev` 组,应用依赖不可见;
  3. 无法用 import-linter 契约钉死「core / extras 不许反向依赖应用层」这条新箭头。

- 决策:

  | 项 | 定案 |
  |---|---|
  | 目录 | `apps/*`,与 `extras/*` 平级;`[tool.uv.workspace].members = ["extras/*", "apps/*"]` |
  | 成员 | `apps/mainspring-server/`,发行名 `mainspring-server`,导入名 `mainspring_server` |
  | 依赖方向 | **单向** `apps → core + extras 公开符号`;新增第 4 条 import-linter 契约把反向箭头判红 |
  | 依赖声明 | 应用自己的 pyproject 声明 fastapi / uvicorn / 所需外挂,随裸 `uv sync` 装齐 |
  | 发布流 | **不进 PyPI**:`.github/workflows/release.yml` 的 `uv build` 只构建根包 `mainspring`,发布配置零改动 |
  | 类型门禁 | mypy strict `files = ["core", "apps/mainspring-server"]`;实测 apps 零配置过 strict,不降档 |
  | 装配件 | 与 CLI 共用 `build_coding_agent` / `build_coding_tools` / `SafetyPolicy`,不另写一份 |

  1. **为什么不放到 `extras/`**:extras 的契约是「可整体卸载的能力外挂,彼此零依赖箭头」。
     server 天然要同时依赖多个外挂,放进去要么被 independence 契约判红,要么为它开例外,
     两者都会把「外挂」这个概念的边界弄脏。
  2. **为什么不放到 `core/`**:M-1 红线是 core 依赖只有 pydantic + httpx,且 M9~M12 全程
     core 零改动;HTTP 框架进 core 等于把整个项目定位从「框架」改成「应用」。
  3. **为什么不独立仓库**:M10 要与 M9 的装配件、M11 的前端协议逐卡联动,分仓会把
     「一卡一提交」的原子性拆成跨仓同步,且 CI 禁网口径难以复用。
  4. **导入名与目录名**:目录 `apps/mainspring-server/` 用连字符(发行名惯例),Python 包名
     不能带连字符,故 `[tool.uv.build-backend].module-name = "mainspring_server"`。
     看板里写的 `apps.mainspring_server` 是目录语义,契约按**导入名**登记;
     目录一致性守卫从 pyproject 读 module-name,不手写推导。
  5. **mypy strict 口径(不许静默降档)**:T11-1 立卡时预判 FastAPI 类型会拖累 strict,
     计划只扫 core;实测 `mypy apps/mainspring-server` 在 strict 下零告警(fastapi 自带
     pydantic v2 完整存根,无额外 stub 成本),故 `files = ["core", "apps/mainspring-server"]`,
     **apps 纳入门禁而非降档**。守卫用例断言 files 恰好这两个成员:再新增应用时要么实测
     过 strict 后加进名单,要么在 ADR 里显式声明排除理由,不许悄悄少扫。
  6. **风险登记**:会话数据含用户代码内容,存储加密 / 多用户访问控制不在 M10 范围
     (T11-6 只做单机底线鉴权),需要时另开 ADR,不在本卡偷偷加半成品。

- 后果:
  - 正向:应用依赖可见、可锁定(uv.lock),边界由第 4 契约机器可验,workspace 仍一键装齐;
  - 代价:workspace 成员多一个,CI `extras-isolation` 矩阵需理解「跳过某外挂时 apps 也会
    连带缺依赖」,T11-6 统一收口;
  - 不变:core 依赖红线、core 零改动、外挂 independence、发布流、`test_public_api` 快照。
