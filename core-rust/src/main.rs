fn main() {
    let code = ledger_core::run_cli();
    if code != 0 {
        std::process::exit(code);
    }
}