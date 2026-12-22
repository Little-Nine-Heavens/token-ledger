use crate::catalog::VERSION;
use crate::service::Service;
use serde_json::{json, Value as JsonValue};
use std::fs;
use std::io::Read;
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tiny_http::{Header, Method, Request, Response, Server, StatusCode};

const CSP: &str = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'";

/// 编译期嵌入的单文件页面：当磁盘上没有 `web/index.html` 时直接使用它，
/// 使 `TokenLedger.exe` 单独拷到任意目录也能完整显示界面。
const EMBEDDED_INDEX: &[u8] = include_bytes!("../../web/index.html");

fn now_ts() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

fn percent_decode(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0usize;
    while i < bytes.len() {
        match bytes[i] {
            b'+' => {
                out.push(b' ');
                i += 1;
            }
            b'%' if i + 2 < bytes.len() => {
                let hex = [bytes[i + 1], bytes[i + 2]];
                let s = std::str::from_utf8(&hex).unwrap_or("");
                if let Ok(v) = u8::from_str_radix(s, 16) {
                    out.push(v);
                    i += 3;
                } else {
                    out.push(bytes[i]);
                    i += 1;
                }
            }
            b => {
                out.push(b);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn parse_query(url: &str) -> (String, std::collections::HashMap<String, String>) {
    let (path, query) = match url.split_once('?') {
        Some((p, q)) => (p.to_string(), q),
        None => (url.to_string(), ""),
    };
    let mut map = std::collections::HashMap::new();
    if !query.is_empty() {
        for pair in query.split('&') {
            if pair.is_empty() {
                continue;
            }
            let (k, v) = match pair.split_once('=') {
                Some((k, v)) => (k, v),
                None => (pair, ""),
            };
            let key = percent_decode(k);
            if key.is_empty() {
                continue;
            }
            map.insert(key, percent_decode(v));
        }
    }
    (path, map)
}

fn qvalue(q: &std::collections::HashMap<String, String>, key: &str, default: &str) -> String {
    match q.get(key) {
        Some(v) if !v.is_empty() => v.clone(),
        _ => default.to_string(),
    }
}

fn host_allowed(req: &Request, port: u16) -> bool {
    let host = req
        .headers()
        .iter()
        .find(|h| h.field.equiv("Host"))
        .map(|h| h.value.as_str().trim().to_lowercase())
        .unwrap_or_default();
    let mut allowed = vec![format!("127.0.0.1:{}", port), format!("localhost:{}", port)];
    if port == 80 {
        allowed.push("127.0.0.1".to_string());
        allowed.push("localhost".to_string());
    }
    allowed.contains(&host)
}

fn make_header(name: &str, value: &str) -> Header {
    Header::from_bytes(name.as_bytes(), value.as_bytes()).unwrap_or_else(|_| {
        Header::from_bytes(&b"X-Empty"[..], &b""[..]).unwrap()
    })
}

fn respond_bytes(req: Request, status: u16, body: Vec<u8>, content_type: &str, extra: &[(&str, &str)]) {
    let mut resp = Response::from_data(body)
        .with_status_code(StatusCode(status))
        .with_header(make_header("Content-Type", content_type))
        .with_header(make_header("Server", &format!("TokenLedger/{}", VERSION)))
        .with_header(make_header("Cache-Control", "no-store"))
        .with_header(make_header("X-Content-Type-Options", "nosniff"))
        .with_header(make_header("Referrer-Policy", "no-referrer"))
        .with_header(make_header("X-Frame-Options", "DENY"));
    for (k, v) in extra {
        resp = resp.with_header(make_header(k, v));
    }
    let _ = req.respond(resp);
}

fn respond_json(req: Request, status: u16, payload: &JsonValue) {
    respond_json_with_headers(req, status, payload, &[]);
}

fn respond_json_with_headers(
    req: Request,
    status: u16,
    payload: &JsonValue,
    extra: &[(&str, &str)],
) {
    let body = serde_json::to_vec(payload).unwrap_or_else(|_| b"{\"ok\":false}".to_vec());
    respond_bytes(req, status, body, "application/json; charset=utf-8", extra);
}

fn respond_error(req: Request, status: u16, message: &str) {
    respond_json(req, status, &json!({"ok": false, "error": message}));
}

fn is_client_error(message: &str) -> bool {
    message.contains("不支持")
        || message.contains("只支持")
        || message.contains("导出格式")
        || message.contains("未知应用")
        || message.contains("参数")
        || message.contains("无效")
        || message.contains("只能")
        || message.contains("需在")
        || message.contains("单价字段")
        || message.contains("模型名过长")
        || message.contains("prices 必须是对象")
        || message.contains("格式不正确")
        || message.contains("过大")
        || message.contains("设置内容")
        || message.contains("汇率")
        || message.contains("锚点")
        || message.contains("布尔值")
}

fn read_json_body(req: &mut Request) -> Result<JsonValue, String> {
    let raw_length = req
        .headers()
        .iter()
        .find(|h| h.field.equiv("Content-Length"))
        .map(|h| h.value.as_str().to_string())
        .unwrap_or_else(|| "0".to_string());
    let length: i64 = raw_length.trim().parse().map_err(|_| "请求长度无效".to_string())?;
    if length <= 0 {
        return Ok(json!({}));
    }
    if length > 2_000_000 {
        return Err("请求内容过大".into());
    }
    let mut body = Vec::with_capacity(length as usize);
    {
        let reader = req.as_reader();
        reader
            .take(length as u64 + 1)
            .read_to_end(&mut body)
            .map_err(|_| "读取请求内容失败".to_string())?;
    }
    let text = String::from_utf8(body).map_err(|_| "请求内容不是有效的 JSON".to_string())?;
    let parsed: JsonValue = serde_json::from_str(&text).map_err(|_| "请求内容不是有效的 JSON".to_string())?;
    if !parsed.is_object() {
        return Err("请求内容格式不正确".into());
    }
    Ok(parsed)
}

fn handle_request(req: Request, service: Arc<Service>, port: u16) {
    if !host_allowed(&req, port) {
        respond_error(req, 403, "仅允许通过 127.0.0.1 或 localhost 访问");
        return;
    }
    let method = req.method().clone();
    let url = req.url().to_string();
    let (path, q) = parse_query(&url);

    match method {
        Method::Get => handle_get(req, &service, &path, &q),
        Method::Post => handle_post(req, &service, &path),
        _ => respond_error(req, 404, "接口不存在"),
    }
}

fn handle_get(
    req: Request,
    service: &Service,
    path: &str,
    q: &std::collections::HashMap<String, String>,
) {
    if path == "/" || path == "/index.html" {
        // 优先读取磁盘页面（便于开发/热替换）；文件缺失时回退到编译期嵌入的页面。
        let (body, source): (Vec<u8>, &str) = match fs::read(&service.web_index) {
            Ok(bytes) => (bytes, "file"),
            Err(_) => (EMBEDDED_INDEX.to_vec(), "embedded"),
        };
        respond_bytes(
            req,
            200,
            body,
            "text/html; charset=utf-8",
            &[
                ("Content-Security-Policy", CSP),
                ("X-Frame-Options", "DENY"),
                ("X-Ledger-Web", source),
            ],
        );
        return;
    }
    if path == "/favicon.ico" {
        respond_bytes(req, 204, Vec::new(), "image/x-icon", &[]);
        return;
    }
    if path == "/api/health" {
        respond_json(
            req,
            200,
            &json!({"ok": true, "app": "token-ledger", "version": VERSION, "time": now_ts()}),
        );
        return;
    }
    if path == "/api/meta" {
        match service.get_meta() {
            Ok(meta) => respond_json(req, 200, &json!({"ok": true, "meta": meta})),
            Err(err) => internal_error(req, "GET", &err),
        }
        return;
    }
    if path == "/api/overview" {
        let range_key = qvalue(q, "range", "all");
        let app = qvalue(q, "app", "all");
        match service.get_overview_cached(&range_key, &app) {
            Ok((overview, hit)) => respond_json_with_headers(
                req,
                200,
                &json!({"ok": true, "overview": overview}),
                &[("X-Ledger-Cache", if hit { "hit" } else { "miss" })],
            ),
            Err(err) => service_error(req, "GET", &err),
        }
        return;
    }
    if path == "/api/sessions" {
        let range_key = qvalue(q, "range", "all");
        let app = qvalue(q, "app", "all");
        let limit: i64 = match q.get("limit").map(|s| s.as_str()).unwrap_or("200").trim().parse() {
            Ok(v) => v,
            Err(_) => {
                respond_error(req, 400, "分页参数不是有效数字");
                return;
            }
        };
        let offset: i64 = match q.get("offset").map(|s| s.as_str()).unwrap_or("0").trim().parse() {
            Ok(v) => v,
            Err(_) => {
                respond_error(req, 400, "分页参数不是有效数字");
                return;
            }
        };
        match service.get_sessions(&range_key, &app, limit, offset) {
            Ok(data) => respond_json(req, 200, &json!({"ok": true, "sessions": data})),
            Err(err) => service_error(req, "GET", &err),
        }
        return;
    }
    if path == "/api/export" {
        let fmt = qvalue(q, "format", "csv");
        let kind = qvalue(q, "kind", "events");
        let range_key = qvalue(q, "range", "all");
        let app = qvalue(q, "app", "all");
        match service.export_data(&fmt, &kind, &range_key, &app) {
            Ok((content_type, content, filename)) => {
                let disposition = format!("attachment; filename=\"{}\"", filename);
                respond_bytes(
                    req,
                    200,
                    content.into_bytes(),
                    &content_type,
                    &[("Content-Disposition", disposition.as_str())],
                );
            }
            Err(err) => service_error(req, "GET", &err),
        }
        return;
    }
    if path.starts_with("/api/") {
        respond_error(req, 404, "接口不存在");
        return;
    }
    respond_error(req, 404, "页面不存在");
}

fn handle_post(req: Request, service: &Service, path: &str) {
    if path == "/api/refresh" {
        let mut req = req;
        if let Err(err) = read_json_body(&mut req) {
            respond_error(req, 400, &err);
            return;
        }
        match service.refresh() {
            Ok(result) => respond_json(req, 200, &json!({"ok": true, "refresh": result})),
            Err(err) => internal_error(req, "POST", &err),
        }
        return;
    }
    if path == "/api/settings" {
        let mut req = req;
        let payload = match read_json_body(&mut req) {
            Ok(v) => v,
            Err(err) => {
                respond_error(req, 400, &err);
                return;
            }
        };
        match service.save_settings(&payload) {
            Ok(config) => respond_json(req, 200, &json!({"ok": true, "config": config})),
            Err(err) => service_error(req, "POST", &err),
        }
        return;
    }
    respond_error(req, 404, "接口不存在");
}

fn internal_error(req: Request, method: &str, detail: &str) {
    eprintln!("{} 请求处理失败：{}", method, detail);
    respond_error(
        req,
        500,
        &format!("{} 请求处理失败，请查看启动窗口日志", method),
    );
}

fn service_error(req: Request, method: &str, detail: &str) {
    if is_client_error(detail) {
        respond_error(req, 400, detail);
    } else {
        internal_error(req, method, detail);
    }
}

pub fn open_browser(url: &str) {
    #[cfg(target_os = "windows")]
    {
        let _ = std::process::Command::new("cmd")
            .args(["/C", "start", "", url])
            .spawn();
    }
    #[cfg(target_os = "macos")]
    {
        let _ = std::process::Command::new("open").arg(url).spawn();
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        let _ = std::process::Command::new("xdg-open").arg(url).spawn();
    }
}

#[cfg(target_os = "windows")]
fn find_chromium_browser() -> Option<String> {
    if let Ok(custom) = std::env::var("TOKEN_LEDGER_BROWSER") {
        let trimmed = custom.trim();
        if !trimmed.is_empty() && std::path::Path::new(trimmed).is_file() {
            return Some(trimmed.to_string());
        }
    }
    let mut candidates: Vec<String> = Vec::new();
    if let Ok(pf) = std::env::var("ProgramFiles") {
        candidates.push(format!("{}\\Microsoft\\Edge\\Application\\msedge.exe", pf));
        candidates.push(format!("{}\\Google\\Chrome\\Application\\chrome.exe", pf));
    }
    if let Ok(pf86) = std::env::var("ProgramFiles(x86)") {
        candidates.push(format!("{}\\Microsoft\\Edge\\Application\\msedge.exe", pf86));
        candidates.push(format!("{}\\Google\\Chrome\\Application\\chrome.exe", pf86));
    }
    if let Ok(local) = std::env::var("LOCALAPPDATA") {
        candidates.push(format!("{}\\Microsoft\\Edge\\Application\\msedge.exe", local));
        candidates.push(format!("{}\\Google\\Chrome\\Application\\chrome.exe", local));
    }
    candidates
        .into_iter()
        .find(|path| std::path::Path::new(path).is_file())
}

#[cfg(target_os = "windows")]
fn widget_window_args(url: &str) -> Vec<String> {
    use windows_sys::Win32::UI::WindowsAndMessaging::{GetSystemMetrics, SM_CXSCREEN, SM_CYSCREEN};
    let (sw, sh) = unsafe { (GetSystemMetrics(SM_CXSCREEN), GetSystemMetrics(SM_CYSCREEN)) };
    let width = 460i32;
    let height = 840i32.min((sh - 80).max(420));
    let x = (sw - width - 28).max(12);
    let y = ((sh - height) / 2).max(20);
    vec![
        format!("--app={}", url),
        format!("--window-size={},{}", width, height),
        format!("--window-position={},{}", x, y),
    ]
}

/// 以 Chromium 应用窗口（无地址栏/标签栏）打开紧凑小组件；找不到浏览器时回退到默认浏览器。
pub fn open_widget_window(url: &str) {
    #[cfg(target_os = "windows")]
    {
        if let Some(browser) = find_chromium_browser() {
            let args = widget_window_args(url);
            if std::process::Command::new(&browser).args(&args).spawn().is_ok() {
                return;
            }
        }
        open_browser(url);
    }
    #[cfg(target_os = "macos")]
    {
        open_browser(url);
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        open_browser(url);
    }
}

pub struct RunningServer {
    pub port: u16,
    pub join: std::thread::JoinHandle<()>,
}

pub fn start_server(
    service: Arc<Service>,
    port: u16,
    no_browser: bool,
) -> Result<RunningServer, String> {
    let candidates: Vec<u16> = if port == 0 {
        vec![0]
    } else {
        (port..port.saturating_add(20)).collect()
    };
    let mut bound: Option<(Server, u16)> = None;
    let mut last_err: Option<String> = None;
    for candidate in candidates {
        match Server::http(("127.0.0.1", candidate)) {
            Ok(server) => {
                let actual = server
                    .server_addr()
                    .to_ip()
                    .map(|addr| addr.port())
                    .unwrap_or(candidate);
                bound = Some((server, actual));
                break;
            }
            Err(err) => {
                last_err = Some(err.to_string());
            }
        }
    }
    let Some((server, actual_port)) = bound else {
        return Err(format!(
            "无法绑定本地端口（{}）。可尝试关闭占用端口的程序，或用 --port 指定其他端口。",
            last_err.unwrap_or_else(|| "未知错误".into())
        ));
    };

    let url = format!("http://127.0.0.1:{}/", actual_port);
    println!();
    println!("Token 计费管理器已启动：{}", url);
    println!("服务与扫描核心：Rust（单进程，无 Python 依赖）；数据只在本机处理。");
    println!("关闭此窗口或按 Ctrl+C 停止服务。");
    println!();

    if !no_browser {
        let url_clone = url.clone();
        std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(500));
            open_browser(&url_clone);
        });
    }

    let join = std::thread::spawn(move || {
        for request in server.incoming_requests() {
            let svc = Arc::clone(&service);
            std::thread::spawn(move || {
                handle_request(request, svc, actual_port);
            });
        }
    });
    Ok(RunningServer {
        port: actual_port,
        join,
    })
}

pub fn run_server(service: Arc<Service>, port: u16, no_browser: bool) -> i32 {
    match start_server(service, port, no_browser) {
        Ok(running) => {
            let _ = running.join.join();
            0
        }
        Err(message) => {
            println!("启动失败：{}", message);
            1
        }
    }
}

pub fn parse_serve_args(args: &[String]) -> Result<(u16, Option<PathBuf>, Option<String>, bool, bool), String> {
    let mut port: Option<u16> = None;
    let mut data_dir: Option<PathBuf> = None;
    let mut cli_home: Option<String> = None;
    let mut no_browser = false;
    let mut no_scan = false;
    let mut i = 0usize;
    while i < args.len() {
        match args[i].as_str() {
            "--port" => {
                if i + 1 >= args.len() {
                    return Err("--port requires a value".into());
                }
                let raw = &args[i + 1];
                port = Some(raw.parse::<u16>().map_err(|_| format!("无效端口：{}", raw))?);
                i += 2;
            }
            "--data-dir" => {
                if i + 1 >= args.len() {
                    return Err("--data-dir requires a value".into());
                }
                data_dir = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--home" => {
                if i + 1 >= args.len() {
                    return Err("--home requires a value".into());
                }
                cli_home = Some(args[i + 1].clone());
                i += 2;
            }
            "--no-browser" => {
                no_browser = true;
                i += 1;
            }
            "--no-scan" => {
                no_scan = true;
                i += 1;
            }
            other => return Err(format!("Unknown argument: {}", other)),
        }
    }
    let port = match port {
        Some(p) => p,
        None => std::env::var("TOKEN_LEDGER_PORT")
            .ok()
            .and_then(|s| s.trim().parse::<u16>().ok())
            .unwrap_or(3210),
    };
    Ok((port, data_dir, cli_home, no_browser, no_scan))
}

pub fn parse_tray_args(
    args: &[String],
) -> Result<(u16, Option<PathBuf>, Option<String>, bool, bool), String> {
    let mut port: Option<u16> = None;
    let mut data_dir: Option<PathBuf> = None;
    let mut cli_home: Option<String> = None;
    let mut no_open = false;
    let mut no_scan = false;
    let mut i = 0usize;
    while i < args.len() {
        match args[i].as_str() {
            "--port" => {
                if i + 1 >= args.len() {
                    return Err("--port requires a value".into());
                }
                let raw = &args[i + 1];
                port = Some(raw.parse::<u16>().map_err(|_| format!("无效端口：{}", raw))?);
                i += 2;
            }
            "--data-dir" => {
                if i + 1 >= args.len() {
                    return Err("--data-dir requires a value".into());
                }
                data_dir = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--home" => {
                if i + 1 >= args.len() {
                    return Err("--home requires a value".into());
                }
                cli_home = Some(args[i + 1].clone());
                i += 2;
            }
            "--no-open" | "--no-browser" => {
                no_open = true;
                i += 1;
            }
            "--no-scan" => {
                no_scan = true;
                i += 1;
            }
            other => return Err(format!("Unknown argument: {}", other)),
        }
    }
    let port = match port {
        Some(p) => p,
        None => std::env::var("TOKEN_LEDGER_PORT")
            .ok()
            .and_then(|s| s.trim().parse::<u16>().ok())
            .unwrap_or(3210),
    };
    Ok((port, data_dir, cli_home, no_open, no_scan))
}

use std::path::PathBuf;