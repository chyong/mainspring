# mainspring-desktop(T13-1)

Tauri 壳:server 生命周期粘合,零业务逻辑。UI 就是 apps/web 的构建产物,
由 server 自持(注入 `--web-dist` 后静态挂载),壳开窗指向 server URL——
**web 端零改动**(本卡全部提交不含 apps/web 路径,可 `git log -- apps/web` 佐证)。

## 结构

- `src-tauri/src/main.rs` — 全部壳逻辑(约 150 行):读配置 → (local)拉起
  server 子进程 → 裸 HTTP 轮询 /healthz → 开主窗 → 退出杀子进程(无孤儿)。
  不引 reqwest / 壳插件:传输层不做第二个应用。
- `desktop.json` — 壳配置(随可执行文件分发):`mode=local|remote`、
  `server_url`、`server_cwd`(server 子进程工作目录,相对 desktop.json 所在
  目录,缺省即配置目录;T15-⑦ 补强——server_command 里的相对路径
  `--web-dist ../web/dist` 以它为锚,打包态进程 cwd 不可控,不锚定必错)、
  `server_command`(local 模式的启动命令;裸 `python` 需在装好
  mainspring-server 的环境里,开发态先激活 venv 或用 `uv run --no-sync python …`)、
  `health_timeout_s`。
- `src-tauri/tauri.conf.json` — Tauri v2 配置;`frontendDist` 指向
  `../../web/dist`(`apps/web/dist`,相对 src-tauri 解析),供 tauri build 打包;
  运行时窗口不加载本地资产,而是开窗指向 server URL。

## 构建(需 Rust 工具链:cargo ≥ 1.77)

```bash
# 0. 前置:Python 环境 + web 构建产物
npm run build --prefix ../web          # 产出 ../web/dist

# 1. dev 运行(先放好 desktop.json,或用本目录缺省)
cargo tauri dev    # 或:cargo run --manifest-path src-tauri/Cargo.toml

# 2. 产出可执行文件(不含安装包)
cargo tauri build
```

> **NSIS 安装包暂不打包**:仓库未携带图标资产(`bundle.icon` 为空会让 NSIS
> 打包失败),当前 `bundle.active=false` 只产可执行文件。需要安装包时先用
> `cargo tauri icon <1024x1024.png>` 生成 `src-tauri/icons/`,再把
> `bundle.active` 置 `true` 并补 `"targets": ["nsis"]`。

## 红线

- 壳层零业务逻辑:协议 / 审批 / 工具全部在 server(AG-UI + REST,ADR-016)。
- 拉起/退出生命周期干净:RunEvent 循环退出后 kill + wait 收尸,无孤儿进程。
- desktop.json 不含密钥;鉴权沿用 server 的 Bearer 口径(remote 模式由 server
  端配置,壳不存令牌)。
