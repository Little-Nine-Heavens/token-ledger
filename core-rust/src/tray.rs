//! 原生桌面托盘壳：复用同一个 `ledger-core.exe` 与本地 HTTP 服务，
//! 不引入 Electron / WebView2，只调用 Win32 托盘与菜单 API。
//! 菜单动作：打开小组件（Chromium `--app` 迷你窗）、打开完整面板、只读刷新、退出。

use crate::service::Service;
use std::sync::{Arc, OnceLock};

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

struct TrayCtx {
    service: Arc<Service>,
    port: u16,
}

static CTX: OnceLock<TrayCtx> = OnceLock::new();

#[cfg(target_os = "windows")]
mod platform {
    use super::{fmt_thousands, CTX};
    use crate::server::{open_browser, open_widget_window};
    use std::io::Write;
    use std::sync::atomic::{AtomicIsize, Ordering};
    use std::time::Duration;
    use windows_sys::Win32::Foundation::{HWND, LPARAM, LRESULT, POINT, WPARAM};
    use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows_sys::Win32::UI::Shell::{
        Shell_NotifyIconW, NIF_ICON, NIF_INFO, NIF_MESSAGE, NIF_TIP, NIIF_INFO, NIM_ADD,
        NIM_DELETE, NIM_MODIFY, NOTIFYICONDATAW,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        AppendMenuW, CreatePopupMenu, CreateWindowExW, DefWindowProcW, DestroyMenu, DestroyWindow,
        DispatchMessageW, GetCursorPos, GetMessageW, GetSystemMetrics, LoadIconW, LoadImageW,
        MessageBoxW, PostMessageW, PostQuitMessage, RegisterClassW, SetForegroundWindow,
        SetMenuDefaultItem, TrackPopupMenu, TranslateMessage, IDI_APPLICATION, IMAGE_ICON,
        LR_DEFAULTCOLOR, MF_SEPARATOR, MF_STRING, MB_ICONERROR, MB_OK, SM_CXSCREEN, SM_CXSMICON,
        SM_CYSCREEN, SM_CYSMICON, TPM_BOTTOMALIGN, TPM_NONOTIFY, TPM_RETURNCMD, TPM_RIGHTBUTTON,
        WM_APP, WM_CLOSE, WM_CONTEXTMENU, WM_DESTROY, WM_ENDSESSION, WM_LBUTTONDBLCLK, WM_NULL,
        WM_RBUTTONUP, WNDCLASSW, WS_OVERLAPPEDWINDOW,
    };

    const CLASS_NAME: &str = "TokenLedgerTrayWindow";
    const WINDOW_TITLE: &str = "Token Ledger Tray";
    const WM_TRAY: u32 = WM_APP + 1;
    const TRAY_UID: u32 = 1;

    const ID_WIDGET: u32 = 101;
    const ID_PANEL: u32 = 102;
    const ID_REFRESH: u32 = 103;
    const ID_EXIT: u32 = 104;

    static TRAY_HWND: AtomicIsize = AtomicIsize::new(0);

    fn wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    fn copy_wide(dst: &mut [u16], s: &str) {
        if dst.is_empty() {
            return;
        }
        let mut idx = 0usize;
        for unit in s.encode_utf16() {
            if idx + 1 >= dst.len() {
                break;
            }
            dst[idx] = unit;
            idx += 1;
        }
        dst[idx] = 0;
    }

    unsafe fn base_nid(hwnd: HWND) -> NOTIFYICONDATAW {
        let mut nid: NOTIFYICONDATAW = std::mem::zeroed();
        nid.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
        nid.hWnd = hwnd;
        nid.uID = TRAY_UID;
        nid
    }

    unsafe fn load_brand_icon() -> windows_sys::Win32::UI::WindowsAndMessaging::HICON {
        let hinstance = GetModuleHandleW(std::ptr::null());
        let cx = GetSystemMetrics(SM_CXSMICON);
        let cy = GetSystemMetrics(SM_CYSMICON);
        // build.rs 通过 winresource 把 assets/tokenledger.ico 以资源 ID 1 编进 exe。
        let icon = LoadImageW(
            hinstance,
            1usize as *const u16,
            IMAGE_ICON,
            cx.max(16),
            cy.max(16),
            LR_DEFAULTCOLOR,
        );
        if !icon.is_null() {
            return icon;
        }
        LoadIconW(std::ptr::null_mut(), IDI_APPLICATION)
    }

    unsafe fn add_tray_icon(hwnd: HWND) -> bool {
        let mut nid = base_nid(hwnd);
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP;
        nid.uCallbackMessage = WM_TRAY;
        nid.hIcon = load_brand_icon();
        copy_wide(&mut nid.szTip, "Token Ledger · 本地只读运行中");
        Shell_NotifyIconW(NIM_ADD, &nid) != 0
    }

    unsafe fn remove_tray_icon(hwnd: HWND) {
        let nid = base_nid(hwnd);
        Shell_NotifyIconW(NIM_DELETE, &nid);
    }

    unsafe fn set_tip(hwnd: HWND, text: &str) {
        if hwnd.is_null() {
            return;
        }
        let mut nid = base_nid(hwnd);
        nid.uFlags = NIF_TIP;
        copy_wide(&mut nid.szTip, text);
        Shell_NotifyIconW(NIM_MODIFY, &nid);
    }

    unsafe fn balloon(hwnd: HWND, title: &str, text: &str) {
        if hwnd.is_null() {
            return;
        }
        let mut nid = base_nid(hwnd);
        nid.uFlags = NIF_INFO;
        copy_wide(&mut nid.szInfoTitle, title);
        copy_wide(&mut nid.szInfo, text);
        nid.dwInfoFlags = NIIF_INFO;
        Shell_NotifyIconW(NIM_MODIFY, &nid);
    }

    fn open_widget() {
        if let Some(ctx) = CTX.get() {
            let url = format!(
                "http://127.0.0.1:{}/?widget=1&auto=60#widget",
                ctx.port
            );
            open_widget_window(&url);
        }
    }

    fn open_panel() {
        if let Some(ctx) = CTX.get() {
            let url = format!("http://127.0.0.1:{}/", ctx.port);
            open_browser(&url);
        }
    }

    fn refresh_async(hwnd_val: isize) {
        let Some(ctx) = CTX.get() else { return };
        let service = ctx.service.clone();
        unsafe {
            set_tip(hwnd_val as HWND, "Token Ledger · 正在只读刷新…");
        }
        std::thread::spawn(move || {
            let hwnd = hwnd_val as HWND;
            match service.refresh() {
                Ok(payload) => {
                    let total: i64 = payload["apps"]
                        .as_array()
                        .map(|arr| {
                            arr.iter()
                                .map(|a| a["total_tokens"].as_i64().unwrap_or(0))
                                .sum()
                        })
                        .unwrap_or(0);
                    let detail = format!("刷新完成 · 共 {} Token（本地只读）", fmt_thousands(total));
                    unsafe {
                        set_tip(hwnd, "Token Ledger · 本地只读运行中");
                        balloon(hwnd, "Token Ledger", &detail);
                    }
                }
                Err(err) => unsafe {
                    set_tip(hwnd, "Token Ledger · 本地只读运行中");
                    let msg = if err.chars().count() > 180 {
                        format!("{}…", err.chars().take(180).collect::<String>())
                    } else {
                        err
                    };
                    balloon(hwnd, "刷新失败", &msg);
                },
            }
        });
    }

    fn handle_action(id: u32, hwnd: HWND) {
        match id {
            ID_WIDGET => open_widget(),
            ID_PANEL => open_panel(),
            ID_REFRESH => refresh_async(hwnd as isize),
            ID_EXIT => unsafe {
                remove_tray_icon(hwnd);
                DestroyWindow(hwnd);
            },
            _ => {}
        }
    }

    unsafe fn show_menu(hwnd: HWND) {
        let menu = CreatePopupMenu();
        if menu.is_null() {
            return;
        }
        let items = [
            (ID_WIDGET, "打开小组件（桌面迷你窗）"),
            (ID_PANEL, "打开完整面板"),
        ];
        for (id, label) in items {
            let w = wide(label);
            AppendMenuW(menu, MF_STRING, id as usize, w.as_ptr());
        }
        AppendMenuW(menu, MF_SEPARATOR, 0, std::ptr::null());
        let refresh = wide("刷新本地用量（只读）");
        AppendMenuW(menu, MF_STRING, ID_REFRESH as usize, refresh.as_ptr());
        AppendMenuW(menu, MF_SEPARATOR, 0, std::ptr::null());
        let exit = wide("退出");
        AppendMenuW(menu, MF_STRING, ID_EXIT as usize, exit.as_ptr());
        SetMenuDefaultItem(menu, ID_WIDGET, 0);

        let mut pt: POINT = std::mem::zeroed();
        GetCursorPos(&mut pt);
        SetForegroundWindow(hwnd);
        let cmd = TrackPopupMenu(
            menu,
            TPM_RIGHTBUTTON | TPM_BOTTOMALIGN | TPM_RETURNCMD | TPM_NONOTIFY,
            pt.x,
            pt.y,
            0,
            hwnd,
            std::ptr::null(),
        );
        DestroyMenu(menu);
        PostMessageW(hwnd, WM_NULL, 0, 0);
        if cmd != 0 {
            handle_action(cmd as u32, hwnd);
        }
    }

    unsafe extern "system" fn wnd_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        match msg {
            WM_TRAY => {
                let event = (lparam as u32) & 0xFFFF;
                if event == WM_LBUTTONDBLCLK {
                    open_widget();
                } else if event == WM_RBUTTONUP || event == WM_CONTEXTMENU {
                    show_menu(hwnd);
                }
                0
            }
            WM_CLOSE => {
                remove_tray_icon(hwnd);
                DestroyWindow(hwnd);
                0
            }
            WM_ENDSESSION => {
                remove_tray_icon(hwnd);
                DestroyWindow(hwnd);
                0
            }
            WM_DESTROY => {
                TRAY_HWND.store(0, Ordering::Relaxed);
                PostQuitMessage(0);
                0
            }
            _ => DefWindowProcW(hwnd, msg, wparam, lparam),
        }
    }

    fn register_and_create(port: u16) -> Result<HWND, String> {
        unsafe {
            let hinstance = GetModuleHandleW(std::ptr::null());
            let class_w = wide(CLASS_NAME);
            let wc = WNDCLASSW {
                style: 0,
                lpfnWndProc: Some(wnd_proc),
                cbClsExtra: 0,
                cbWndExtra: 0,
                hInstance: hinstance,
                hIcon: std::ptr::null_mut(),
                hCursor: std::ptr::null_mut(),
                hbrBackground: std::ptr::null_mut(),
                lpszMenuName: std::ptr::null(),
                lpszClassName: class_w.as_ptr(),
            };
            let atom = RegisterClassW(&wc);
            if atom == 0 {
                // 1410 = ERROR_CLASS_ALREADY_EXISTS，重复启动同进程不可能，但允许继续尝试创建。
                let err = windows_sys::Win32::Foundation::GetLastError();
                if err != 1410 {
                    return Err(format!("注册托盘窗口类失败（Win32 错误 {}）", err));
                }
            }
            let title_w = wide(&format!("{} {}", WINDOW_TITLE, port));
            let hwnd = CreateWindowExW(
                0,
                class_w.as_ptr(),
                title_w.as_ptr(),
                WS_OVERLAPPEDWINDOW,
                0,
                0,
                0,
                0,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                hinstance,
                std::ptr::null_mut(),
            );
            if hwnd.is_null() {
                let err = windows_sys::Win32::Foundation::GetLastError();
                return Err(format!("创建托盘窗口失败（Win32 错误 {}）", err));
            }
            Ok(hwnd)
        }
    }

    pub fn run(service: std::sync::Arc<crate::service::Service>, port: u16, no_open: bool) -> i32 {
        let _ = CTX.set(super::TrayCtx { service, port });
        let hwnd = match register_and_create(port) {
            Ok(h) => h,
            Err(err) => {
                let _ = writeln!(std::io::stderr(), "{}", err);
                return 1;
            }
        };
        TRAY_HWND.store(hwnd as isize, Ordering::Relaxed);
        let added = unsafe { add_tray_icon(hwnd) };
        if !added {
            let _ = writeln!(std::io::stderr(), "托盘图标创建失败（无法调用 Shell_NotifyIconW）。");
            unsafe {
                DestroyWindow(hwnd);
            }
            return 1;
        }
        {
            let mut out = std::io::stdout();
            let _ = writeln!(out, "桌面托盘已就绪：双击托盘图标打开小组件，右键菜单可打开面板/刷新/退出。");
            let _ = writeln!(out, "本地地址：http://127.0.0.1:{}/ （仅监听 127.0.0.1，不联网）", port);
        }

        if !no_open {
            std::thread::spawn(move || {
                std::thread::sleep(Duration::from_millis(700));
                open_widget();
            });
        }

        unsafe {
            let mut msg: windows_sys::Win32::UI::WindowsAndMessaging::MSG = std::mem::zeroed();
            loop {
                let ret = GetMessageW(&mut msg, std::ptr::null_mut(), 0, 0);
                if ret <= 0 {
                    break;
                }
                TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
            remove_tray_icon(hwnd);
        }
        0
    }

    pub fn show_error(title: &str, message: &str) {
        unsafe {
            let t = wide(title);
            let m = wide(message);
            MessageBoxW(
                std::ptr::null_mut(),
                m.as_ptr(),
                t.as_ptr(),
                MB_OK | MB_ICONERROR,
            );
        }
    }

    // 保留这些导入给未来扩展（窗口定位使用），避免不同 windows-sys 版本下的未使用告警。
    #[allow(dead_code)]
    fn screen_metrics() -> (i32, i32) {
        unsafe { (GetSystemMetrics(SM_CXSCREEN), GetSystemMetrics(SM_CYSCREEN)) }
    }
}

#[cfg(target_os = "windows")]
pub fn run_tray(service: Arc<Service>, port: u16, no_open: bool) -> i32 {
    platform::run(service, port, no_open)
}

#[cfg(target_os = "windows")]
pub fn show_error(title: &str, message: &str) {
    platform::show_error(title, message);
}

#[cfg(not(target_os = "windows"))]
pub fn run_tray(_service: Arc<Service>, _port: u16, _no_open: bool) -> i32 {
    eprintln!("桌面托盘目前仅支持 Windows；请使用 `ledger-core serve` 并在浏览器中打开。");
    1
}

#[cfg(not(target_os = "windows"))]
pub fn show_error(_title: &str, _message: &str) {}

#[allow(dead_code)]
fn _unused_fmt_guard() -> String {
    fmt_thousands(0)
}