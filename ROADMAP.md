# Roadmap

## 当前已接入（v1.8.0）

- ✅ OpenCode：旧表 + 新版 `session_v2/session_message` 双表合并，逐条精确。
- ✅ Codex：**rollout 逐次四项拆分（未缓存输入/缓存读/缓存写/输出）、SHA1 跨文件去重、按真实日期+模型归因、孤儿补采、旧段汇总兜底**，逐条精确。
- ✅ WorkBuddy：逐条精确，快照式全量重扫防重复。
- ✅ Cherry Studio：白名单列只读，逐条精确 + 原始费用优先。
- ✅ **Claude Code（v1.8.0）**：递归只读 `~/.claude/projects/**/*.jsonl`，只取 `message.usage`，流式去重、子代理/项目名、文件缓存短路、敏感正文诱饵零泄漏。
- ✅ **Cline / Roo Code / Kilo Code（v1.8.0）**：自动探测三扩展 `tasks/*/ui_messages.json`，只读 `api_req_started` Token/费用白名单数值，不存 prompt/completion。
- ✅ TraeWork CN：仅探测加密库存在性与 16 字节头，安全锁定不统计；未安装的 Claude Code / Cline 前台灰态展示。
- ✅ 桌面体验：Rust 单文件 exe（**2.40 MiB**）、原生托盘、小组件极简模式、7 应用图标体系、导出与设置、内嵌单页 UI。
- ✅ 定价覆盖：**343 条 LiteLLM 构建期快照 + 43 条公开 API 预置 + 用户覆盖**（LiteLLM < 预置 < 用户），安全别名归一化。
- ✅ **Free 模型政策（v1.8.0）**：带 free 标记默认计入并常驻声明、标 `FREE`；无记录费用按 0 估算、有记录费用保留；设置页可一键排除（不删缓存），总览/会话/导出/API 同步。
- ✅ 只读加固：所有外部 SQLite 源库 `mode=ro` / `SQLITE_OPEN_READ_ONLY` + `query_only=ON` + `busy_timeout=2000`。

## 后续计划

### 适配器（v1.9.0 候选）

- [ ] Gemini CLI 等国际生态只读适配器评估（仅本地落盘且有稳定 Token 口径时接入）。
- [ ] 继续不接入 Antigravity（私有 RPC 封号风险）；不碰豆包工作内部数据；TraeWork CN 保持只读探测不破解。
- [x] 构建期 LiteLLM 价格快照 + 模型名智能归一化（运行时仍零联网）——v1.8.0 已在 343 条快照实现；长上下文 `long_context` 阶梯计价留待后续。

### 体验

- [ ] 项目维度、角色/模式维度、时间热力图。
- [ ] 手动 CSV/JSON 导入 + 只读 `ledger-core mcp` 接口。
- [x] 英文 README（`README.en.md`，v1.8.0）；30 秒 GIF 录制、winget/Scoop 安装待做。
- [ ] 更灵活的托盘菜单（按应用快速筛选、今日 / 30 天切换）。
- [ ] 小组件更多布局主题与多屏 DPI 适配。
- [ ] 可选的多语言界面（默认简体中文）。

### 明确不做 / 暂缓

- ❌ **Antigravity**：不读取本地缓存、不注入进程、不抓包、不探测在线额度；封号与合规风险优先，暂缓接入。
- ❌ **豆包工作**：Token 用量没有稳定、可验证的本地落盘口径，不通过抓包 / 内存 / 逆向方式获取。
- ❌ **任何需要登录、调用厂商接口、破解加密库或读取凭据的方式**。

> 路线图可能随用户反馈与安全评估调整；欢迎在 Issue 中提出只读、可验证的新数据源建议。
