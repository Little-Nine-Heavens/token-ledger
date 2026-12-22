pub const VERSION: &str = "1.8.0";

pub const APP_IDS: [&str; 7] = [
    "opencode",
    "codex",
    "workbuddy",
    "cherrystudio",
    "traework",
    "claudecode",
    "cline",
];

#[derive(Clone)]
#[allow(dead_code)]
pub struct AppMeta {
    pub app: &'static str,
    pub name: &'static str,
    pub color: &'static str,
    pub soft: &'static str,
    pub measurement: &'static str,
    pub default_path: &'static str,
    pub tagline: &'static str,
    pub notes: &'static [&'static str],
}

pub fn app_meta(app: &str) -> &'static AppMeta {
    match app {
        "opencode" => &OPENCODE,
        "codex" => &CODEX,
        "workbuddy" => &WORKBUDDY,
        "cherrystudio" => &CHERRYSTUDIO,
        "traework" => &TRAEWORK,
        "claudecode" => &CLAUDECODE,
        "cline" => &CLINE,
        _ => &UNKNOWN,
    }
}

static OPENCODE: AppMeta = AppMeta {
    app: "opencode",
    name: "OpenCode",
    color: "#0F8A76",
    soft: "#E1F2EE",
    measurement: "exact",
    default_path: "~/.local/share/opencode/opencode.db",
    tagline: "逐条消息 · 精确口径",
    notes: &[
        "直接读取助手消息里的模型、Token 拆分与原始 cost 字段。",
        "OpenCode 已记录费用的消息优先采用原始值；其余按单价表估算。",
    ],
};

static CODEX: AppMeta = AppMeta {
    app: "codex",
    name: "Codex",
    color: "#4D5DF0",
    soft: "#E8EAFE",
    measurement: "exact",
    default_path: "~/.codex/state_5.sqlite",
    tagline: "逐次拆分 · 按日归因",
    notes: &[
        "优先按本地 rollout 逐次调用（response_id 跨文件去重）还原真实用量：输入/缓存读/缓存写/输出四项拆分，按真实调用日期与模型归因；无逐次记录的旧段回退 token_count 汇总，孤儿 rollout 也会补采。",
        "Codex 的 input_tokens 已包含 cached_input_tokens，已扣除避免双算；reasoning_output_tokens 是 output 子集，不重复计入总量。",
        "费用是按公开 API 标价折算的参考值，不是官方账单；订阅套餐（如 Plus）以月费和官方额度为准。",
    ],
};

static WORKBUDDY: AppMeta = AppMeta {
    app: "workbuddy",
    name: "WorkBuddy",
    color: "#DF7A42",
    soft: "#FBECE3",
    measurement: "exact",
    default_path: "~/.workbuddy/projects",
    tagline: "逐条响应 · 按消息去重",
    notes: &[
        "读取项目 JSONL 中每条响应的 usage，按 sessionId + messageId 去重。",
        "WorkBuddy 的缓存读取包含在 input 中，已从输入拆出，避免重复加总。",
        "上下文占用字段 used/size 不当作累计用量。",
    ],
};

static CHERRYSTUDIO: AppMeta = AppMeta {
    app: "cherrystudio",
    name: "Cherry Studio",
    color: "#D34E6A",
    soft: "#FBE6EB",
    measurement: "exact",
    default_path: "~/AppData/Roaming/CherryStudio/Data/cherrystudio.sqlite",
    tagline: "逐条调用 · 白名单列只读",
    notes: &[
        "只读 ai_usage_record 白名单列：用量、模型、时间、来源名与费用；不读取 api_key_*、消息正文或配置。",
        "Chat 与 agent-session 调用按 invocation 行统计；历史 legacy-aggregate 汇总行也会计入。",
        "Cherry Studio 已写入 cost 的记录按原币种折算后优先采用；其余按本工具单价表估算。",
    ],
};

static TRAEWORK: AppMeta = AppMeta {
    app: "traework",
    name: "TraeWork CN",
    color: "#7058D8",
    soft: "#ECE8FB",
    measurement: "unavailable",
    default_path: "~/AppData/Roaming/TRAE SOLO CN/ModularData/ai-agent/database.db",
    tagline: "加密数据库 · 安全不读取",
    notes: &[
        "检测到本地 database.db 为非明文加密格式（SQLCipher / 私有格式）。",
        "为避免封号与安全风险，不读取进程内存、不提取密钥、不破解数据库，也不调用在线接口或登录凭据。",
        "因此不统计 TraeWork CN 的 Token；需要时请查看官方客户端用量页。",
    ],
};

static CLAUDECODE: AppMeta = AppMeta {
    app: "claudecode",
    name: "Claude Code",
    color: "#B85C38",
    soft: "#F8EAE2",
    measurement: "exact",
    default_path: "~/.claude/projects",
    tagline: "流式去重 · 四项精确",
    notes: &[
        "只读 ~/.claude/projects 下的 assistant JSONL 记录，仅提取 usage、模型、时间、sessionId 与 cwd 目录名；不读取 content、tool 输入输出或凭据。",
        "Anthropic input_tokens 本身是未缓存输入，与 cache_read / cache_write / output 直接相加，不做减法；按 (sessionId, requestId || message.id) 合并流式更新取较大值。",
        "isSidechain 标记为子代理调用（subagent）；文件无变化复用缓存，有变化全量重扫并原子替换。",
    ],
};

static CLINE: AppMeta = AppMeta {
    app: "cline",
    name: "Cline / Roo / Kilo",
    color: "#2E7CD6",
    soft: "#E4EFFC",
    measurement: "exact",
    default_path: "~/AppData/Roaming/Code/User/globalStorage",
    tagline: "任务消息 · 白名单数值",
    notes: &[
        "自动探测 VS Code globalStorage 下 Cline / Roo Code / Kilo Code 的 tasks/*/ui_messages.json（可用 CLINE_STORAGE_DIR 覆盖）。",
        "只解析 say=api_req_started 的 text JSON 白名单数值：tokensIn / tokensOut / cacheReads / cacheWrites / cost 与 ts；不读取提示词、回复、文件内容或凭据。",
        "recorded cost（USD）优先采用；无 cost 时按单价表估算。detail 标注来源扩展 cline / roo-code / kilo-code。",
    ],
};

static UNKNOWN: AppMeta = AppMeta {
    app: "unknown",
    name: "Unknown",
    color: "#6B7280",
    soft: "#F3F4F6",
    measurement: "unavailable",
    default_path: "",
    tagline: "",
    notes: &[],
};

pub fn mode_label(measurement: &str) -> &'static str {
    match measurement {
        "exact" => "逐条精确",
        "aggregate" => "应用汇总",
        "unavailable" => "安全未读取",
        _ => "未知口径",
    }
}

pub fn cost_status_label(status: &str) -> &'static str {
    match status {
        "recorded" => "已记录",
        "estimated" => "已估算",
        "mixed" => "记录 + 估算",
        "partial" => "部分未定价",
        "unpriced" => "未定价",
        _ => "未知",
    }
}

pub fn pretty_path(path: &str, home: &str) -> String {
    if home.is_empty() {
        return path.to_string();
    }
    let lower_path = path.to_lowercase();
    let lower_home = home.to_lowercase();
    if lower_path.starts_with(&lower_home) {
        format!("~{}", &path[home.len()..])
    } else {
        path.to_string()
    }
}

pub fn expand_tilde(path: &str, home: &str) -> String {
    if path == "~" {
        home.to_string()
    } else if let Some(rest) = path.strip_prefix("~/").or_else(|| path.strip_prefix("~\\")) {
        let sep = std::path::MAIN_SEPARATOR;
        format!("{}{}{}", home.trim_end_matches(['\\', '/']), sep, rest)
    } else {
        path.to_string()
    }
}