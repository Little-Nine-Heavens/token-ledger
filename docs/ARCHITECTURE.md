# 架构与数据流

Token Ledger 的目标是：**用最小资源占用，把本机多个 AI 工具的 Token 用量汇总成可追溯、可验证、可导出的本地账本**，同时不触碰凭据、正文与在线接口。

```mermaid
flowchart LR
    subgraph ReadOnly["只读本地数据源（mode=ro + query_only + busy_timeout=2000）"]
        OC["OpenCode<br/>opencode.db"]
        CX["Codex<br/>state_5.sqlite + rollouts"]
        WB["WorkBuddy<br/>projects/**/*.jsonl"]
        CS["Cherry Studio<br/>cherrystudio.sqlite"]
        CC["Claude Code<br/>projects/**/*.jsonl"]
        CL["Cline / Roo / Kilo<br/>tasks/*/ui_messages.json"]
        TW["TraeWork CN<br/>仅 16 字节头探测"]
    end

    subgraph Core["Rust 单进程核心（默认）"]
        AD["7 适配器<br/>解析 / 去重 / 校准"]
        DB["本地缓存<br/>data/usage.db"]
        PR["定价引擎<br/>LiteLLM 343 → 预置 43 → 用户"]
        FP["Free 政策<br/>默认计入 · 声明 · 可排除"]
        SV["HTTP 服务<br/>127.0.0.1"]
        TR["Win32 托盘<br/>小组件窗口"]
    end

    WEB["单文件页面<br/>web/index.html（内嵌 exe）"]
    USER["用户浏览器 / 桌面小组件"]

    OC --> AD
    CX --> AD
    WB --> AD
    CS --> AD
    CC --> AD
    CL --> AD
    TW -. "locked，不读取内容" .-> AD
    AD --> DB
    DB --> PR
    DB --> FP
    PR --> SV
    FP --> SV
    SV --> WEB
    TR --> USER
    WEB --> USER
```

## 关键设计

1. **单进程 Rust**：同一份 `ledger-core` 代码库编译为 `ledger-core.exe`（控制台 + `serve/tray` 子命令，2.41 MiB）与 `TokenLedger.exe`（Windows GUI 子系统，单文件 2.40 MiB）。不依赖 Python、Node、Electron、WebView2 或 Tauri。
2. **单文件前端**：`web/index.html`（134,899 字节，17 个内联 SVG symbol）内联 CSS / JS / 图标，无外链资源；Rust 用 `include_bytes!` 嵌入，磁盘缺失时使用内嵌版本并返回 `X-Ledger-Web: embedded`。
3. **只读优先**：所有外部 SQLite 源库只读打开（Python `mode=ro` URI，Rust `SQLITE_OPEN_READ_ONLY`）并执行 `PRAGMA query_only=ON` + `PRAGMA busy_timeout=2000`；缓存、设置、Codex 派生索引均写入用户指定的 `data/` 目录。
4. **Python 仅作回退与对照基线**：与 Rust 使用同一套夹具逐事件对账（7 应用 + Free 开关 + 40 组接口/CSV 字节），确保两个实现口径一致。
5. **分层定价与 Free 政策**：构建期离线生成的 LiteLLM 精简快照（343 条，`include_bytes!` 进 exe）< 43 条内置预置 < 用户配置；安全归一化日期/`-latest`/数字分隔符/provider 前缀，但绝不剥离 free 后缀。Free 模型默认计入并常驻声明，无记录费用按 0 估算、有记录费用保留；关闭开关后仅在输出层过滤，不删缓存。
6. **可验证自检**：`/api/overview` 的 `integrity` 字段逐项校验分项和、应用和、模型和、趋势和、总计数与 7 应用来源状态；界面与小组件直接展示 6/6 自检结果。
7. **安全边界**：仅监听 `127.0.0.1`、校验 Host 头、CSP 禁止外部资源、运行时零网络请求；价格标注为「API 标价参考（非官方账单）」。

## 目录结构

```text
token计费管理器/
├─ web/index.html              # 单文件前端（内联 CSS/JS/17 symbol）
├─ core-rust/                  # Rust 默认实现（build.rs 编入 exe 图标与版本资源）
│  ├─ assets/builtin_prices.json  # 343 条 LiteLLM 构建期价格快照
│  └─ src/adapters/            # 七个只读适配器
├─ server/                     # Python 回退实现与对账基线
├─ assets/                     # 品牌 ICO/PNG + 8 个应用/未知 SVG
├─ docs/                       # 截图、横幅、图标图鉴、架构说明、30 秒演示分镜
├─ scripts/                    # 构建、打包、资产生成、LiteLLM 快照同步
├─ tests/                      # 单元测试、对账脚本、无头 UI 验收
└─ dist/                       # 打包输出（不纳入 Git）
```

## 计算口径摘要

- **逐条精确**（OpenCode / Codex 逐次事件 / WorkBuddy / Cherry Studio / Claude Code / Cline 系）：按响应记录拆分 未缓存输入 / 缓存读 / 缓存写 / 输出，逐项乘单价相加；`reasoning` 是输出子集不重复加总。
- **保守汇总**（Codex 旧格式段）：无逐次调用记录时回退 `token_count`。
- **价格解析**：精确小写 → provider 前缀（`:free` 不剥）→ 安全归一化（尾日期、`-latest`、数字分隔符）→ LiteLLM 快照 → 43 条预置 → 用户覆盖。带 `long_context` 字段的条目当前按基础档计算，不做 >200k 阶梯切换。
- **Free 模型**：边界匹配 `free` 标记；无记录费用按 0 估算并标 `FREE`，有记录费用优先保留；可在设置关闭计入（总览/会话/导出过滤，缓存保留）。
- **未定价**：任一有用量分项缺少单价且非 Free 即按「未定价」处理，不按 0 元低估。
- **费用性质**：所有金额是按公开 API 单价快照与手动汇率的参考折算，不是厂商账单；订阅套餐以官方月费与额度为准。

详细口径见根目录 [README.md](../README.md)和 [README.en.md](../README.en.md)。