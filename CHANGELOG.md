# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格，版本号使用语义化版本。

## [1.8.0] - 2026-12-22

### Added

- **Claude Code 适配器（Python / Rust）**：递归只读 `~/.claude/projects/**/*.jsonl`（`CLAUDE_CONFIG_DIR` 可覆盖），只解析 `assistant` 的 `message.usage` 四项，`(sessionId, requestId | message.id)` 去重取较大值，支持子代理与项目 basename，不保存 `message.content`。
- **Cline / Roo Code / Kilo Code 适配器（Python / Rust）**：自动探测 VS Code `globalStorage` 三个扩展或 `CLINE_STORAGE_DIR`；只读 `tasks/*/ui_messages.json` 的 `say="api_req_started"` 白名单 Token/费用数值（含 `cost` 数字与数字字符串），不保存 prompt/completion 正文。
- **LiteLLM 构建期价格快照**：新增 `scripts/sync_litellm_prices.py` 与 `core-rust/assets/builtin_prices.json`（343 个模型、2026-12-22、commit `7f26b199e18f13601e04af7002f476742ad2ae35`、<80 KiB）；两端分层查找 LiteLLM 快照 < 43 条内置预置 < 用户价格，新增安全别名归一化（日期/`-latest`/数字分隔符/provider 前缀；绝不剥 free 后缀）。
- **Free 模型政策与开关**：带 free 标记模型默认计入并标 `FREE`，无记录费用按 0 估算、已有记录费用保留；总览常驻声明横幅、模型/价格表标签、设置页开关 `include_free_models`；关闭后仅从总览/会话/CSV events/JSON 快照排除，缓存不删除；API 新增 `free_policy`、summary `free_*`、apps `free_*`、models `is_free`、meta `price_snapshot`/`price_rows[].is_free`。
- **7 应用图标与前端生态**：新增原创 `assets/icons/claudecode.svg`、`cline.svg`、页面 2 个 symbol（共 17 个），生态条 `auto-fit` 自适应 + 未安装灰态；应用卡片/生态条/自检/小组件均覆盖 7 应用。
- **导入隔离与文档**：新增 `README.en.md`；`.gitignore` 加固 `data_backup*/`、`data_*/`、`*codex_rollout_index*.json`、`实施方案提示词*.md`。

### Changed

- 版本升至 `1.8.0`（Cargo.toml / Cargo.lock / catalog.rs / service.py / 测试断言）；发布物升级为 `TokenLedger-1.8.0-*`，单文件 exe 2.40 MiB（2,517,504 字节）。
- 所有外部 SQLite 适配器统一 `mode=ro` + `PRAGMA query_only=ON` + `PRAGMA busy_timeout=2000`（Rust 四个 SQLite 适配器、Python `sqlite_ro`）；本工具自有缓存库仍可写。
- 数据源自检补充 Claude/Cline 说明；Codex 84 条旧段在 README/UI 明确写为「已从 `token_count` 拆出四项、未拆分为 0，但保守标为汇总、不计入缓存省钱」。
- `tests/test_desktop_portable.py` 隔离新适配器环境变量并为临时目录启用 `ignore_cleanup_errors=True`，连续 5 次运行全部通过。
- `reconcile_rust.py` 扩展至 7 应用；`reconcile_live.py` 只读连接补 `busy_timeout=2000`。

### Verified

- 全部 Python 测试 **61/61 通过**（含 Claude/Cline 夹具、隐私诱饵零泄漏、缓存短路、Free 政策开关、Rust 7 应用扫描与服务层对账）；`test_desktop_portable` 连跑 5 次 3/3 通过；`cargo test --release` 通过（0 项内置测试，Rust 行为由 Python 夹具与接口对账覆盖）。
- `reconcile_rust.py` 7 应用逐事件一致（Claude/Cline 0 用量）；`reconcile_server.py` 40/40 接口/CSV 字节一致；无头 Chrome 界面验收全通过并重拍 6 张截图，零 JS 异常/零外链。
- 发布物：`TokenLedger-1.8.0-single\TokenLedger.exe` 2,517,504 B SHA256 `FC8773F0…7983BB`；`TokenLedger-1.8.0-single.zip` 1,327,942 B SHA256 `FCF1C432…7469CD`；`TokenLedger-1.8.0-win64.zip` 1,381,702 B SHA256 `654830DC…1FAAF7`；单文件复制到临时目录独立启动冒烟通过（内嵌页面 `X-Ledger-Web: embedded`，health 1.8.0）。

## [1.7.0] - 2026-12-22

### Added

- **Codex 适配器高精度重构（Phase 1）**：Python / Rust 双端重写，直接从本地 rollout `token_usage_record` 逐次拆分 `未缓存输入 / 缓存读 / 缓存写 / 输出`（`reasoning` 为输出子集，不重复加总）；`response_id` SHA1 哈希跨文件去重、同线程多文件合并修正 fork 继承基线；不在 `threads` 表的孤儿 rollout 补采；按真实调用日期 + 模型归因；仅缺逐次记录的旧段回退 `token_count` 汇总并计入未拆分兜底。
- **缓存经济账单**：overview / apps / models 新增 `cache_hit_rate_pct` 与 `cache_savings_usd`（仅统计 `exact + unknown=0 + 同时配置 input/cache_read` 事件）；前端总览说明、模型表、小组件同步展示
- **独立公式单测**：`test_cache_savings_only_for_exact_priced_cache_read` 覆盖缓存节省公式与口径边界。

### Changed

- Codex 派生缓存索引升至 v2（按 SHA1、只存数值/时间戳/模型/项目名，不存正文、凭据、完整 cwd、原始 response_id），旧 v1 缓存自动失效重建。
- 前端文案全面更新：不再称 Codex「仅有汇总总量/按线程最近更新时间/无调用次数」，改为逐次精确说明；设置页补充缓存省钱公式与汇总兜底说明。
- 版本号升至 `1.7.0`（Cargo.toml / Cargo.lock / catalog.rs / service.py / 测试断言）；发布物升级为 `TokenLedger-1.7.0-*`，单文件 exe 2.3 MiB。

### Verified

- 52 项测试：51 项一次通过，`test_desktop_portable` 一次临时清理瞬态失败单独重跑 3/3 通过。
- `reconcile_rust.py` 真实数据五应用逐事件一致；`reconcile_server.py` 40/40 一致；独立 SQL 复算缓存省钱误差 0；无头 Chrome 界面验收全部通过；6 项完整性自检通过。

## [1.6.0] - 2026-12-22

### Added

- **26 个未定价模型补全官方 API 标价**：预置价从 17 条增至 43 条。
  - Codex：`gpt-5.6-luna`、`gpt-6.1-sol`、`codex-auto-review`、`gpt-6.2-astra`、`gpt-6-astra`、`gpt-5.6-terra`、`gpt-5.5`、`gpt-6-sol`（按官方 API 标准价 + 统一综合单价公式 `0.97*cache_read + 0.028*input + 0.002*output`）。
  - WorkBuddy：`glm-5.3`、`glm-5.2`、`glm-5.2-x`、`hy4-preview-x`、`hy3-x`、`kimi-k3`、`kimi-k3-1`、`kimi-k2.7`、`kimi-k2.6`、`space-bunny`、`minimax-m3`、`minimax-m3.1-flash`、`minimax-m4`、`deepseek-v4-pro`、`step-5-preview`。
  - Cherry Studio：`amd/deepseek-v4.1-flash-1214-amd`、`qwen4`、`qwen`（无独立公开报价的按官方同系列/同权重 API 价回退，并在 README 表内注明）。
- **旧配置价格快照迁移**：`load_config` 发现 `price_snapshot_date` 早于 `2026-12-22` 时，把默认预置中缺失的条目合并进已有价格表后原子写回；保留用户修改过的价格、自定义条目、币种、汇率与 Codex 锚点。已是新快照后不再合并，用户删除的条目不会被重新补回。

### Changed

- 价格快照日期升为 `2026-12-22`；版本升至 `1.6.0`（Cargo.toml / Cargo.lock / catalog.rs / service.py / 测试断言）。
- README 价格来源、费用口径、FAQ 与核验记录同步至 v1.6.0；单文件与便携发布物升级为 `TokenLedger-1.6.0-*`。

### Verified

- 新增 2 项回归测试（26 个新模型预置价及综合单价公式复算；旧配置迁移保留用户覆盖且只迁移一次），全套 **49 项测试通过**（25.895 秒）。
- Rust 端在临时目录对旧配置副本实测：价格 15 → 43 条、快照升为 2026-12-22、货币/汇率/锚点保留；删除默认条目后重启不补回。

## [1.5.0] - 2026-12-22

### Added

- **Token Ledger 品牌图标**：新的三柱 + 星芒品牌标识，内联 SVG favicon，Windows exe / 托盘图标（`assets/tokenledger.ico`，16–256 px），exe 版本资源信息（ProductName / FileVersion / LegalCopyright）。
- **五个应用统一原创图标**：OpenCode、Codex、WorkBuddy、Cherry Studio、TraeWork CN 各自拥有独立 SVG 图标，不再用首字母色块。
- **更饱满的界面生态**：顶栏品牌标识、六个页签图标、应用筛选器动态图标、导出按钮图标、总览应用构成 / 数据源自检 / 模型应用标签 / 会话 / 设置 / 小组件全部透出应用图标；应用页新增五应用「生态系统条」。
- **GitHub 发布配套**：MIT LICENSE、CHANGELOG、CONTRIBUTING、SECURITY、CODE_OF_CONDUCT、ROADMAP、架构说明、Issue/PR 模板、Dependabot、CI 与 Release 工作流、`.gitignore` / `.gitattributes` / `.editorconfig`。
- **品牌展示资产**：`docs/brand-banner.svg`、`docs/icon-system.svg`、`assets/icons/*.svg`，以及可复现生成脚本 `scripts/generate_brand_assets.py`。

### Changed

- 更新多处文案，使 Codex 说明与 v1.4.2 的 rollout 逐次校准口径保持一致（不再写「本地 threads 表包含自动继承基线」等旧描述）。

### Verified

- Python + Rust 单元 / 夹具对账测试全部通过。
- 真实本机数据五应用对账、Rust ↔ Python 逐事件对账、HTTP 接口与导出对账全部通过。
- 无头 Chrome 全流程界面验收通过（含新图标断言、6/6 链路自检、小组件 430px 与移动端 390px 无横向溢出、资源仅本地、无 JS/console 异常）。
- 单文件 `TokenLedger.exe` 与便携版重新打包，独立运行冒烟测试通过。

## [1.4.2] - 2026-12-22

### Fixed

- **Codex 错算校准**：`threads.tokens_used` 对 fork 线程会继承父线程累计基线，可能使旧口径偏高。改为优先扫描 `~/.codex/sessions` 与同级 `archived_sessions` 的规范 rollout（含 `.jsonl.zst`，排除 `*.repaired*`），按 `response_id` 去重累加真实调用用量；无逐次记录的旧段用最后 `token_count` 兜底。
- 修复缓存缩小 bug：Codex 扫描 `status=ok` 时原子替换该应用事件，不再因旧的 `>=` 防回退条件保留被放大的旧值。

## [1.4.1] - 2026-12-22

### Fixed

- **OpenCode 新版会话漏检**：同时读取旧 `message` 与新版 `session_message`（`assistant` / `compaction`），按消息 ID 去重；支持嵌套 `model/providerID`、无 `total` 的 v2 Token 结构，并计入带用量的压缩摘要调用。

## [1.4.0] - 2026-12-22

### Added

- Windows 原生 Win32 系统托盘与桌面小组件迷你窗（无 Electron / WebView2）。
- `GET /api/overview` 内存缓存（响应头 `X-Ledger-Cache: hit|miss`）。
- 单文件轻量版 `TokenLedger.exe` 与便携打包脚本。
- Codex 官方面板累计 Token 手动锚点对照（纯手动，不联网抓取）。
