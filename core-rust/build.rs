fn main() {
    println!("cargo:rerun-if-changed=../assets/tokenledger.ico");
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows") {
        let mut res = winresource::WindowsResource::new();
        res.set_icon("../assets/tokenledger.ico");
        res.set("ProductName", "Token Ledger");
        res.set("FileDescription", "Token Ledger - Local Usage Ledger");
        res.set("CompanyName", "Token Ledger Contributors");
        res.set("LegalCopyright", "Copyright (c) 2026 Token Ledger Contributors");
        if let Err(err) = res.compile() {
            panic!("编译 Windows 图标/版本资源失败: {err}");
        }
    }
}