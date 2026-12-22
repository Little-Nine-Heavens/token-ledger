# Token 计费管理器 · Local Usage Ledger

[简体中文](README.md) | [English](README.en.md)

![Token Ledger 品牌横幅](docs/brand-banner.svg)

![version](https://img.shields.io/badge/version-1.8.0-1E6049) ![license](https://img.shields.io/badge/license-MIT-2F6B57) ![platform](https://img.shields.io/badge/platform-Windows%2010%2F11-4D5DF0) ![runtime](https://img.shields.io/badge/Rust-single%20exe%202.40%20MiB-E05D44) ![privacy](https://img.shields.io/badge/local--only%20%C2%B7%20zero%20network-1E6049)

一个**本地、只读、零联网**的 AI 工具 Token 用量与费用面板，当前版本 **1.8.0**。内置 **7 个只读适配器**：OpenCode、Codex、WorkBuddy、Cherry Studio、Claude Code、Cline / Roo / Kilo（可统计），以及 TraeWork CN（仅安全锁定探测，不读取加密库、不统计 Token）；Antigravity 因本地私有 RPC 封号风险，明确不接入。**v1.8.0 新增 Claude Code / Cline 双端适配、343 条 LiteLLM 构建期价格快照、带 free 标记模型的计入/排除声明与手动开关，并完成 7 应用图标与前端灰态生态**；v1.7.0 的 Codex 四项精确拆分与缓存省钱账单继续保留。

- **Rust 单进程版已完成并设为默认**：`core-rust\target\release\ledger-core.exe`（**2.41 MiB**，已内置完整页面、品牌图标、价格快照与版本资源）同时承担只读扫描、SQLite 缓存、定价汇总、会话/导出/设置接口、本地 HTTP 服务，以及 **Windows 原生系统托盘**（`serve` / `tray` 两个入口），**无需 Python、无需 Tauri/Electron/WebView2**。
- **单文件轻量版 `TokenLedger.exe`（约 2.40 MiB）**：把界面、图标、扫描、缓存、定价、HTTP 与原生托盘全部打进**一个 exe**，不需要 `web/`、脚本、Python 或安装；exe 带品牌图标与版本信息，双击即启动托盘并弹出桌面小组件，页面缺失时自动使用内嵌版本。发布物位于 `dist\TokenLedger-1.8.0-single\TokenLedger.exe` 与 `dist\TokenLedger-1.8.0-single.zip`。
- **v1.8.0 新增（7 应用生态 + 价格快照分层 + Free 政策）**：
  - **Claude Code 适配器**：递归只读 `~/.claude/projects/**/*.jsonl`（可用 `CLAUDE_CONFIG_DIR` 覆盖），只取 `message.usage` 的四项计数，按 `(sessionId, requestId | message.id)` 去重取较大值，支持子代理/项目 basename，不保存正文。
  - **Cline / Roo Code / Kilo Code 适配器**：自动探测 VS Code `globalStorage` 的 `saoudrizwan.claude-dev` / `rooveterinaryinc.roo-cline` / `kilocode.kilo-code`（可用 `CLINE_STORAGE_DIR` 覆盖），只读 `tasks/*/ui_messages.json` 中 `say="api_req_started"` 的 Token/费用白名单数值，不保存 prompt/completion 正文。
  - **LiteLLM 构建期价格快照**：`scripts/sync_litellm_prices.py` 离线生成精简快照 `core-rust/assets/builtin_prices.json`（343 个模型、快照日期 2026-12-22、源 commit `7f26b199e18f13601e04af7002f476742ad2ae35`，仅 chat/responses、USD/百万 Token，< 80 KiB），两端分层查找：**LiteLLM 快照 < 43 条内置预置 < 用户设置价格**；支持 `-YYYY-MM-DD`、`@日期`、`-latest` 与数字分隔符 `-`/`.` 安全归一化，**绝不剥离 free 后缀**。
- 数据只从本机日志/数据库读取，不抓包、不调用厂商接口、不查询在线余额、不读取任何凭据、不保存提示词与回复正文。
- Rust 单文件本地二进制运行时无网络；Python 服务仅作为回退与对照保留（只用标准库，无需 `pip install`）；页面是单文件本地 HTML，不加载 CDN、字体或外部资源。
- 服务只监听 `127.0.0.1`，默认端口 `3210`，关闭启动窗口即停止。
- 所有估算费用都是**按公开 API 单价快照推算的参考值，不是官方账单**；界面、小组件、设置页均明确标注「API 标价参考（非官方账单）」。Codex 本地检测到 ChatGPT Plus 订阅时，会额外提示订阅制按官方月费与额度计。未定价模型显示为「未定价」，不会当成 0；Free 模型单独声明并带手动开关。

## 为什么不是又一个 ccusage？

同类项目已经很强，我们不做重复的“再包一层命令行”，而是把四个差异做到极致：

| 维度 | 常见同类（ccusage / codeburn / token-monitor 等） | Token Ledger v1.8.0 |
|---|---|---|
| Windows 分发 | Node/Python/Tauri/Electron，体积大或依赖运行时 | **单文件 2.40 MiB Windows GUI exe**，零 Python、零 WebView2、原生托盘 |
| 本地生态覆盖 | 以 Claude Code / Codex 为主，WorkBuddy / Cherry Studio / Cline 系 / TraeWork CN 基本空白 | **7 个只读适配器**：OpenCode + Codex + WorkBuddy + Cherry Studio + Claude Code + Cline / Roo / Kilo；TraeWork CN 安全锁定；Antigravity 明确不碰（封号风险） |
| Codex 精度 | 多按线程表或工具汇总，受 fork 继承基线影响 | **本地 rollout 逐次四项拆分**、response_id 跨文件哈希去重、按真实日期+模型归因、孤儿补采 |
| 价格与 Free 透明度 | 内置价表有限、遇到 `-free` 常直接当 0 或漏掉声明 | **343 条 LiteLLM 构建期快照 + 43 条预置 + 用户覆盖**；Free 模型默认计入并常驻声明、可一键排除（不删缓存），API/窗口界面同步 |
| 费用透明度 | 只给一个估算总额 | **缓存命中率 + 缓存参考省钱 + 未拆分单列 + “不是官方账单”全界面声明**；Python↔Rust 逐事件/接口对账可复现 |
| 隐私 | 可能有遥测/云同步/账号 | 运行时零联网、无账号、无遥测、不读凭据与正文；只读打开源库（`mode=ro` + `query_only` + `busy_timeout=2000`） |

## 快速开始

0. **推荐**：从 [GitHub Releases](https://github.com/Little-Nine-Heavens/token-ledger/releases/latest) 下载单文件版 ZIP，解压到可写目录后双击 TokenLedger.exe。
1. 双击项目根目录的 `启动.cmd`。
2. 启动器默认优先运行 `core-rust\target\release\ledger-core.exe serve`：**单进程 Rust，无需 Python**，完成只读扫描并打开 `http://127.0.0.1:3210/`。如果 Rust 可执行文件不存在，才自动回退到 Python 服务；也可用 `TOKEN_LEDGER_SERVER=python` 强制回退，或用 `TOKEN_LEDGER_SERVER=rust` 强制要求 Rust 版。
3. 首次启动会做一次只读扫描；之后点击右上角「刷新数据」即可刷新。需要自行重新编译时运行 `scripts\build_rust.ps1`（构建时需要访问 crates 镜像；运行时不联网）。
4. 想用小窗口常驻看用量：切到「小组件」标签，点「极简窗口」；也可以直接打开 `http://127.0.0.1:3210/?widget=1`。极简模式只是隐藏顶栏、标签栏和页脚等界面装饰，数据口径不变，不联网；默认不设定时器，只有显式加 `&auto=N`（15–3600 秒，托盘启动的小组件默认 `auto=60`）才每 N 秒请求一次本机 `/api/overview` 做局部刷新，不触发磁盘扫描。
5. **桌面托盘**：双击 `启动-桌面.cmd`（或直接运行 `ledger-core.exe tray`）无黑框启动原生系统托盘并打开小组件迷你窗。托盘右键菜单：打开小组件 / 打开完整面板 / 刷新本地用量（只读后台扫描 + 气泡通知）/ 退出；双击托盘图标打开小组件。
6. **便携版**：从同一 Release 下载并解压 `dist\TokenLedger-1.8.0-win64.zip` 后直接双击 `启动.cmd` 或 `启动-桌面.cmd`，无需 Python、无需安装；`data\` 在首次启动时自动创建在便携目录下。重新打包运行 `powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\package_portable.ps1`。
7. **重新生成单文件轻量版**：运行 `powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\package_single_exe.ps1`，输出 `dist\TokenLedger-1.8.0-single\TokenLedger.exe`、同名 zip 与 `dist\SHA256SUMS-single.txt`。

仅当使用 Python 回退模式时才需要 Python ≥ 3.10。查找顺序：环境变量 `TOKEN_LEDGER_PYTHON` → 常见 Anaconda/Miniconda/Python 安装目录 → `py -3` → `PATH` 中的 `python.exe`（排除 WindowsApps 占位程序）。Python 回退模式同样只用标准库，无需 `pip install`。

### 命令行与环境变量

```powershell
# 默认推荐：Rust 单进程（扫描 + HTTP + 页面接口；无需 Python）
& '.\core-rust\target\release\ledger-core.exe' serve --port 8765 --data-dir .\data --no-browser --no-scan

# v1.4.0 原生系统托盘 + 小组件（默认每 60 秒本机缓存局部刷新）
& '.\core-rust\target\release\ledger-core.exe' tray --port 8765 --data-dir .\data --no-open

# Python 回退模式（接口与数据口径与 Rust 版完全对账）
python server\app.py --port 8765 --data-dir .\data --no-browser --no-scan
```

| 参数 / 环境变量 | 说明 |
|---|---|
| `--port` / `TOKEN_LEDGER_PORT` | 首选端口，默认 `3210`；被占用时自动尝试后续 19 个端口；`0` 表示随机端口 |
| `--data-dir` / `TOKEN_LEDGER_DATA` | 缓存与配置目录，默认 `<项目>\data`（便携版为 exe 同目录 `data`） |
| `--no-browser` / `--no-open` | 启动后不自动打开浏览器/小组件窗口（`tray` 用 `--no-open`，兼容 `--no-browser`） |
| `--no-scan` | 启动时不预扫描，直接使用已有缓存库 |
| `tray` 子命令 | 启动本地服务 + Win32 托盘 + 小组件迷你窗；`tray --no-scan` 不预扫描 |
| `TOKEN_LEDGER_BROWSER` | 可选：指定托盘打开小组件用的 Chromium 内核浏览器 exe（默认按标准路径查找 Edge / Chrome，找不到回退默认浏览器） |
| `TOKEN_LEDGER_SERVER` | 启动器服务器选择：`auto`（默认，有 Rust 版就用）/ `rust` / `python` |
| `TOKEN_LEDGER_PYTHON` | Python 回退模式优先使用的 Python 解释器路径 |
| `TOKEN_LEDGER_RUST_CORE` | 指定 `ledger-core.exe` 路径；Rust 单进程直接作为服务入口，Python 回退模式把它作为扫描核心（失败自动回退 Python 扫描） |
| `TOKEN_LEDGER_SCAN_CORE` | 兼容开关：`auto`（默认）/ `rust` / `python`；设为 `python` 会强制 Python 服务 + Python 扫描 |
| `TOKEN_LEDGER_WEB_INDEX` | 可选：覆盖 `web\index.html` 页面文件路径 |
| `OPENCODE_DB` | 覆盖 OpenCode 数据库路径 |
| `CODEX_STATE_DB` | 覆盖 Codex `state_5.sqlite` 路径 |
| `CODEX_SESSIONS_DIR` | 覆盖 Codex rollout 目录（默认 `~/.codex/sessions`，并同时扫描同级 `archived_sessions`；只读取 `token_usage_record` / `token_count` 的用量数值与 `response_id` 去重，排除 `*.repaired*` 修复副本，不保存正文或凭据） |
| `WORKBUDDY_HOME` | 覆盖 WorkBuddy 根目录（默认 `%USERPROFILE%\.workbuddy`） |
| `CHERRYSTUDIO_DB` | 覆盖 Cherry Studio `cherrystudio.sqlite` 路径 |
| `TRAEWORK_DB` / `TRAEWORK_HOME` | 覆盖 TraeWork CN `database.db` 路径（只用于探测是否存在与文件头，不读内容） |
| `CLAUDE_CONFIG_DIR` | 覆盖 Claude Code 配置目录（默认 `~/.claude`，递归只读其 `projects/**/*.jsonl` 的 `message.usage`） |
| `CLINE_STORAGE_DIR` | 覆盖 Cline 系存储目录（可指向 VS Code `globalStorage`，或直接指向扩展/tasks 目录；自动探测 Cline / Roo Code / Kilo Code） |

## 功能

- **总览**：总 Token、**API 标价参考（非官方账单）**费用卡、订阅套餐提示条（检测到 Codex 订阅方案时显示）、**Free 模型声明横幅**（计入/排除状态、模型数、事件数、Token、记录费用与去设置按钮）、会话数、活跃天数、调用次数、每日趋势堆叠柱状图、应用构成、Token 结构、模型排行（Free 模型带 `FREE` 标签）、**计算与读取链路自检**（6 项 + 7 应用来源 pill，每项带应用图标）、**「单价 × Token = 费用」通俗解释卡**、数据口径与质量说明；hero 指标与数据源自检均带应用/来源图标。配置了 Codex 手动锚点后，计费提示条下方显示「Codex 官网累计对照（手动锚点）」。
- **模型**：跨应用合并同名模型，展示 Token 结构、调用/记录数、费用估算与占比、**已定价均价（每百万 Token）与已定价 Token 占比**，Free 模型标 `FREE`，每个模型用彩色应用图标徽章标出来源应用，支持即时搜索。
- **应用**：顶部 7 应用生态条用图标 + 状态展示 OpenCode / Codex / WorkBuddy / Cherry Studio / TraeWork CN / Claude Code / Cline 系；未安装的 Claude Code / Cline 显示灰态「未安装 · 灰态待检测」。下方 7 张卡片（带 44 px 渐变底应用图标）显示数据源路径、口径说明、只读安全边界与状态；TraeWork CN 明确标为「加密未读取 / 不参与统计」。可一键下钻到该应用的会话（加密未读取应用除外）。
- **会话**：按下钻或筛选后的应用列出会话，应用带图标徽章，显示项目目录名、会话 ID（截断）、主要模型、最近活跃、总 Token、调用数、费用、口径；支持加载更多；关闭 Free 计入时同步排除 Free 会话。
- **小组件**：紧凑卡片式仪表盘，包含总 Token + 迷你趋势、**API 标价参考（非账单）**与覆盖率、Free 计入/排除行、今日用量、会话活跃、应用分布（带 7 应用图标）、模型 Top 4、链路自检、单价小知识；支持「极简窗口」隐藏顶栏/标签栏/页脚，适合小窗或第二屏摆放；也支持 `?widget=1` 直接进入。显式传 `?widget=1&auto=N`（15–3600 秒）时页脚提示「每 N 秒自动刷新（仅本机局部刷新，不触发扫描）」，页面隐藏时暂停；默认无定时器。托盘默认以 `?widget=1&auto=60` 打开迷你窗。
- **设置**：CNY/USD 切换、手工汇率、逐模型五列单价编辑（输入、缓存读取、缓存写入、输出、综合），顶部附「单价和 Token 怎么算成钱？」两个算例；**「计入 Free 模型」开关**与当前范围 Free 统计；价格卡说明内置 LiteLLM 快照条数（343）、43 条内置预置与快照日期/commit；「Codex 官方面板累计 Token（手动锚点）」输入框和实时对照预览，留空即关闭对照，不联网抓取。
- **导出**：CSV（`events` / `daily` / `models` / `sessions`）与 JSON 快照，自动带上当前时间范围和应用筛选；模型导出包含「费用占比%」「已定价Token」「均价USD每百万」。
- **筛选**：全局时间范围（全部 / 90 天 / 30 天 / 7 天 / 今天）与应用筛选，总览、模型、会话、小组件、导出同步生效。

## 品牌与图标体系（v1.5.0）

品牌标识、应用图标与宣传图均由 `scripts/generate_brand_assets.py` 用 Pillow 可复现生成，**不复制任何官方商标**：品牌图标为深绿渐变圆角方块 + 三根递增用量柱（薄荷绿 / 浅绿 / 米白）+ 左上金色四角星芒；七个应用采用统一几何语言做差异化识别，在浅色/深色面板和 44 px 渐变徽章中均有足够对比度。

![Token Ledger 图标体系](docs/icon-system.svg)

| 图标 | 使用位置 | 设计 |
|---|---|---|
| Token Ledger 品牌标 | 顶栏、favicon、桌面/托盘 exe、README 横幅 | 深绿圆角方块 + 递增三柱 + 金色星芒 |
| OpenCode | 筛选器、应用生态条/卡片、总览/模型/会话/小组件/自检应用标签、导出与设置 | 终端窗口与 `>_` 提示符，靛蓝色系 |
| Codex | 同上 | 六边形星芒，石墨黑色系 |
| WorkBuddy | 同上 | 圆角伙伴机器人头像，青绿色系 |
| Cherry Studio | 同上 | 双樱桃与叶片，樱桃红色系 |
| TraeWork CN | 同上（锁定/安全跳过状态同样透出图标） | 立体方块，琥珀橙色系 |
| Claude Code | 同上（未安装时灰态） | 终端窗口 + `>_` 提示符，陶土棕橙色系 |
| Cline / Roo / Kilo | 同上（未安装时灰态） | 对话气泡 + 三行文本，海蓝色系 |
| 全部应用 / 未知应用 | 筛选器复位、未知模型来源 | 四宫格 / 问号圆标 |
| 页签图标 | 总览、模型、应用、会话、小组件、设置 | 原创线性几何图形（当前色继承文字色） |
| 导出图标 | 导出 CSV / JSON 按钮 | 下载箭头 + 托盘 |

资产清单：`assets/tokenledger.ico`（16/24/32/48/64/128/256 px，编译期由 `core-rust/build.rs` 经 winresource 以资源 ID 1 写入两个 exe，并写入 ProductName/FileDescription/CompanyName/LegalCopyright）、`assets/tokenledger-256.png`、`assets/icons/{opencode,codex,workbuddy,cherrystudio,traework,claudecode,cline,unknown}.svg`、页面内 17 个 `<symbol>` 图标 sprite 与内联 SVG favicon、`docs/brand-banner.svg`、`docs/icon-system.svg`。托盘 `tray.rs` 通过 `LoadImageW(hinstance, 1, ...)` 加载内置品牌图标，失败时回退系统默认图标。重新生成品牌图运行 `python scripts\generate_brand_assets.py`（需要 Pillow）；页面图标直接内联在 `web/index.html` 中。

## 已接入应用与统计口径

| 应用 | 只读数据源（默认路径） | 读取内容 | 口径与限制 |
|---|---|---|---|
| OpenCode | `%USERPROFILE%\.local\share\opencode\opencode.db` | 旧版 `message`（assistant）**+** 新版 `session_message`（`type` 为 `assistant` / `compaction`，含 tokens 的记录）与 `session` / `session_v2` 的项目、模型映射；读取 `tokens.*`、`modelID`/嵌套 `model.id`、`providerID`、`cost`、时间 | **逐条精确**。双表按消息 ID 去重（同 ID 优先旧表已入账记录；旧表零用量而新版有用量则由新版补上）；逐条校验 `tokens.total` 与输入/输出/缓存/推理组件之和，新版无 `total` 字段时按组件求和；`total > 0` 的记录入库，零用量/报错无 tokens 消息跳过；零用量会话（从未产生 Token）不生成用量事件、不出现在会话列表。`cost` 作为原始记录费用优先使用。 |
| Codex | `%USERPROFILE%\.codex\state_5.sqlite` + `~\.codex\sessions\**\*.jsonl(.zst)` + 同级 `archived_sessions\` | `threads` 表的 `model`、`cwd`、更新时间；rollout 逐条 `token_usage_record` 的 `response_id`、`usage{input_tokens,cached_input_tokens,cache_write_input_tokens,output_tokens,reasoning_output_tokens,total_tokens}`、`turn_context`/`thread_settings` 的 model、`session_meta` 的 cwd/provider、旧格式 `event_msg/token_count` 的 `total_token_usage`；最新 rollout 尾部 `rate_limits.plan_type`（不解析或保存正文/凭据；排除 `*.repaired*` 修复副本） | **逐次精确（v1.7.0）**。`uncached = max(0, input - cached)`，缓存写单列，`reasoning` 是输出子集不重复加总；`reconcile_total` 差额进 unknown。按 `response_id` SHA1 哈希跨文件去重（重复取较大 total）；同线程多文件合并，修正 fork 继承父线程基线、压缩/续段漏计；不在 `threads` 表的孤儿 rollout 补采；仅当文件确实没有逐次记录时回退最后 `token_count` 汇总（`measurement=aggregate`，计入未拆分兜底）。**按真实调用日期 + 模型归因**，不再按线程最近更新时间；`calls` 为去重后的实际调用数。派生缓存 `data\codex_rollout_index.json` 为 v2 格式，只存哈希/数值/大小/时间戳，不存正文、凭据、完整 cwd 或原始 response_id。检测到 `plan_type=plus` 时标记为订阅制，费用只作 API 标价参考，不是官方账单。 |
| WorkBuddy | `%USERPROFILE%\.workbuddy\projects\**\*.jsonl` | 每行 `message.usage`、模型、会话、时间、项目目录名 | **逐条精确、快照式校验**。按 `(sessionId, providerData.messageId 或 record.id)` 去重并取较大 total；`cache_read` 是 `input` 的子集，拆成「未缓存输入 + 缓存读取 + 缓存写入 + 输出」；`completion_thinking_tokens` 作为输出中的推理子集；不使用 `session_usage.used/size`；`credit/quota` 不当作美元费用。**全部文件未变化时直接复用缓存；只要新增、改写、截断或删除任一文件，就全量重扫当前所有 JSONL 并原子替换本应用事件**，避免文件重写导致旧 `event_key` 残留重复计数。 |
| Cherry Studio | `%APPDATA%\CherryStudio\Data\cherrystudio.sqlite` | 只读 `ai_usage_record` 的**白名单列**：`id/request_id`、`record_kind`、`request_count`、`message_kind`、`message_id`、`provider_id/provider_name`、`model_id/model_name`、`source_type/source_id/source_name`、Token 字段、`cost/cost_currency/cost_source`、`created_at` | **逐条精确**。仅统计 `record_kind IN ('invocation','legacy-aggregate')`；`input_tokens` 为含缓存的输入总量，拆出缓存并截断异常；`reasoning <= output`；`total_tokens <= 0` 或时间无效的行跳过并计数。**不 SELECT** `api_key_*`、`pricing_snapshot`、`cost_breakdown`、消息正文与配置。带原始费用的行优先按原币种折算；其余按单价表估算。 |
| TraeWork CN | `%APPDATA%\TRAE SOLO CN\ModularData\ai-agent\database.db` | **只检查存在性与前 16 字节文件头** | **安全未读取**。检测到加密库时跳过统计。为避免封号与安全风险，不读取进程内存、不提取密钥、不破解数据库、不调用在线接口或登录凭据；因此不统计 Token，状态 `locked`，用量为 0。需要时请查看官方客户端用量页。 |
| Claude Code | `%USERPROFILE%\.claude\projects\**\*.jsonl`（支持 `CLAUDE_CONFIG_DIR`） | 仅 `type=assistant` 且含 `message.usage` 的记录：`input_tokens`、`cache_read_input_tokens`、`cache_creation_input_tokens`、`output_tokens`、`message.model`、`sessionId`/`requestId`/`message.id`、`cwd` basename、`isSidechain` | **逐条精确**。`input_tokens` 直接作为未缓存输入（`cache_*` 单列，不重复相减）；按 `(sessionId, requestId \|\| message.id)` 去重取较大 total；子代理标 `isSidechain`；文件缓存无变化时短路；**不存储 `message.content`**。未安装时 `not_found`，前台灰态显示 0 用量。 |
| Cline / Roo / Kilo | `%APPDATA%\Code\User\globalStorage\saoudrizwan.claude-dev` / `rooveterinaryinc.roo-cline` / `kilocode.kilo-code` 的 `tasks/*/ui_messages.json`（支持 `CLINE_STORAGE_DIR`） | 仅 `say == "api_req_started"` 的 `text` 白名单数值：`tokensIn`、`tokensOut`、`cacheReads`、`cacheWrites`、`cost`、`ts` | **逐条精确 / 记录费用优先**。不读取 prompt/completion 正文；`tokensIn` 作为未缓存输入，`cacheReads` / `cacheWrites` 单列，四项相加为 total；`cost` 支持数字或数字字符串作为原始 USD 费用；模型字段为 `未知模型` 时保留来源标签；未安装时 `not_found`。 |

说明：

- 六个可统计应用的 Token 直接相加得到总量；各应用数据源彼此独立，不重叠。TraeWork CN 锁定不参与统计；未安装的 Claude Code / Cline 以灰态展示且用量为 0。
- WorkBuddy 是追加/改写型活跃本地日志，扫描采用「无变化 → 复用缓存；有变化 → 全量重扫 + 原子替换」策略，虽然变化时耗时略高，但保证不会出现旧会话键残留的双重计数。
- 所有源文件只以只读方式打开；不写回、不装 Hook、不改应用配置。

## 单文件轻量版 `TokenLedger.exe`

| 项目 | 说明 |
|---|---|
| 形态 | 单个 Windows GUI exe（PE 子系统 = Windows GUI，无控制台黑框），**2.40 MiB（2,517,504 字节）**；由同一套 Rust 源码编译（`core-rust/src/bin/TokenLedger.rs` + 库 `lib.rs`），内嵌 zstd 解压支持、完整页面、品牌图标资源（资源 ID 1）、内置价格快照与版本信息（FileVersion `1.8.0`） |
| 使用 | 双击即：只读扫描（首次约数秒）→ 启动本地服务与带品牌图标的 Win32 托盘 → 弹出 Chromium `--app` 小组件迷你窗（`?widget=1&auto=60`） |
| 单实例 | 无参数双击时先探测本机 `3210–3229` 的 `/api/health`；若已有 Token Ledger 在运行，直接唤起其小组件并退出，不重复占端口 |
| 内嵌页面 | `web/index.html`（134,899 字节，含 17 个 SVG symbol、Free 声明横幅与内联 favicon）以 `include_bytes!` 编进两个二进制；磁盘存在页面时优先读磁盘（开发/热替换），缺失时回退内嵌版本并返回 `X-Ledger-Web: embedded`，不再 500 |
| 数据目录 | GUI 版固定放在 exe 同目录 `data\`（可用 `TOKEN_LEDGER_DATA` 覆盖）；移动 exe 时请一起移动 `data\`；删除 `data\` 即清空缓存、设置与锚点 |
| 命令行（可选） | `TokenLedger.exe --port N --no-open --no-scan --data-dir PATH --home PATH`，便于自动化测试；正常使用无需任何参数 |
| 发布物 | `dist\TokenLedger-1.8.0-single\TokenLedger.exe`、`TokenLedger-1.8.0-single\使用说明.txt`、`dist\TokenLedger-1.8.0-single.zip`、`dist\SHA256SUMS-single.txt`；exe SHA256 `FC8773F019593D4FD1ADFC8569CC915345CE3B1D354564315A004C555A7983BB` |

## 费用估算规则

1. **原始记录费用优先**：OpenCode 的 `cost` 字段、Cherry Studio 的 `cost + cost_currency` 存在时优先采用；状态标记为「原始记录」。
   - Cherry Studio 的 USD 原始费用直接按美元计入；CNY 原始费用按当前汇率折算成 USD；其他币种回退单价估算。
   - 旧缓存缺少币种的行按 USD 兼容处理；不同币种不会直接相加。
2. **公开 API 标价估算**：没有原始费用时，按 `USD / 100 万 Token` 的单价快照计算，状态标记为「估算」。
   - 逐条口径按「未缓存输入、缓存读取、缓存写入、输出（含推理）」分别计费；**只要有用量的分项没有单价，整个模型就按「未定价」处理**，避免把缺价当成 0 而低估。
   - 价格分层：**LiteLLM 构建期快照（343 条，chat/responses，USD/百万）< 内置 43 条预置 < 用户配置价格**；后层覆盖前层。快照中带 `long_context_threshold` / `long_context` 的条目目前只保存字段，估算器尚未按 >200k 长上下文自动切换阶梯价，会按基础档单价计算并在设置页说明。
   - 模型名匹配（Python/Rust 同实现）：精确小写 → 去最后一个 `/` 或 `:` 的 provider 前缀（`:free` 不剥）→ 安全归一化候选（去尾部 `-YYYY-MM-DD` / `-YYYYMMDD` / `@YYYYMMDD` / `-latest`，数字间 `-` 与 `.` 双向别名）；**绝不剥离 `-free` / `:free` / `(free)` / `（free）` / `_free` 后缀**。
   - 汇总口径（Codex）只有总量时使用「综合」单价估算。
3. **免费模型与 Free 政策（v1.8.0）**：
   - 带 `free` 标记的模型（边界匹配：`-free`、`:free`、`(free)`、`（free）`、`_free`、独立 `free` 等）默认**计入** Token 与费用统计；无原始记录费用时按 **0 元估算并标为 FREE**，应用记录了费用时**优先保留记录费用**。
   - 总览顶部常驻 Free 声明横幅，模型表/价格表带 `FREE` 标签，总览与设置显示 Free 模型数 / 事件数 / Token / 记录费用。
   - 可在设置页关闭「计入 Free 模型」：关闭后仅从总览、会话、CSV events 导出与 JSON 快照中排除，**不删除本地缓存**；重新开启立即恢复。API 字段 `include_free_models`、`free_policy`、`free_*` 同步变化。
   - 单价填 `0` 或源记录费用明确为 0 也按免费/记录口径处理；留空表示未定价（非 Free 模型不会自动当成 0）。
4. **显示货币**：默认 CNY，汇率默认 `7.2`，可在「设置」里切换 USD 或修改汇率（0.1–100）。
5. **未定价模型**：页面显示「未定价」，费用汇总标注部分覆盖；当前 53 个有用量模型 **全部已定价、0 个未定价**，已定价 Token 覆盖率 **100%**（`cost_unknown_tokens=0`）。
6. **均价与占比**：模型「均价 / 百万」= 该模型费用 ÷ 该模型已定价 Token × 100 万；「费用占比」= 该模型费用 ÷ 全部已计费用。Token 占比和费用占比常常差很多，因为缓存读取折扣与模型单价不同。
7. **重要边界**：估算不包含套餐折扣、订阅额度、赠送额度、高峰时段加价、缓存存储费或税费，不能当作真实账单。

### 为什么 Codex 的「参考费用」与官方额度/账面不一样？
### 一个直观例子

- 例子 1：输入单价 $2 / 百万 Token，用了 100 万普通输入 Token：`100 万 ÷ 100 万 × $2 = $2`，约 ¥14.40。
- 例子 2：同样 100 万 Token，其中 90 万走缓存读（$0.1 / 百万）、10 万普通输入（$2 / 百万）：`0.9 × $0.1 + 0.1 × $2 = $0.29`，约 ¥2.09。
- 结论：Token 一样多，费用可能差近 7 倍；所以看费用要同时看 Token 数和单价，不能只看 Token 排行。

### 价格快照与来源（2026-12-22，v1.8.0）

预置价格只是快照，可能随时过时；请以厂商官方页面为准，并可在面板「设置」中直接改写。v1.8.0 起价格表分三层：**LiteLLM 构建期快照（343 个模型，仅 chat/responses 且价格有限非负，USD/百万 Token，< 80 KiB，源 `BerriAI/litellm:model_prices_and_context_window.json` commit `7f26b199e18f13601e04af7002f476742ad2ae35`）< 内置 43 条预置 < 用户配置**；`long_context` 字段随快照保存但当前不参与阶梯计价。生成脚本 `scripts/sync_litellm_prices.py` 仅在开发期手动运行（支持 `--input` 本地缓存、`--commit`、`--output`、`--max-bytes`），运行时不联网。以下为内置 43 条预置的定价依据页面（检索时间 2026-12-22）：

- **OpenAI / Codex**（`gpt-6.2-astra`、`gpt-6-astra`、`gpt-6.1-sol`、`gpt-6-sol`、`gpt-6-luna`、`gpt-6.1-terra`、`gpt-5.6-luna`、`gpt-5.6-terra`、`gpt-5.5`）：官方 API Standard 标价，核对入口：<https://aicost.tools/llm-cost/openai/>、<https://aiwiki.ai/wiki/llm_api_pricing_comparison>、<https://agentpedia.codes/blog/gpt-6-astra-vs-sol-vs-luna-pricing-usage>；`blended` 是按示例比例 97% 缓存读 / 2.8% 普通输入 / 0.2% 输出折算的估算假设，公式 `0.97 × cache_read + 0.028 × input + 0.002 × output`。
- **Codex Auto-review**：无公开 API 模型价，API key 登录时使用 `gpt-5.6-luna`，按该模型 API 标价回退；ChatGPT 登录自 2026-10-06 起 Auto-review 免费且不占套餐额度，参考 <https://www.turboai.dev/blog/codex-plan-mode-auto-review-guide>、<https://cellcog.ai/blog/codex-auto-review/>。
- **DeepSeek V4.1 / V4 Flash / V4 Pro**：<https://api-docs.deepseek.com/quick_start/pricing/>（标准空闲时段官方价；高峰时段为 2 倍）；AMD 托管的 `deepseek-v4.1-flash-1214-amd` 无独立公开报价，按 DeepSeek 官方 V4.1 Flash 1214 空闲时段价回退。
- **智谱 GLM-5.3 / GLM-5.2 / GLM-5.2-X**：<https://docs.bigmodel.cn/cn/guide/start/pricing>、<https://help.aliyun.com/zh/model-studio/glm-5-3>（官网人民币价按 7.2 折算；`glm-5.2-x` 本地 `requestModelId=glm-5.2`，按同价）。
- **腾讯混元 hy4 / hy3 及 `-x` 变体**：<https://www.tencentcloud.com/jp/document/product/1300/78937>（`hy4-preview-x` 按 `hy4-preview`、`hy3-x` 按 `hy3` 官方价）。
- **小米 MiMo v2.6 Pro**：<https://mimo.mi.com/#/docs/pricing>（人民币价按 7.2 折算）。
- **Kimi K3 / K3.1 Pro / K2.7 / K2.6**：<https://platform.kimi.com/docs/pricing/chat>、<https://www.kimi.ai/zh-hans/resources/kimi-k2-7-code>（官方国际站 USD 标价；`kimi-k3-1` 本地记录为 Kimi-K3，按 K3 计）。
- **MiniMax M3 / M3.1 Flash / M4**：官方国际站 USD 标价；`space-bunny` 经公开资料确认是 MiniMax M3.1 Flash 早期匿名版，按 M3.1 Flash 计：<https://www.skynovel.info/latest-news/minimax-m3-1-flash-space-bunny-tested>、<https://atomicagent.io/blog/minimax-m3-1-flash/>；M4 官方价转述：<https://quality.huanqiu.com/article/4UHv4qSy43H>。
- **阶跃星辰 Step-5-Preview**：<https://platform.stepfun.ai/docs/en/guides/pricing/details>（国际站 USD 标价；未命中输入已含创建缓存）。
- **阿里云千问 Qwen4 / Qwen3.8-27B**：<https://help.aliyun.com/zh/model-studio/qwen4-max>、<https://help.aliyun.com/zh/model-studio/context-cache>、<https://help.aliyun.com/zh/model-studio/explicit-cache-qwen4>、<https://www.alibabacloud.com/help/en/model-studio/model-pricing>（`qwen4` 按旗舰 Qwen4-Max、`qwen` 按 Qwen3.8-27B 官方国际站价回退）。
- 带 `free` 标记的模型按 Free 政策处理：无记录费用按 0 估算并标 `FREE`，有记录费用则保留；可在设置关闭计入。其余 `hy4-preview`、`hy4`、`hy3`、`glm-5.3-flash` 等旧预置保留原口径。

## 仓库结构

```text
token计费管理器/
├─ 启动.cmd                      # 一键启动（调用 scripts\launch.ps1）
├─ 启动-桌面.cmd                 # 隐藏启动原生托盘并打开小组件（调用 scripts\launch_desktop.ps1）
├─ README.md                     # 本文件（简体中文）
├─ README.en.md                  # English README
├─ LICENSE                       # MIT 许可证（Copyright 2026 Token Ledger Contributors）
├─ CHANGELOG.md                  # 版本变更记录（1.8.0 / 1.7.0 / 1.6.0 / 1.5.0 / 1.4.x）
├─ CONTRIBUTING.md               # 贡献指南（只读/零联网/不碰 Antigravity 等红线）
├─ SECURITY.md                   # 安全披露与隐私边界
├─ CODE_OF_CONDUCT.md            # 社区行为准则
├─ ROADMAP.md                    # 公开路线图
├─ PRIVACY_AND_SAFETY.md         # 只读边界、隐私与合规说明
├─ .gitignore / .gitattributes / .editorconfig
├─ .github/
│  ├─ workflows/ci.yml           # Windows：Rust build + unittest + 打包 + artifact（未在 Runner 实跑）
│  ├─ workflows/release.yml      # tag v* 触发：构建/测试/打包 + gh release create（未在 Runner 实跑）
│  ├─ ISSUE_TEMPLATE/{bug_report.yml,feature_request.yml,config.yml}
│  ├─ pull_request_template.md
│  └─ dependabot.yml
├─ assets/                       # v1.5.0 起原创品牌与应用图标
│  ├─ tokenledger.ico            # 16–256 px 多尺寸 ICO（编入两个 exe + 托盘）
│  ├─ brand-banner.svg           # README 品牌横幅（7 应用）
│  ├─ icon-system.svg            # 7 应用 + unknown 图标体系图鉴
│  └─ ARCHITECTURE.md            # 架构说明（含 Mermaid 数据流）
├─ dist/                         # 发布物（保留历史 1.4.0–1.7.0，当前 1.8.0）
│  ├─ TokenLedger-1.8.0-single/  # ← 单文件轻量版：只需 TokenLedger.exe + 使用说明.txt
│  ├─ TokenLedger-1.8.0-single.zip
│  ├─ SHA256SUMS-single.txt      # 当前单文件 exe 与 zip 的 SHA256
│  ├─ TokenLedger-1.8.0-win64/   # 完整便携目录（脚本 + 控制台 exe，不含 data）
│  ├─ TokenLedger-1.8.0-win64.zip
│  └─ SHA256SUMS.txt
├─ core-rust/                    # Rust 单进程版 (ledger-core 1.8.0) + 单文件 GUI
│  ├─ Cargo.toml / Cargo.lock    # lib + 两个 bin；rusqlite/chrono/sha1/tiny_http/zstd/memchr
│  ├─ assets/builtin_prices.json # v1.8.0：343 条 LiteLLM 精简快照（<80 KiB，编译期 include_bytes!）
│  ├─ build.rs                   # v1.5.0 起：winresource 编入 ICO 资源 1、ProductName/FileDescription/版本/版权
│  ├─ .cargo/config.toml         # crates 构建镜像（仅构建期）
│  └─ src/
│     ├─ lib.rs                  # 共享库：CLI/GUI 入口、路径解析、单实例探测
│     ├─ main.rs                 # 控制台 CLI：scan / serve / tray / version
│     ├─ bin/TokenLedger.rs      # 单文件 GUI 入口（windows_subsystem = "windows"）
│     ├─ tray.rs                 # 原生 Win32 托盘、菜单、气泡、退出清理、品牌图标加载
│     ├─ scanner.rs              # 七应用只读扫描与缓存写入
│     ├─ server.rs               # 本地 HTTP（127.0.0.1、Host 校验、CSP、缓存头、内嵌页面回退）
│     ├─ service.rs              # 汇总、筛选、会话、导出、设置、自检、Free 政策、overview 缓存
│     ├─ pricing.rs / catalog.rs # 价格分层（LiteLLM/预置/用户）、归一化、Free 政策、应用元数据
│     ├─ model.rs / db.rs        # 事件模型、SQLite 缓存与完整性审计
│     └─ adapters/               # opencode / codex / workbuddy / cherrystudio / traework / claudecode / cline
├─ scripts/
│  ├─ launch.ps1                 # 默认 Rust 单进程（无需 Python），可回退 Python 服务
│  ├─ launch_desktop.ps1         # 隐藏启动 ledger-core tray
│  ├─ package_portable.ps1       # 生成便携目录、zip 与 SHA256SUMS.txt
│  ├─ package_single_exe.ps1     # 单文件轻量版：生成 TokenLedger-<ver>-single 目录、zip、SHA256
│  ├─ build_rust.ps1             # 一键 release 构建（ledger-core 2.41 MiB + TokenLedger 2.40 MiB）
│  ├─ sync_litellm_prices.py     # v1.8.0：开发期离线生成 builtin_prices.json（仅手动运行）
│  └─ generate_brand_assets.py   # 可复现生成 ICO/PNG、8 个应用 SVG、横幅与图标图鉴（Pillow）
├─ server/                       # Python 回退与对账基线（标准库）
│  ├─ app.py                     # 本地 HTTP 服务（仅 127.0.0.1，校验 Host）
│  ├─ service.py                 # 汇总、筛选、会话、导出、设置、自检、Free 政策
│  ├─ store.py                   # 自有缓存库 SQLite（data\usage.db）
│  ├─ pricing.py                 # 价格快照分层、归一化、Free 政策、币种换算、费用计算
│  └─ adapters/                  # base / opencode / codex / workbuddy / cherrystudio / traework / claudecode / cline
├─ web/
│  └─ index.html                 # 单文件面板（134,899 字节；内联 CSS/JS、17 个 SVG symbol、内联 favicon、无外链）
├─ data/                         # 运行时生成：usage.db、config.json（含手动锚点与 Free 开关）
└─ tests/
   ├─ test_core.py               # 单元/接口/只读/安全/订阅/配置/Free 政策/7 应用适配器/静态页断言
   ├─ test_rust_core.py          # Rust 夹具逐事件回归（含 Claude+Cline 7 应用对账）
   ├─ test_rust_server.py        # Rust 单进程服务 API/导出/设置/Free 开关/刷新/缓存/锚点对账
   ├─ test_desktop_portable.py   # 托盘窗口/退出、便携 exe 路径与启动器、便携打包暂存
   ├─ test_single_exe.py         # 单文件轻量 exe：独立运行/内嵌页面/本地数据/GUI 子系统 + 打包脚本
   ├─ reconcile_live.py          # 实机只读对账 + 6 项自检 + Codex 活跃区间判定
   ├─ reconcile_rust.py          # Rust ↔ Python 7 应用逐事件/状态元数据全量对账（Codex 固定快照）
   ├─ reconcile_server.py        # 真实缓存下 Rust HTTP ↔ Python 40 组接口/CSV 字节对账
```

## HTTP 接口

只监听 `127.0.0.1`，并校验 `Host` 必须是 `127.0.0.1:<port>` 或 `localhost:<port>`，否则返回 403。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/`、`/index.html` | 面板页面（`?widget=1#widget` 直接进极简小组件；`?widget=1&auto=N#widget` 启用 N 秒本机局部刷新，N=15–3600） |
| GET | `/api/health` | 健康检查（版本 1.8.0） |
| GET | `/api/meta` | 配置（含 `codex_official_tokens`、`include_free_models`）、来源信息、定价行（含 `is_free`）、价格快照元数据 `price_snapshot`、Free 政策 `free_policy`、安全说明、费用口径声明（含 `billing`） |
| GET | `/api/overview?range=all|90d|30d|7d|today&app=all|opencode|codex|workbuddy|cherrystudio|traework|claudecode|cline` | 总览数据（含 `free_policy`、summary `free_*` 字段、`integrity` 自检、`billing` 声明、`codex_anchor` 对照与订阅套餐检测）；关闭 Free 计入时同步排除 Free 事件；响应头 `X-Ledger-Cache: miss\|hit` |
| GET | `/api/sessions?range=&app=&limit=&offset=` | 会话列表（分页；关闭 Free 计入时排除 Free 会话） |
| GET | `/api/export?format=csv|json&kind=events|daily|models|sessions&range=&app=` | 导出（JSON 始终为完整快照，config 含 `include_free_models`；CSV events 随 Free 开关过滤） |
| POST | `/api/refresh` | 只读刷新本地日志（WorkBuddy / Claude / Cline 有变化时全量重扫并原子替换）；成功清空 overview 缓存 |
| POST | `/api/settings` | 保存货币、汇率、价格表、`include_free_models`（必须布尔值，否则 400）与可选 `codex_official_tokens` 锚点；成功清空 overview 缓存 |

## 已知限制

- **WorkBuddy 活跃写入**：对账期间 WorkBuddy 仍在追加记录，因此不同时间点的记录数与 Token 会继续增长；核验以某一时刻独立扫描与服务缓存逐条一致为准。
- **OpenCode 新版口径**：同时读取旧 `message` 与新版 `session_message` 并按消息 ID 去重；新版 `session_v2` 汇总列在 4 个新会话上比消息明细多 117,959 Token（0.08%，消息表无对应明细），本工具只采纳可溯源的消息事件，不把无明细差额塞入统计；零用量失败会话（3 次免费额度 429 报错）没有事件，不会出现在会话列表。
- **TraeWork CN 不可统计**：本地库为加密格式，遵守「不读内存、不提取密钥、不解密、不联网」边界，状态固定为 `locked`、用量 0；请以官方客户端用量页为准。
- **Antigravity 完全不碰**：出于封号与合规风险，不读取、不启动、不探测 Antigravity。
- **Cherry Studio / Free 模型**：v1.8.0 起 13 个带 `free` 标记的模型（含 Cherry 的 `deepseek-v4.1-flash(free)`）按 Free 政策默认计入并标 `FREE`；无原始记录费用按 0 估算，源记录已写入真实 USD 费用的（如 `deepseek-v4.1-flash(free)` 的 $11.221849）仍优先保留记录费用；可在设置关闭「计入 Free 模型」后从统计与导出排除（不删缓存）。
- **LiteLLM 快照范围**：构建期快照只收录 `mode=chat/responses` 且四项/综合价格有限非负的条目，并按 provider 优先级去重（共 343 条）；带 `long_context_threshold`/`long_context` 的字段已保存但当前估算器未按长上下文阶梯切换，仍按基础档计算；旧别名若不在快照中会被 43 条预置或用户价格覆盖。
- **未安装的新适配器**：未检测到 Claude Code（`~/.claude/projects`）与 Cline 系（VS Code globalStorage），二者状态为 `not_found`、用量 0，以灰态展示；在装有对应工具的机器上会自动只读扫描，相关夹具测试与 API 对账已覆盖。
- **Free 关闭后的链路自检口径**：关闭 Free 计入时总览、会话、CSV 导出会排除 Free 事件；数据源自检仍展示原始源记录数，Free 排除数量在顶部声明横幅与 summary `free_*` 字段单独说明。
- **缓存与源文件缺失**：若整个应用数据源不存在或返回 `not_found`，保留历史缓存并标注；若 WorkBuddy 文件被改写或删除，则按当前文件全量替换并清理已不存在的旧键。
- **估算不是账单**：未定价模型、套餐内用量、免费额度、高峰价差和缓存存储费都可能导致与厂商账单不同。
- **默认无登录鉴权**：仅适合本机单用户使用，不要把端口反向代理、内网穿透或共享给他人。
- **托盘仅 Windows**：v1.4.0 原生托盘基于 Win32 API，只在 Windows 10/11 验证；macOS/Linux 继续使用 `serve` + 浏览器打开。托盘不写注册表、不设开机自启，需手动运行 `启动-桌面.cmd` 或 `ledger-core.exe tray`。小组件以 Edge/Chrome `--app` 迷你窗显示；两套 Chromium 都找不到时回退系统默认浏览器（普通标签页）。
- **overview 内存缓存**：只在当前进程内有效，重启即清空；容量上限 64 条；依赖 `last_scan` / 事件数 / 配置版本失效，源文件在未刷新前的增量不会自动出现在缓存响应中，需点击「刷新数据」或托盘「刷新本地用量」。
- **便携包与单文件 exe 未签名**：`ledger-core.exe` / `TokenLedger.exe` 为本地自行构建、未做代码签名，首次运行可能触发 SmartScreen 提示；`dist\SHA256SUMS*.txt` 可用于校验压缩包与单文件 exe 的完整性。v1.8.0 仍将原创品牌 ICO 与版本资源编入两个 exe（`shell32.ExtractIconExW` 实测各 1 个图标，FileVersion 为 `1.8.0`），但托盘图标在真实桌面上的目视效果与未签名 exe 的 SmartScreen 表现仍建议发布后人工确认。
- **图标为原创示意标识**：七个应用图标只用于区分本工具读取的本地数据源，不代表任何厂商官方合作、授权或背书；如对外分发，请遵守各应用商标规范，不要将本工具图标用作其他应用的官方标识。
- **GitHub 工作流未在线验证**：`.github/workflows/ci.yml`、`release.yml` 已在本地编写并随首个本地提交纳入版本控制，但尚未在 GitHub Actions Runner 实际运行；首次推送后请先观察 CI 在 Windows Runner 上的托盘/打包步骤，再打 `v*` 标签触发 Release。
- **单文件 GUI 版边界**：`TokenLedger.exe` 是 Windows GUI 子系统程序（没有控制台输出），仅支持 Windows；默认数据目录固定为 exe 同目录 `data\`，若放在 `Program Files` 等不可写目录会报错，请放到可写目录。无参数重复双击会探测 `3210–3229` 并唤起已有实例的小组件；这条“已运行实例唤起”路径未在自动化中模拟（避免测试时弹出浏览器窗口），其余独立运行/内嵌页面/托盘退出/数据落盘均由 `test_single_exe.py` 实测。首次双击默认会做一次只读扫描（数秒），随后才弹出小组件。

## 参与贡献、发布与安全

- 贡献流程与硬性红线（只读本地、零联网、不读凭据/正文、不碰 Antigravity、TraeWork CN 只做 16 字节头探测）见 [`CONTRIBUTING.md`](CONTRIBUTING.md)；本地安全与隐私边界见 [`PRIVACY_AND_SAFETY.md`](PRIVACY_AND_SAFETY.md) 与 [`SECURITY.md`](SECURITY.md)；架构与数据流见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。
- 版本记录见 [`CHANGELOG.md`](CHANGELOG.md)，公开路线见 [`ROADMAP.md`](ROADMAP.md)。GitHub Issue 模板、PR 模板与 Dependabot 已就绪。
## 参考的 GitHub 项目（仅借鉴本地解析口径，独立实现）

- [Javis603/token-monitor](https://github.com/Javis603/token-monitor)
- [getagentseal/codeburn](https://github.com/getagentseal/codeburn)
- [junhoyeo/tokscale](https://github.com/junhoyeo/tokscale)（含 Cherry Studio 本地用量解析参考）
- [CherryHQ/cherry-studio](https://github.com/CherryHQ/cherry-studio)（`ai_usage_record` 字段文档参考）
- [xiufengsun/TokenTracker](https://github.com/xiufengsun/TokenTracker)、[JochenYang/Coding-Usage](https://github.com/JochenYang/Coding-Usage)（TraeWork CN 本地方案只读评估：均需读内存/密钥或在线接口，因此不采用）

未安装或包装上述项目，也未引入它们的账号探测、匿名遥测、Hook、代理或云同步功能。
