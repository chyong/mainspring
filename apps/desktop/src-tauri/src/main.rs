//! mainspring 桌面壳(T13-1):server 生命周期粘合,零业务逻辑。
//!
//! 职责边界(与 T13-1 产出契约一字对齐):
//! 1. 读 desktop.json(壳配置:模式 / server 命令或远程地址);
//! 2. mode=local:std::process 拉起 server(T13-1 server 自持 UI,--web-dist),
//!    裸 HTTP 轮询 /healthz 直到就绪;
//! 3. mode=remote:直接连远程 server,不拉子进程;
//! 4. 开主窗指向 server URL(UI 即 web 构建产物,web 端零改动);
//! 5. 退出时杀子进程——无孤儿进程(生命周期验收项)。
//!
//! 壳层零业务逻辑:协议、审批、工具全部在 server;壳只管进程与窗口。

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde::Deserialize;
use std::io::{Read, Write};
use std::net::TcpStream;
use std::process::{Child, Command};
use std::time::{Duration, Instant};

/// 壳配置(desktop.json):全部字段显式,无隐式默认。
#[derive(Deserialize)]
struct ShellConfig {
    /// local = 拉起本机 server;remote = 直连远程
    mode: String,
    /// server 基地址(含端口),如 http://127.0.0.1:8900
    server_url: String,
    /// mode=local 时的启动命令(如 ["python","-m","mainspring_server","--port","8900","--web-dist","../web/dist"])
    #[serde(default)]
    server_command: Option<Vec<String>>,
    /// /healthz 探活超时(秒),缺省 30
    #[serde(default = "default_health_timeout")]
    health_timeout_s: u64,
}

fn default_health_timeout() -> u64 {
    30
}

fn load_config() -> ShellConfig {
    // 配置查找顺序:可执行文件旁 → 当前目录(开发态)
    let mut candidates = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            candidates.push(dir.join("desktop.json"));
        }
    }
    candidates.push(std::path::PathBuf::from("desktop.json"));
    for path in &candidates {
        if path.exists() {
            let text = std::fs::read_to_string(path)
                .unwrap_or_else(|e| panic!("读取 {} 失败:{e}", path.display()));
            return serde_json::from_str(&text)
                .unwrap_or_else(|e| panic!("{} 格式错误:{e}", path.display()));
        }
    }
    panic!("找不到 desktop.json(找过:{candidates:?})");
}

/// 裸 HTTP GET /healthz:连接成功且响应含 200 行即就绪(壳层不做 JSON 解析)。
fn healthz_once(base: &str) -> bool {
    let host = base
        .trim_start_matches("http://")
        .trim_start_matches("https://");
    let Ok(mut stream) = TcpStream::connect(host) else {
        return false;
    };
    stream.set_read_timeout(Some(Duration::from_secs(2))).ok();
    let request = format!("GET /healthz HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n");
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }
    let mut buf = [0u8; 256];
    match stream.read(&mut buf) {
        Ok(n) => String::from_utf8_lossy(&buf[..n]).starts_with("HTTP/1.1 200"),
        Err(_) => false,
    }
}

fn spawn_server(command: &[String]) -> Child {
    let (exe, args) = command.split_first().expect("server_command 不能为空");
    let mut cmd = Command::new(exe);
    cmd.args(args);
    #[cfg(windows)]
    {
        // CREATE_NO_WINDOW:后台子进程不弹控制台窗(壳无 UI 噪音)
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    cmd.spawn()
        .unwrap_or_else(|e| panic!("拉起 server 失败({exe}):{e}"))
}

fn kill_quiet(child: &mut Child) {
    let _ = child.kill();
    let _ = child.wait(); // 收尸:防孤儿进程(kill 后 wait 释放句柄)
}

fn main() {
    let config = load_config();
    let mut server: Option<Child> = None;

    match config.mode.as_str() {
        "local" => {
            let command = config.server_command.expect(
                "mode=local 需要 server_command(拉起 server,--web-dist 指向 web 构建产物)",
            );
            let child = spawn_server(&command);
            println!(
                "server 已拉起(pid={}),探活 {} …",
                child.id(),
                config.server_url
            );
            server = Some(child);
        }
        "remote" => {
            println!("remote 模式:直连 {}", config.server_url);
        }
        other => panic!("未知 mode:{other}(只支持 local / remote)"),
    }

    let deadline = Instant::now() + Duration::from_secs(config.health_timeout_s);
    loop {
        if healthz_once(&config.server_url) {
            println!("server 就绪:{}", config.server_url);
            break;
        }
        if Instant::now() > deadline {
            if let Some(child) = server.as_mut() {
                kill_quiet(child);
            }
            panic!(
                "server 在 {}s 内未就绪({})",
                config.health_timeout_s, config.server_url
            );
        }
        std::thread::sleep(Duration::from_millis(300));
    }

    // 主窗指向 server URL:server 自持 UI(T13-1 静态挂载),web 端零改动。
    // tauri.conf.json 的 windows 为空数组,窗口在运行时创建。
    let window_url = tauri::Url::parse(&config.server_url).expect("server_url 非法");
    let app = tauri::Builder::default()
        .build(tauri::generate_context!())
        .expect("tauri 初始化失败");

    if let Err(e) = tauri::WebviewWindowBuilder::new(&app, "main", tauri::WebviewUrl::External(window_url))
        .title("mainspring")
        .build()
    {
        eprintln!("开窗失败:{e}");
    }

    if let Err(e) = app.run(|_app_handle, _event| {}) {
        eprintln!("tauri 运行错误:{e}");
    }

    // run 返回 = 事件循环已退出(主窗关闭):杀子进程,无孤儿
    if let Some(child) = server.as_mut() {
        kill_quiet(child);
    }
}
