# Token Ledger · Local Usage Ledger

[简体中文](README.md) | **English**

![Token Ledger brand banner](docs/brand-banner.svg)

![version](https://img.shields.io/badge/version-1.8.0-1E6049) ![license](https://img.shields.io/badge/license-MIT-2F6B57) ![platform](https://img.shields.io/badge/platform-Windows%2010%2F11-4D5DF0) ![runtime](https://img.shields.io/badge/Rust-single%20exe%202.40%20MiB-E05D44) ![privacy](https://img.shields.io/badge/local--only%20%C2%B7%20zero%20network-1E6049)

A **local, read-only, zero-network** token usage and cost dashboard for AI coding tools on Windows. Version **1.8.0** ships **seven read-only adapters** — OpenCode, Codex, WorkBuddy, Cherry Studio, Claude Code, Cline / Roo / Kilo (measurable) and TraeWork CN (safe lock detection only; encrypted DB is never read) — and explicitly does **not** touch Antigravity because of account-ban and private-RPC risks.

Everything runs in a **single 2.40 MiB native Windows executable**: Rust scanner, SQLite cache, pricing engine, local HTTP server, embedded single-file UI, Win32 tray icon and desktop widget. No Python, Node, Electron, Tauri or WebView2 is required at runtime.

## Why another token monitor?

| Area | Typical tools | Token Ledger 1.8.0 |
|---|---|---|
| Windows distribution | Node / Python / Electron bundles | **One 2.40 MiB GUI exe** with tray + widget + embedded UI |
| Ecosystem coverage | Mostly Claude Code / Codex only | **7 read-only adapters** including OpenCode, WorkBuddy, Cherry Studio, Claude Code, Cline family, Cherry Studio and safe-locked TraeWork CN |
| Codex accuracy | Thread-table totals can inherit forked baselines | **Per-call rollout parsing** with four-way token split, `response_id` hashing, fork-baseline correction and real date/model attribution |
| Pricing | Small hard-coded table; `-free` models silently dropped or shown as $0 | **Layered prices**: 343-model LiteLLM build-time snapshot < 43 curated presets < user overrides; safe alias normalization never strips `free` |
| Free models | Ambiguous or hidden | **Included by default with an explicit banner**; zero-cost estimate only when no recorded cost exists; one-click toggle excludes them from overview, sessions and exports without deleting cache |
| Cost transparency | Single opaque number | **Cache hit rate + cache-savings estimate + non-official-bill disclaimer everywhere**; Python ↔ Rust parity harness reproduces every event and API response |
| Privacy | Telemetry / accounts / cloud sync | **Zero network at runtime**, no account, no telemetry, no prompt content, no credentials; SQLite opened `mode=ro` with `query_only=ON` and `busy_timeout=2000` |

## Quick start

1. **Single exe (recommended)**: download the single-file ZIP from [GitHub Releases](https://github.com/Little-Nine-Heavens/token-ledger/releases/latest), extract it to a writable folder, and double-click TokenLedger.exe. It creates a sibling `data\` folder, starts the native tray and opens the desktop widget. A second launch wakes the existing instance instead of starting another one.
2. **Portable folder**: unzip `dist\TokenLedger-1.8.0-win64.zip` and run `启动.cmd` (browser UI) or `启动-桌面.cmd` (tray + widget). Data stays in `data\` next to the binaries.
3. **From source** (requires Rust toolchain on Windows for building only): run `powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\build_rust.ps1`, then `core-rust\target\release\ledger-core.exe serve --port 3210 --no-browser --data-dir .\data`.
4. **Widget deep link**: `http://127.0.0.1:3210/?widget=1`; add `&auto=N` (15–3600 seconds) for local overview-only auto refresh. The tray opens `?widget=1&auto=60` by default.
5. **Python fallback** (optional, standard library only, Python ≥ 3.10): set `TOKEN_LEDGER_SERVER=python` and run `启动.cmd`, or run `python server\app.py --port 3210 --data-dir .\data --no-browser --no-scan`. Python is a parity baseline and fallback, never required for normal use.

## What is new in 1.8.0

- **Claude Code adapter**: recursively reads `~/.claude/projects/**/*.jsonl` (or `CLAUDE_CONFIG_DIR`). Only `type=assistant` records with `message.usage` are parsed; `input_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens` and `output_tokens` are stored as four separate fields. Duplicate `(sessionId, requestId | message.id)` entries keep the larger total. Subagent (`isSidechain`) and project basename are recorded; `message.content` is never stored.
- **Cline / Roo Code / Kilo Code adapter**: auto-detects VS Code `globalStorage` extensions `saoudrizwan.claude-dev`, `rooveterinaryinc.roo-cline` and `kilocode.kilo-code` (or `CLINE_STORAGE_DIR`). Only numeric whitelist fields from `say="api_req_started"` entries in `tasks/*/ui_messages.json` are read (`tokensIn`, `tokensOut`, `cacheReads`, `cacheWrites`, `cost`, `ts`); prompt/completion text is never stored. Recorded cost in number or numeric-string form takes precedence.
- **Layered pricing snapshot**: `scripts/sync_litellm_prices.py` builds `core-rust/assets/builtin_prices.json` offline from LiteLLM's `model_prices_and_context_window.json` (chat/responses only, finite non-negative prices, USD per 1M tokens, commit `7f26b199e18f13601e04af7002f476742ad2ae35`, snapshot date 2026-12-22, 343 normalized models, under 80 KiB). Lookup precedence: **LiteLLM snapshot < 43 curated presets < user settings**. Safe normalization handles `-YYYY-MM-DD`, `-YYYYMMDD`, `@YYYYMMDD`, `-latest`, numeric `-`/`.` aliases and provider prefix stripping, but never strips `-free`, `:free`, `(free)`, `（free）` or `_free`.
- **Free-model policy and toggle**: models with a free marker (`-free`, `:free`, `(free)`, `（free）`, `_free`, standalone `free`, etc.) are included by default. Without recorded cost they are estimated at $0 and tagged `FREE`; recorded native cost is preserved when present. A persistent banner on Overview explains the policy; `FREE` tags appear in model and price tables; Settings has an `Include Free models` switch. Turning it off excludes free events from Overview, Sessions, CSV event export and JSON snapshot without deleting cached rows; turning it on restores immediately. API fields: `include_free_models`, `free_policy`, `free.*` and `is_free`.
- **Read-only hardening**: every external SQLite source is opened read-only with `PRAGMA query_only=ON` and `busy_timeout=2000` in both Python and Rust; own cache DB remains writable with its own timeout.

## Interfaces

Local HTTP binds only to `127.0.0.1` and validates the `Host` header. Main endpoints:

| Method | Path | Purpose |
|---|---|---|
| GET | `/`, `/index.html` | Single-file dashboard; `?widget=1#widget`, optional `&auto=N` |
| GET | `/api/health` | Version and health (`1.8.0`) |
| GET | `/api/meta` | Config (including `include_free_models`, `codex_official_tokens`), pricing rows with `is_free`, `price_snapshot`, `free_policy`, safety and billing disclaimers |
| GET | `/api/overview?range=all\|90d\|30d\|7d\|today&app=all\|opencode\|codex\|workbuddy\|cherrystudio\|traework\|claudecode\|cline` | Overview JSON with integrity checks, subscription notice, free policy stats and `X-Ledger-Cache: hit\|miss` |
| GET | `/api/sessions?range=&app=&limit=&offset=` | Session list (free events excluded when toggle is off) |
| GET | `/api/export?format=csv\|json&kind=events\|daily\|models\|sessions&range=&app=` | CSV/JSON export; JSON snapshot includes `config.include_free_models` |
| POST | `/api/refresh` | Read-only rescan of local logs; invalidates overview cache |
| POST | `/api/settings` | Save currency, FX rate, prices, boolean `include_free_models` and optional `codex_official_tokens` |

Environment overrides: `OPENCODE_DB`, `CODEX_STATE_DB`, `CODEX_SESSIONS_DIR`, `WORKBUDDY_HOME`, `CHERRYSTUDIO_DB`, `TRAEWORK_DB` / `TRAEWORK_HOME`, `CLAUDE_CONFIG_DIR`, `CLINE_STORAGE_DIR`, `TOKEN_LEDGER_DATA`, `TOKEN_LEDGER_PORT`, `TOKEN_LEDGER_SERVER`, `TOKEN_LEDGER_PYTHON`, `TOKEN_LEDGER_RUST_CORE`.

## Privacy and safety boundaries

- Reads only local usage metadata already written to disk; never reads credentials (`auth.json`, cookies, API keys, Cherry credential columns) or prompt/response content.
- Never calls vendor APIs, queries quotas, uses proxies, injects hooks, captures packets or writes back to any source app.
- Never reads process memory, extracts keys or decrypts TraeWork CN's database; only checks existence and first 16 bytes.
- No telemetry, no CDN, no external fonts or scripts; UI assets are embedded or served from `127.0.0.1`.
- Cost figures are **API list-price reference estimates**, not official bills. Subscription plans such as ChatGPT Plus are charged by plan quota/monthly fee, not per-token API rates.
- `TokenLedger.exe` is unsigned; verify SHA256 hashes in `dist\SHA256SUMS-single.txt` and SmartScreen may warn on first launch.

## Tests and verification

```powershell
# All Python unit / API / adapter / Free policy / Rust parity / tray / portable / single-exe tests (61 tests)
python -m unittest discover -s tests -p "test_*.py" -v

# Real-data reconciliation: Rust core ↔ Python (7 apps, per-event + metadata)
python tests\reconcile_rust.py

# Real-data reconciliation: Rust HTTP ↔ Python (40 API/export groups, byte-exact CSV)
python tests\reconcile_server.py

# Headless Chrome UI acceptance and screenshot refresh (service on 3210, CDP on 9223)
python tests\ui_acceptance.py --base-url http://127.0.0.1:3210 --cdp-port 9223 --out-dir docs
```

v1.8.0 verification results: **61/61 tests passed** (including 7-app fixture parity, Free toggle API parity, read-only checks, Claude/Cline privacy decoys and cache behavior); `test_desktop_portable` passed 5 consecutive runs; `reconcile_rust.py` consistent across 7 apps; `reconcile_server.py` 40/40 groups consistent; headless Chrome UI acceptance passed with zero JS exceptions and local-only requests.

## Repository map and more docs

- [`CHANGELOG.md`](CHANGELOG.md) — version history
- [`PRIVACY_AND_SAFETY.md`](PRIVACY_AND_SAFETY.md) — privacy, read-only and data-flow details
- [`ROADMAP.md`](ROADMAP.md) — public roadmap and explicit non-goals (Antigravity, 豆包工作, decryption)
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — architecture and Mermaid data flow

```text
core-rust/          Rust single-process binary + GUI single-exe + embedded pricing snapshot
server/             Python fallback & parity baseline (standard library)
web/index.html      Single-file UI (inline CSS/JS, 17 SVG symbols, no external assets)
scripts/            Build, package, brand asset generation, offline LiteLLM snapshot sync
tests/              Unit tests, Rust/Python parity harnesses, headless Chrome UI acceptance
assets/ docs/       Original brand icons, banner, icon system, architecture docs
dist/               Packaged releases (not tracked in Git; 1.8.0 latest)
```

## License and non-goals

MIT License © 2026 Token Ledger Contributors. The icons are original geometric designs, not official vendor trademarks.

Explicit non-goals: no Antigravity (account-ban risk), no 豆包工作 internal data (no stable local token ledger), no TraeWork CN decryption/process-memory reading, no login/credential access, no network calls at runtime. For Chinese details see [`README.md`](README.md).
