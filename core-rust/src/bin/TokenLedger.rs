#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

//! 单文件轻量 GUI 版入口：内嵌完整页面，不依赖 web/、脚本或 Python。
//! 双击运行 = 启动原生托盘 + 打开桌面小组件；重复双击会直接唤起已有实例的小组件。

fn main() {
    let code = ledger_core::run_gui();
    if code != 0 {
        std::process::exit(code);
    }
}