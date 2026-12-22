# 隐私与安全边界 · PRIVACY_AND_SAFETY

版本：1.8.0（Rust 单进程 `ledger-core` 负责扫描、HTTP 服务与 Windows 原生托盘；Python 仅作回退与对账基线；两个 exe 含原创品牌图标资源、内嵌页面与 343 条 LiteLLM 价格快照）

本工具的设计前提：**本地、只读、零联网、不碰账号**。它只回答「本机日志里已经记录了哪些模型和 Token 用量」，不尝试获取账号额度、不模拟客户端、不修改任何被统计的应用。

## 1. 一句话边界

| 项目 | 做法 |
|---|---|
| 数据来源 | 只读本机已落盘的用量记录：OpenCode SQLite（旧 `message` + 新 `session_message` 的 tokens/模型/费用/时间字段）、Codex SQLite（线程表）+ 本地 rollout（仅 `token_usage_record` / `token_count` 用量数值、`response_id` 与套餐字段）、WorkBuddy JSONL、Cherry Studio SQLite 白名单列、Claude Code JSONL（仅 `message.usage` 等用量字段）、Cline/Roo/Kilo `ui_messages.json`（仅 `api_req_started` 白名单数值）；TraeWork CN 仅探测文件存在性与前 16 字节文件头 |
| 网络 | 后端只绑定 `127.0.0.1`；页面无 CDN、无外部字体、无统计脚本、无遥测；Rust 单进程服务与 Python 回退服务运行时不发起任何外网请求；343 条 LiteLLM 价格快照在构建期离线生成并 `include_bytes!` 编入 exe，运行时不联网拉取 |
| 扫描与服务 | 默认由启动器直接运行 `core-rust\target\release\ledger-core.exe serve` 或 `tray`（**2.41 MiB**，已内嵌页面、品牌图标与价格快照）；单文件轻量版 `TokenLedger.exe`（**2.40 MiB**，Windows GUI 子系统）是同一套源码的第二个 bin：同一进程内完成只读扫描、缓存写入、汇总/定价/导出、本地 HTTP 服务与原生 Win32 托盘，无需 Python、不引入 Tauri/Electron/WebView2，也不需要外置 `web\`、脚本或安装。Rust 版缺失或用户强制时回退 Python 服务（可选调用 Rust 扫描核心）。托盘不写注册表、不设开机自启；仅调用 Win32 窗口消息、系统托盘图标（加载 exe 内资源 ID 1 的原创 ICO，失败回退系统默认图标）与气泡通知，打开小组件时启动本机 Edge/Chrome 的 `--app` 迷你窗口。 |
| 页面来源 | 两个 Rust 二进制都把 `web\index.html`（134,899 字节，含 17 个内联 SVG 图标 symbol、Free 声明横幅与内联 SVG favicon，无任何外部资源）通过 `include_bytes!` 编译进 exe：磁盘存在 `web\index.html` 时优先读磁盘，缺失时回退内嵌页面并返回 `X-Ledger-Web: embedded`，不会联网拉取任何资源。 |
| 单文件数据位置 | `TokenLedger.exe` 默认把 `data\` 建在 exe 同目录（可用 `TOKEN_LEDGER_DATA` 覆盖）；不写注册表、不写 `%APPDATA%`，删除同目录 `data\` 即清空缓存、配置与手动锚点。 |
| 内存与缓存 | `/api/overview` 的进程内缓存只保存本工具自己聚合出的统计 JSON（最多 64 条，重启清空），响应头 `X-Ledger-Cache: miss/hit`；不缓存源文件正文或凭据。 |
| 凭据 | 不打开、不读取、不解密 `auth.json`、Cookie、`Credentials`、Local Storage、API Key 或浏览器登录态；Cherry Studio 不查询任何 `api_key_*` 列 |
| 源应用 | 不写回、不加 Hook/插件/代理、不改配置、不注入进程、不调用私有接口或本地 RPC |
| 正文内容 | 不提取、不保存、不展示标题、提示词、回复正文和代码；OpenCode 只将 `data` JSON 解析为 tokens/模型/费用/时间等用量字段，不把 content/summary 等正文写入缓存或接口；Codex rollout 流式逐行读取，仅解析 `token_usage_record` 的 `response_id`/`thread_id`/`usage`、旧格式 `token_count` 的 `total_token_usage` 数值，以及最近文件尾部的 `plan_type` 字段；Cherry Studio 不读取消息表、FTS 或 `pricing_snapshot`；**Claude Code 只读取 `message.usage` / `message.model` / `message.id` 与 `sessionId`/`requestId`/`cwd`/`isSidechain`/`timestamp`，不读取或保存 `message.content`**；**Cline 系只读取 `say=api_req_started` 条目的 `tokensIn`/`tokensOut`/`cacheReads`/`cacheWrites`/`cost`/`ts` 数值，不读取 prompt/completion 正文**（测试夹具用敏感正文诱饵验证缓存与导出零泄漏） |
| 只读加固 | 所有外部 SQLite 源库统一以只读方式打开：Python `file:...?mode=ro` URI + `PRAGMA query_only=ON` + `PRAGMA busy_timeout=2000`，Rust `OpenFlags::SQLITE_OPEN_READ_ONLY` + `PRAGMA query_only=ON; PRAGMA busy_timeout=2000;`（覆盖 OpenCode、Codex、Cherry Studio、WorkBuddy SQLite）；本工具自有 `data\usage.db` 是唯一可写数据库 |
| 在线额度 | 不查询任何厂商余额、订阅剩余量、配额接口 |
| 缓存 | 只把白名单统计字段写入本工具自己的 `data\usage.db`，配置写入 `data\config.json`；`data\codex_rollout_index.json` 只保存 rollout 文件名/大小/时间戳与 `tid/nrec/sum_usage/no_rec_tc` 数值用于增量缓存 |

## 2. 数据流与内存说明

七个应用适配器同时存在于 `server/adapters/`（Python 回退与对账基线）与 `core-rust/src/adapters/`（默认 Rust 单进程适配器），两者以只读方式打开源文件/数据库（TraeWork CN 只读取文件元数据与文件头），写入同一个受控 schema。默认路径下只有 `ledger-core.exe` 一个进程，Python 不会启动。

- **OpenCode**：执行只读 SQL 查询读取 `message` 表中 assistant 消息行。SQLite 返回的行里 `data` 字段包含整段消息 JSON，因此该 JSON 会短暂进入扫描进程内存；适配器只解析 `tokens`、`modelID`、`providerID`、`cost`、时间等白名单字段，**不会把正文、标题或原始 JSON 写入缓存库或导出文件**。
- **Codex**：v1.4.2 起读取 `threads` 表的 id/模型名/时间/工作目录/线程来源等列作为线程清单与回退值，同时只读遍历 `~\.codex\sessions\` 与同级 `archived_sessions\` 下规范 rollout（`rollout-<时间>-<UUID>*.jsonl[.zst]`，排除 `*.repaired*` 修复副本）：逐行流式读取，仅对含 `"token_usage_record"` 的行解析 `payload.thread_id/response_id/usage.total_tokens(+input/output)` 数值，对含 `"token_count"` 的行解析 `payload.info.total_token_usage.total_tokens` 数值，用于按 `response_id` 去重校准线程自身真实用量；不提取、不保存、不展示提示词、回复、代码或工具输出，不读取 `auth.json` 或凭据。另按修改时间取最多 5 个最新明文 rollout 文件末尾 512 KiB，用正则匹配 `plan_type` 套餐值；无权限或不存在时跳过并保持未知，不影响用量统计。缓存仅保存数值摘要（`data\codex_rollout_index.json`）。
- **WorkBuddy**：流式逐行读取 `projects/**/*.jsonl`。含 `message.usage` 的整行会进入内存解析，适配器只取 `usage`、模型、会话/消息 ID、时间、项目目录名；正文和工具内容不落盘、不展示。文件有任何变化时会全量重扫当前 JSONL 并原子替换该应用缓存事件，以清除源文件已不存在的旧键。
- **Cherry Studio**：以只读 URI 打开 `cherrystudio.sqlite` 并设置 `PRAGMA query_only`，只对 `ai_usage_record` 执行白名单列的 `SELECT`（用量、模型、来源、时间、费用、币种）。**不查询** `api_key_id`、`api_key_label`、`api_key_masked`、`api_key_attribution`、`auth_method`、`pricing_snapshot`、`cost_breakdown`、消息正文或 FTS 表；不打开 `Credentials`、`config` 或 `.cherrystudio\config`。SQL 结果中不包含正文与密钥字段。
- **Claude Code**：递归只读 `~/.claude/projects/**/*.jsonl`（或 `CLAUDE_CONFIG_DIR`）。仅处理 `type=="assistant"` 且含 `message.usage` 的记录，提取 `input_tokens`、`cache_read_input_tokens`、`cache_creation_input_tokens`、`output_tokens`、模型、会话/请求 ID、时间戳、`cwd` basename 与 `isSidechain` 标记。**JSON 行整体在扫描时会被读取，但适配器不提取、不写入、不导出 `message.content`（包括正文、工具参数与代码）**，仅保存白名单数值与元数据；文件级缓存无变化时直接复用缓存。
- **Cline / Roo Code / Kilo Code**：自动探测 VS Code `globalStorage` 下三个扩展目录或 `CLINE_STORAGE_DIR`，仅打开 `tasks/*/ui_messages.json`。只解析 `say=="api_req_started"` 条目的 `text`（对象或 JSON 字符串）中白名单数值 `tokensIn`/`tokensOut`/`cacheReads`/`cacheWrites`/`cost` 与时间戳 `ts`，**不读取/保存 prompt、completion、工具输出或文件路径列表**；来源扩展名写入 `provider`/`detail`。
- **TraeWork CN**：仅检查 `database.db` 是否存在、文件大小/修改时间，并读取前 16 字节文件头判断是否为明文 SQLite；**不执行任何 SQL 查询、不读取任何内容行、不读取进程内存、不提取密钥、不尝试解密、不发起网络请求**。检测到加密格式即返回 `locked`，不产生任何用量事件。

换句话说：**除 TraeWork CN 外，解析过程中不可避免会读到包含正文的整行/整条记录，但不会提取、保存、展示或上传其中的标题、提示词和回复正文。** 这是如实说明，不宣称「程序从未接触正文所在的字节」。

### 写入 `data\` 的内容

`data\usage.db` 的 `events` 表只保存：

```text
app, source, ts, event_date, session_id, project, model, provider,
input_tokens, cache_read_tokens, cache_write_tokens, output_tokens,
reasoning_tokens, unknown_tokens, total_tokens, calls,
native_cost, native_cost_currency, measurement, detail, first_seen_at, last_seen_at
```

其中：

- `project` 是项目目录名（basename，例如 `AI自制软件`），不是完整路径；
- `session_id` 是源应用原生的会话/线程/消息 ID，用于去重和会话列表；
- `detail` 是技术标记（如 `assistant_message`、`thread`、`response`）；
- `file_cache` 表保存文件路径、修改时间、大小和事件数以支持增量扫描；
- `app_status` 表保存来源状态与诊断信息（路径、条数、错误信息，不含正文）；
- `data\codex_rollout_index.json` 只保存每个 Codex rollout 文件的路径、大小、mtime_ns 与 `tid/nrec/sum_usage/no_rec_tc` 数值摘要，不含任何对话内容、response_id 列表或凭据；删除后下次刷新自动重建（只读源文件）。

`data\config.json` 只保存显示货币、汇率、单价表，以及可选的 `codex_official_tokens` 手动锚点（用户自行填写的官方面板累计 Token 整数），不含任何凭据。

### 导出文件包含什么

手动导出的 CSV/JSON 会包含上表字段及由价格表算出的估算费用，因此会包含**项目目录名、会话 ID、模型名、时间和 Token 数量**。把导出文件发给别人前请自行评估这些元数据是否敏感。本工具不会自动上传或同步任何导出文件。

## 3. 服务安全设计

- 只监听 `127.0.0.1`，拒绝绑定其他地址；端口被占用时自动尝试后续端口。Rust 单进程版默认绑定 `127.0.0.1:3210` 并逐个尝试后续 19 个端口，请求在独立线程处理，POST 请求体上限 2,000,000 字节。
- 校验 HTTP `Host` 头，必须是 `127.0.0.1:<port>` 或 `localhost:<port>`，否则返回 `403`，降低 DNS 重绑定风险。
- 响应头包含 `Content-Security-Policy`（`default-src 'self'`、`connect-src 'self'`、`object-src 'none'`、`frame-ancestors 'none'`）、`X-Frame-Options: DENY`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`Cache-Control: no-store`。
- 页面为单文件本地 HTML，无任何 `http://` / `https://` 外链；测试会断言这一点。
- 只有两个写操作，都是写本工具自己的 `data\`：`POST /api/refresh`（重新只读扫描）与 `POST /api/settings`（保存货币/汇率/价格表与可选 Codex 手动锚点）。不存在写源应用的接口。两者成功后都会清空 `/api/overview` 内存缓存并递增配置版本。
- 请求日志默认静默；Rust 服务只在内部错误时向启动窗口 stderr 输出简短诊断，不记录请求正文、不写访问日志文件。
- v1.5.0 图标与资源边界：品牌 ICO、应用 SVG、横幅与图鉴均由 `scripts/generate_brand_assets.py`（Pillow）在本地生成，为原创几何设计，不复制任何厂商官方商标；页面图标以隐藏 SVG `<symbol>` 与内联 data-URI favicon 写死在单文件页面内，不新增任何网络请求。品牌 ICO 只在构建期经 `core-rust/build.rs`（winresource 调用 Windows SDK `rc.exe`）编入两个 exe 的资源，写入的元数据仅为 ProductName、FileDescription、CompanyName、LegalCopyright 与版本号；运行期不调用额外程序、不写注册表、不联网，也不会读取或写入被统计应用的图标或程序目录。
- v1.6.0 定价补全边界：新增价格仅是写入本地配置的价格表数字，不联网查询厂商余额、不调用模型接口；对 WorkBuddy / Cherry Studio 的元数据核对仍走既有只读适配器白名单列，不读取对话正文或凭据。旧配置迁移只在本机 `data/config.json` 上补齐缺失预置价并原子写回，保留用户修改过的价格、自定义条目、币种、汇率与手动锚点；不会写回任何源应用。
- v1.4.2 Codex 校准：只读遍历本机 rollout 提取用量数值并按 `response_id` 去重，自动校正 fork 继承基线，不调用网络、不写源目录；派生索引只写本工具 `data\codex_rollout_index.json`。对旧缓存采用「全量替换」确保被高估的线程值能下调，不保留过期大值。
- v1.4.1 OpenCode 兼容：只读连接同一个 `opencode.db`，新增读取 `session_message`（仅 `assistant` / `compaction` 且只取 tokens/模型/费用/时间字段）与 `session_v2`（仅 id/项目/目录/model 映射，不读 title），与旧 `message` 按消息 ID 去重；不调用 OpenCode CLI、不联网、不写源库，不改变任何既有权限与隐私边界。
- v1.4.0 托盘/便携版：`ledger-core.exe tray` 仍是同一个本地服务进程，额外创建一个不可见的 Win32 消息窗口接收托盘菜单命令；不安装服务、不写注册表、不创建开机启动项。`启动-桌面.cmd` / `scripts\launch_desktop.ps1` 只用于隐藏启动该进程；便携包不预置任何 `data\`、账号信息或浏览器配置。小程序窗口只是调用本机 Chromium 浏览器打开 `http://127.0.0.1:<port>/?widget=1&auto=60#widget`，可由用户设置 `TOKEN_LEDGER_BROWSER` 覆盖浏览器路径。
- v1.4.0 小组件自动刷新仅在 URL 显式带 `auto=15..3600` 时启用，每 N 秒只向本机同一个 `/api/overview` 发 GET，不触发磁盘扫描、不联网；页面隐藏时跳过。默认不带 `auto` 时没有定时器。

### 威胁模型与使用限制

- **无登录认证**：假设使用场景是单用户本机。能访问本机该回环端口的其他进程或用户可以直接读取 API。不要通过反向代理、端口转发、内网穿透或虚拟机端口映射把它暴露给局域网/公网。
- **本地浏览器安全**：CSP 与 Host 校验能降低恶意网页跨站读取的风险，但不能替代系统账号安全；公共/共享电脑上使用后请关闭服务。
- **导出文件**：导出为普通文件，不受本工具保护，请自行保管。
- **源日志可信度**：程序把源应用写入的日志当作本地数据解析，不执行其中任何代码；但恶意构造的超大文件可能拖慢扫描，建议只在可信本机使用。
- **依赖面**：Python 回退服务只用标准库（`http.server`、`sqlite3` 等，另用可选 `zstandard` 解析 Codex 压缩 rollout；缺失时跳过压缩文件并计数），无 Node 运行时依赖。Rust 单进程版在构建期使用 crates 镜像（`rusqlite` bundled、`serde_json`、`chrono`、`sha1`、`tiny_http`、`zstd 0.13`、`memchr 2`、`windows-sys 0.59`、`winresource 0.1` 及其传递依赖；Windows 上还需 Windows SDK `rc.exe` 编入图标资源）并静态编译进 `ledger-core.exe`（2.26 MiB）与 `TokenLedger.exe`（2.26 MiB，GUI 子系统）；运行时不需要安装任何额外运行库、`rc.exe` 或 Python，不发起外网连接。
- **单文件版单实例探测**：仅当无参数双击启动时，`TokenLedger.exe` 会对本机 `127.0.0.1` 的 `3210–3229` 端口各发一次 `GET /api/health`（80 ms 连接超时、250 ms 读取超时），只判断响应是否包含 `"app":"token-ledger"`；若找到已有实例则只用浏览器打开其小组件并退出，不读取任何其他本机服务内容、不联网。带命令行参数运行时不执行该探测。
- **费用表述边界**：所有费用均为参考估算；Codex 若检测到订阅套餐，界面与 API 会明确标注「API 标价参考（非官方账单）」，不声称是厂商账单或实际扣费。`codex_official_tokens` 只是用户手动填写的官方面板数字，用于显示口径倍数，不参与任何费用计算，也不是联网读取的结果。

## 4. 明确不做的事

- 不读取 `~/.codex/auth.json`、OpenCode/WorkBuddy/Cherry Studio 的凭据或配置密钥、Cherry Studio 的 `api_key_*`/`Credentials`/`pricing_snapshot`/`cost_breakdown`、浏览器 Cookie/Local Storage/IndexedDB、系统凭据管理器。
- 不读取 TraeWork CN 的数据库内容、进程内存、密钥或 `Local Storage`，不尝试解密其加密数据库。
- 不调用 OpenAI、DeepSeek、智谱、腾讯、Kimi、Google 等任何在线接口，不查询余额、额度、订阅状态。
- 不抓包，不设置系统代理，不注入 DLL/Hook，不模拟客户端 User-Agent。
- 不修改、移动、删除任何源应用文件；不写入源应用目录。
- 不收集使用统计、不上传错误日志、不做更新检查。
- 不预测账号状态，不生成「剩余额度」「封号风险分」等无本地依据的指标。

## 5. Antigravity 合规预案（保持不接入）

用户明确要求考虑封号风险，因此当前版本**完全不读取、不启动、不探测 Antigravity**。如未来用户明确要求接入，只允许：

- 只读 `~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl`；
- 只提取 `PLANNER_RESPONSE` 记录里的 `model`、`input_tokens`、`cache_read_tokens`、`output_tokens`、`created_at` 白名单字段。

仍然禁止：

- 读取或调用 `daemon/hub_*.json`、本地 RPC、私有接口、内部遥测；
- 读取 `app_storage.json`、Local Storage、Network、`conversation_summaries.db`、账号数据库、凭据或设备标识；
- 查询 Google 在线额度、调用 Google API、碰登录态；
- 写 Antigravity 配置、装插件/Hook、启动或控制客户端；
- 把统计结果与账号、设备指纹关联。

若未来 Antigravity 不再把 Token 字段写入 transcript，面板直接标记「本地用量不可用」，不做绕过或探测。

## 6. Cherry Studio 与 TraeWork CN 接入现状

### 6.1 Cherry Studio（已接入，白名单只读）

正式适配器 `server/adapters/cherrystudio.py` 与 `core-rust/src/adapters/cherrystudio.rs` 只允许：

- 以只读方式查询 `ai_usage_record` 的白名单列：`id`、`request_id`、`record_kind`、`request_count`、`message_kind`、`message_id`、`provider_id/provider_name`、`model_id/model_name`、`source_type/source_id/source_name`、`input_tokens`、`output_tokens`、`total_tokens`、`reasoning_tokens`、`cache_read_tokens`、`cache_write_tokens`、`cost`、`cost_currency`、`cost_source`、`created_at`；
- 查询前先确认表白名单列是否存在，缺表/缺列时安全降级为 `unsupported`/`error`，不绕过；
- 只处理 `record_kind IN ('invocation', 'legacy-aggregate')`，`total_tokens <= 0` 或时间无效的行跳过并计数。

明确禁止读取：`api_key_id`、`api_key_label`、`api_key_masked`、`api_key_attribution`、`auth_method`、`pricing_snapshot`、`cost_breakdown`、`message` / `agent_session_message` 的正文与 FTS 表、`provider` 配置、`.cherrystudio/config` 下的 MCP/工具配置与 `Credentials` 目录。测试用带诱饵值的敏感列验证适配器查询结果与导出不包含这些字段。

### 6.2 TraeWork CN（仅安全探测，不统计）

本机 `%APPDATA%\TRAE SOLO CN\ModularData\ai-agent\database.db` 文件头不是 SQLite 魔数，属于非明文加密库（SQLCipher / 私有格式）。参考的 CN 采集方案大多需要读取进程内存、提取密钥、解密数据库或调用在线接口，封号与隐私风险不可接受，因此本工具：

- 只检查文件是否存在、大小、修改时间，并读取前 16 字节文件头；
- 不执行 SQL、不读取内容行、不读取 `Local Storage`、不读取进程内存、不提取密钥、不破解数据库、不联网、不使用登录凭据；
- 服务状态为 `locked`（界面显示「加密未读取」），事件数固定为 0，不参与任何 Token 统计；
- 如果未来检测到明文 SQLite（`unsupported`），在确认表结构前同样不读取内容。

需要查看 TraeWork CN 用量时，请以官方客户端用量页为准。

## 7. 如何验证与彻底清理

验证只读与零外联：

```powershell
python -m unittest discover -s tests -p "test_*.py" -v
```

测试会检查：适配器对源文件的读写哈希不变（含 Rust 夹具）、只读打开（`mode=ro` + `query_only` + `busy_timeout=2000`）、OpenCode 新旧表重叠去重/嵌套模型/压缩摘要用量、Codex rollout 逐次调用去重/fork 基线校准/旧格式 token_count 兜底/`*.repaired*` 排除/派生缓存命中与增量/旧缓存缩小原子替换、**Claude Code 流式去重/子代理/项目 basename/敏感正文诱饵零泄漏/缓存短路/`CLAUDE_CONFIG_DIR`**、**Cline 三扩展探测/白名单数值/cost 字符串/敏感正文诱饵零泄漏/缓存/`CLINE_STORAGE_DIR`**、**Free 模型识别与开关（关闭不删缓存，仅从总览/会话/导出排除）**、**LiteLLM 快照元数据与安全归一化（不剥 free 后缀）**、无外部链接、Host 头防护、POST 大小限制与错误码、Rust 服务 API/CSV 与 Python 基线一致（含 7 应用与 Free 开关）、overview 内存缓存命中与失效、设置校验（含 Codex 锚点与 `include_free_models` 布尔校验）、导出字段、价格校验、去重与增量逻辑、托盘窗口启动/退出、便携 exe 路径与打包内容、**单文件 GUI exe 独立运行（仅复制一个 exe、内嵌页面回退、数据写到 exe 旁、GUI 子系统、WM_CLOSE 退出）与单文件打包脚本**、**页面内联 favicon/17 个 SVG symbol/7 个应用图标/筛选器动态图标/Free 声明横幅与灰态断言**、结算参考口径与订阅声明、**v1.7.0+ 缓存经济账单与 Codex 高精度**（`cache_hit_rate_pct`/`cache_savings_usd` 只由本地事件数值与本地价格表计算，不联网、不新增数据源；Codex 派生缓存 v2 只存 SHA1 哈希、时间戳、模型/项目名、token 数值与大小/时间，不存正文、凭据、完整 cwd 或原始 response_id）。自动化测试共 **61 项全部通过**，`test_desktop_portable` 连续 5 次 3/3 通过。运行期间也可以用资源监视器确认 `ledger-core.exe` / `TokenLedger.exe`（或回退模式的 `python.exe`）没有外网连接。

Rust 构建期需要访问 `.cargo/config.toml` 配置的 crates 镜像（仅构建期）；运行时无需联网。默认启动器优先运行 Rust 单进程版；若希望使用 Python 回退服务，可设置 `TOKEN_LEDGER_SERVER=python`（或 `TOKEN_LEDGER_SCAN_CORE=python`），或删除 `core-rust\target\release\ledger-core.exe` 让启动器自动回退。

彻底清理本工具的数据：

1. 关闭启动窗口、在托盘菜单选择「退出」，或结束 `ledger-core.exe` / 回退模式的 `server\app.py` 进程以停止服务；
2. 删除 `data\` 目录即可清空缓存库、配置（含 Codex 手动锚点）和所有本地统计；单文件版请删除 `TokenLedger.exe` 同目录的 `data\`；
3. 如果手动导出过 CSV/JSON 或使用过 `dist\` 便携版（其目录下的 `data\` 独立保存），请分别删除；
4. 删除整个项目文件夹即可完全移除本工具，不会影响任何被统计应用的原始数据。

## 8. 变更原则

未来任何涉及联网、账号信息或写入源应用的功能，默认不做；如确需增加，必须先明确告知风险、默认关闭并由用户显式确认，不能混入「只读本地统计」的默认路径。