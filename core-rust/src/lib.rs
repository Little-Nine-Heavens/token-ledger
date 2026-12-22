//! Token Ledger 核心库：只读扫描、SQLite 缓存、定价汇总、本地 HTTP 服务与原生托盘。
//! 同时被控制台二进制 `ledger-core` 与单文件轻量 GUI 二进制 `TokenLedger` 复用。

pub mod adapters;
pub mod catalog;
pub mod db;
pub mod model;
pub mod pricing;
pub mod scanner;
pub mod server;
pub mod service;
pub mod tray;

use serde_json::{json, Value as JsonValue};
use service::Service;
use std::io::Write;
use std::path::PathBuf;
use std::sync::Arc;

fn fmt_thousands(n: i64) -> String {
    let neg = n < 0;
    let digits = n.unsigned_abs().to_string();
    let mut out = String::new();
    let len = digits.len();
    for (idx, ch) in digits.chars().enumerate() {
        if idx > 0 && (len - idx) % 3 == 0 {
            out.push(',');
        }
        out.push(ch);
    }
    if neg {
        format!("-{}", out)
    } else {
        out
    }
}

fn exe_dir() -> Option<PathBuf> {
    let exe = std::env::current_exe().ok()?;
    exe.parent().map(|p| p.to_path_buf())
}

fn exe_project_root() -> Option<PathBuf> {
    let exe = std::env::current_exe().ok()?;
    let dir = exe.parent()?;
    // core-rust/target/release/ledger-core.exe -> 上三级是项目根目录
    let root = dir.parent()?.parent()?.parent()?;
    if root.join("web").join("index.html").exists() || root.join("server").join("app.py").exists() {
        Some(root.to_path_buf())
    } else {
        None
    }
}

fn resolve_web_index() -> PathBuf {
    if let Ok(v) = std::env::var("TOKEN_LEDGER_WEB_INDEX") {
        if !v.trim().is_empty() {
            return PathBuf::from(v);
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        let candidate = cwd.join("web").join("index.html");
        if candidate.exists() {
            return candidate;
        }
    }
    // 便携版：ledger-core.exe 与 web/ 位于同一目录
    if let Some(dir) = exe_dir() {
        let candidate = dir.join("web").join("index.html");
        if candidate.exists() {
            return candidate;
        }
    }
    if let Some(root) = exe_project_root() {
        let candidate = root.join("web").join("index.html");
        if candidate.exists() {
            return candidate;
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        return cwd.join("web").join("index.html");
    }
    PathBuf::from("web/index.html")
}

fn default_data_dir() -> PathBuf {
    if let Ok(v) = std::env::var("TOKEN_LEDGER_DATA") {
        if !v.trim().is_empty() {
            return PathBuf::from(v);
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        if cwd.join("web").join("index.html").exists() || cwd.join("server").join("app.py").exists() {
            return cwd.join("data");
        }
    }
    if let Some(dir) = exe_dir() {
        if dir.join("web").join("index.html").exists() {
            return dir.join("data");
        }
    }
    if let Some(root) = exe_project_root() {
        return root.join("data");
    }
    if let Some(dir) = exe_dir() {
        return dir.join("data");
    }
    std::env::current_dir()
        .unwrap_or_else(|_| PathBuf::from("."))
        .join("data")
}

/// 单文件 GUI 版默认把数据放在 exe 自己旁边，保证「只拷一个 exe」也能工作。
fn gui_data_dir() -> PathBuf {
    if let Ok(v) = std::env::var("TOKEN_LEDGER_DATA") {
        if !v.trim().is_empty() {
            return PathBuf::from(v);
        }
    }
    if let Some(dir) = exe_dir() {
        return dir.join("data");
    }
    default_data_dir()
}

fn run_scan_cli(args: &[String]) -> i32 {
    let mut data_dir: Option<PathBuf> = None;
    let mut cli_home: Option<String> = None;
    let mut pretty = false;
    let mut i = 0usize;
    while i < args.len() {
        match args[i].as_str() {
            "--data-dir" => {
                if i + 1 >= args.len() {
                    eprintln!("--data-dir requires a value");
                    return 2;
                }
                data_dir = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--home" => {
                if i + 1 >= args.len() {
                    eprintln!("--home requires a value");
                    return 2;
                }
                cli_home = Some(args[i + 1].clone());
                i += 2;
            }
            "--pretty" => {
                pretty = true;
                i += 1;
            }
            other => {
                eprintln!("Unknown argument: {}", other);
                return 2;
            }
        }
    }

    let home = scanner::home_dir(cli_home);
    let data_dir = data_dir.unwrap_or_else(default_data_dir);

    match scanner::run_scan(&data_dir, &home, pretty) {
        Ok(payload) => {
            let text = if pretty {
                serde_json::to_string_pretty(&payload)
            } else {
                serde_json::to_string(&payload)
            }
            .unwrap_or_else(|_| "{\"ok\":false}".to_string());
            println!("{}", text);
            0
        }
        Err(err) => {
            let payload = json!({ "ok": false, "error": err });
            println!("{}", payload);
            1
        }
    }
}

/// 扫描摘要用尽力输出，GUI 子系统（无控制台）下也不会 panic。
fn print_scan_summary(service: &Service) -> Result<(), String> {
    let mut out = std::io::stdout();
    let _ = writeln!(out, "正在读取本地用量（只读模式，不联网）...");
    let result = service.refresh()?;
    if let Some(apps) = result["apps"].as_array() {
        for item in apps {
            let _ = writeln!(
                out,
                "  · {}: {} | {} 条记录 | {} Token | {}",
                item["name"].as_str().unwrap_or(""),
                item["status"].as_str().unwrap_or(""),
                item["records"].as_i64().unwrap_or(0),
                fmt_thousands(item["total_tokens"].as_i64().unwrap_or(0)),
                item["detail"].as_str().unwrap_or(""),
            );
        }
    }
    Ok(())
}

fn run_serve_cli(args: &[String]) -> i32 {
    let (port, data_dir_arg, cli_home, no_browser, no_scan) = match server::parse_serve_args(args) {
        Ok(v) => v,
        Err(err) => {
            eprintln!("{}", err);
            return 2;
        }
    };
    let home = scanner::home_dir(cli_home);
    let data_dir = data_dir_arg.unwrap_or_else(default_data_dir);
    let web_index = resolve_web_index();
    let service = match Service::new(data_dir.clone(), home, web_index) {
        Ok(s) => Arc::new(s),
        Err(err) => {
            eprintln!("启动失败：{}", err);
            return 1;
        }
    };

    if !no_scan {
        if let Err(err) = print_scan_summary(&service) {
            eprintln!("启动扫描失败：{}", err);
            return 1;
        }
    }

    server::run_server(service, port, no_browser)
}

fn launch_tray(
    port: u16,
    data_dir: PathBuf,
    cli_home: Option<String>,
    no_open: bool,
    no_scan: bool,
) -> i32 {
    let home = scanner::home_dir(cli_home);
    let web_index = resolve_web_index();
    let service = match Service::new(data_dir.clone(), home, web_index) {
        Ok(s) => Arc::new(s),
        Err(err) => {
            let _ = writeln!(std::io::stderr(), "启动失败：{}", err);
            tray::show_error("Token 计费管理器启动失败", &err);
            return 1;
        }
    };
    if !no_scan {
        if let Err(err) = print_scan_summary(&service) {
            let _ = writeln!(std::io::stderr(), "启动扫描失败：{}", err);
            tray::show_error("Token 计费管理器扫描失败", &err);
            return 1;
        }
    }
    let running = match server::start_server(Arc::clone(&service), port, true) {
        Ok(r) => r,
        Err(err) => {
            let _ = writeln!(std::io::stderr(), "启动失败：{}", err);
            tray::show_error("Token 计费管理器启动失败", &err);
            return 1;
        }
    };
    let actual_port = running.port;
    tray::run_tray(service, actual_port, no_open)
}

fn run_tray_cli(args: &[String]) -> i32 {
    let (port, data_dir_arg, cli_home, no_open, no_scan) = match server::parse_tray_args(args) {
        Ok(v) => v,
        Err(err) => {
            eprintln!("{}", err);
            return 2;
        }
    };
    let data_dir = data_dir_arg.unwrap_or_else(default_data_dir);
    launch_tray(port, data_dir, cli_home, no_open, no_scan)
}

/// 探测本机是否已有 Token Ledger 服务在运行（仅默认双击启动时使用）。
fn find_running_ledger() -> Option<u16> {
    use std::io::Read;
    use std::net::{SocketAddr, TcpStream};
    use std::time::Duration;

    let base = std::env::var("TOKEN_LEDGER_PORT")
        .ok()
        .and_then(|s| s.trim().parse::<u16>().ok())
        .unwrap_or(3210);
    for offset in 0..20u16 {
        let port = base.saturating_add(offset);
        if port == 0 {
            continue;
        }
        let addr: SocketAddr = match format!("127.0.0.1:{}", port).parse() {
            Ok(a) => a,
            Err(_) => continue,
        };
        let mut stream = match TcpStream::connect_timeout(&addr, Duration::from_millis(80)) {
            Ok(s) => s,
            Err(_) => continue,
        };
        let _ = stream.set_read_timeout(Some(Duration::from_millis(250)));
        let req = format!(
            "GET /api/health HTTP/1.0\r\nHost: 127.0.0.1:{}\r\nConnection: close\r\n\r\n",
            port
        );
        if stream.write_all(req.as_bytes()).is_err() {
            continue;
        }
        let mut buf = [0u8; 512];
        let n = match stream.read(&mut buf) {
            Ok(n) => n,
            Err(_) => continue,
        };
        let text = String::from_utf8_lossy(&buf[..n]);
        if text.contains("\"app\":\"token-ledger\"") {
            return Some(port);
        }
    }
    None
}

/// 单文件 GUI 入口：无参数双击运行时启动托盘并打开小组件；若已有实例则直接打开其小组件。
/// 也接受与 `tray` 相同的参数（--port / --data-dir / --home / --no-open / --no-scan），便于测试。
pub fn run_gui() -> i32 {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.is_empty() {
        if let Some(port) = find_running_ledger() {
            let url = format!("http://127.0.0.1:{}/?widget=1&auto=60#widget", port);
            server::open_widget_window(&url);
            return 0;
        }
    }
    let (port, data_dir_arg, cli_home, no_open, no_scan) = match server::parse_tray_args(&args) {
        Ok(v) => v,
        Err(err) => {
            let _ = writeln!(std::io::stderr(), "{}", err);
            tray::show_error("Token 计费管理器参数错误", &err);
            return 2;
        }
    };
    let data_dir = data_dir_arg.unwrap_or_else(gui_data_dir);
    launch_tray(port, data_dir, cli_home, no_open, no_scan)
}

pub fn run_cli() -> i32 {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.is_empty() {
        eprintln!("Usage: ledger-core scan [--data-dir PATH] [--home PATH] [--pretty]");
        eprintln!("       ledger-core serve [--port N] [--data-dir PATH] [--home PATH] [--no-browser] [--no-scan]");
        eprintln!("       ledger-core tray [--port N] [--data-dir PATH] [--home PATH] [--no-open] [--no-scan]");
        eprintln!("       ledger-core version");
        return 2;
    }
    match args[0].as_str() {
        "version" | "--version" | "-V" => {
            let payload: JsonValue = json!({
                "ok": true,
                "core": "rust",
                "name": "ledger-core",
                "version": catalog::VERSION,
                "service": "rust",
            });
            println!("{}", payload);
            0
        }
        "scan" => run_scan_cli(&args[1..]),
        "serve" => run_serve_cli(&args[1..]),
        "tray" => run_tray_cli(&args[1..]),
        other => {
            eprintln!("Unknown command: {}", other);
            2
        }
    }
}

