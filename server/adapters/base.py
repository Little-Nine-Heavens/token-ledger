from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
import ntpath
import sqlite3
from urllib.parse import quote


APP_META: dict[str, dict[str, Any]] = {
    "opencode": {
        "name": "OpenCode",
        "color": "#0F8A76",
        "soft": "#E1F2EE",
        "measurement": "exact",
        "default_path": "~/.local/share/opencode/opencode.db",
        "tagline": "逐条消息 · 精确口径",
        "notes": [
            "直接读取助手消息里的模型、Token 拆分与原始 cost 字段。",
            "OpenCode 已记录费用的消息优先采用原始值；其余按单价表估算。",
        ],
    },
    "codex": {
        "name": "Codex",
        "color": "#4D5DF0",
        "soft": "#E8EAFE",
        "measurement": "exact",
        "default_path": "~/.codex/state_5.sqlite",
        "tagline": "逐次拆分 · 按日归因",
        "notes": [
            "优先按本地 rollout 逐次调用（response_id 跨文件去重）还原真实用量：输入/缓存读/缓存写/输出四项拆分，按真实调用日期与模型归因；无逐次记录的旧段回退 token_count 汇总，孤儿 rollout 也会补采。",
            "Codex 的 input_tokens 已包含 cached_input_tokens，已扣除避免双算；reasoning_output_tokens 是 output 子集，不重复计入总量。",
            "费用是按公开 API 标价折算的参考值，不是官方账单；订阅套餐（如 Plus）以月费和官方额度为准。",
        ],
    },
    "workbuddy": {
        "name": "WorkBuddy",
        "color": "#DF7A42",
        "soft": "#FBECE3",
        "measurement": "exact",
        "default_path": "~/.workbuddy/projects",
        "tagline": "逐条响应 · 按消息去重",
        "notes": [
            "读取项目 JSONL 中每条响应的 usage，按 sessionId + messageId 去重。",
            "WorkBuddy 的缓存读取包含在 input 中，已从输入拆出，避免重复加总。",
            "上下文占用字段 used/size 不当作累计用量。",
        ],
    },
    "cherrystudio": {
        "name": "Cherry Studio",
        "color": "#D34E6A",
        "soft": "#FBE6EB",
        "measurement": "exact",
        "default_path": "~/AppData/Roaming/CherryStudio/Data/cherrystudio.sqlite",
        "tagline": "逐条调用 · 白名单列只读",
        "notes": [
            "只读 ai_usage_record 白名单列：用量、模型、时间、来源名与费用；不读取 api_key_*、消息正文或配置。",
            "Chat 与 agent-session 调用按 invocation 行统计；历史 legacy-aggregate 汇总行也会计入。",
            "Cherry Studio 已写入 cost 的记录按原币种折算后优先采用；其余按本工具单价表估算。",
        ],
    },
    "traework": {
        "name": "TraeWork CN",
        "color": "#7058D8",
        "soft": "#ECE8FB",
        "measurement": "unavailable",
        "default_path": "~/AppData/Roaming/TRAE SOLO CN/ModularData/ai-agent/database.db",
        "tagline": "加密数据库 · 安全不读取",
        "notes": [
            "检测到本地 database.db 为非明文加密格式（SQLCipher / 私有格式）。",
            "为避免封号与安全风险，不读取进程内存、不提取密钥、不破解数据库，也不调用在线接口或登录凭据。",
            "因此不统计 TraeWork CN 的 Token；需要时请查看官方客户端用量页。",
        ],
    },
    "claudecode": {
        "name": "Claude Code",
        "color": "#B85C38",
        "soft": "#F8EAE2",
        "measurement": "exact",
        "default_path": "~/.claude/projects",
        "tagline": "流式去重 · 四项精确",
        "notes": [
            "只读 ~/.claude/projects 下的 assistant JSONL 记录，仅提取 usage、模型、时间、sessionId 与 cwd 目录名；不读取 content、tool 输入输出或凭据。",
            "Anthropic input_tokens 本身是未缓存输入，与 cache_read / cache_write / output 直接相加，不做减法；按 (sessionId, requestId || message.id) 合并流式更新取较大值。",
            "isSidechain 标记为子代理调用（subagent）；文件无变化复用缓存，有变化全量重扫并原子替换。",
        ],
    },
    "cline": {
        "name": "Cline / Roo / Kilo",
        "color": "#2E7CD6",
        "soft": "#E4EFFC",
        "measurement": "exact",
        "default_path": "~/AppData/Roaming/Code/User/globalStorage",
        "tagline": "任务消息 · 白名单数值",
        "notes": [
            "自动探测 VS Code globalStorage 下 Cline / Roo Code / Kilo Code 的 tasks/*/ui_messages.json（可用 CLINE_STORAGE_DIR 覆盖）。",
            "只解析 say=api_req_started 的 text JSON 白名单数值：tokensIn / tokensOut / cacheReads / cacheWrites / cost 与 ts；不读取提示词、回复、文件内容或凭据。",
            "recorded cost（USD）优先采用；无 cost 时按单价表估算。detail 标注来源扩展 cline / roo-code / kilo-code。",
        ],
    },
}

APP_IDS = ("opencode", "codex", "workbuddy", "cherrystudio", "traework", "claudecode", "cline")


@dataclass
class UsageEvent:
    event_key: str
    app: str
    source: str
    ts: int
    session_id: str
    project: str | None
    model: str
    provider: str | None
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    unknown_tokens: int = 0
    total_tokens: int = 0
    calls: int = 0
    native_cost: float | None = None
    native_cost_currency: str | None = None
    measurement: str = "exact"
    detail: str | None = None

    def to_row(self, now: int) -> dict[str, Any]:
        ts = int(self.ts or 0)
        try:
            event_date = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            ts = 0
            event_date = "1970-01-01"
        return {
            "event_key": self.event_key,
            "app": self.app,
            "source": self.source,
            "ts": ts,
            "event_date": event_date,
            "session_id": self.session_id,
            "project": self.project,
            "model": self.model,
            "provider": self.provider,
            "input_tokens": max(0, int(self.input_tokens or 0)),
            "cache_read_tokens": max(0, int(self.cache_read_tokens or 0)),
            "cache_write_tokens": max(0, int(self.cache_write_tokens or 0)),
            "output_tokens": max(0, int(self.output_tokens or 0)),
            "reasoning_tokens": max(0, int(self.reasoning_tokens or 0)),
            "unknown_tokens": max(0, int(self.unknown_tokens or 0)),
            "total_tokens": max(0, int(self.total_tokens or 0)),
            "calls": max(0, int(self.calls or 0)),
            "native_cost": self.native_cost,
            "native_cost_currency": (str(self.native_cost_currency).upper() if self.native_cost_currency else None),
            "measurement": self.measurement,
            "detail": self.detail,
            "first_seen_at": now,
            "last_seen_at": now,
        }


@dataclass
class AppScanResult:
    app: str
    status: str
    detail: str
    source_path: str
    events: list[UsageEvent] = field(default_factory=list)
    skipped: int = 0
    changed_files: list[dict[str, Any]] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "partial")


def normalize_epoch(value: Any, *, default_ms: bool = False) -> int:
    """把毫秒/秒/ISO 时间统一成 Unix 秒；无法识别时返回 0。"""
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        v = float(value)
        if v <= 0:
            return 0
        if v > 1e15:  # microseconds
            v /= 1_000_000
        elif v > 1e11:  # milliseconds
            v /= 1000
        return int(v)
    s = str(value).strip()
    if not s:
        return 0
    try:
        v = float(s)
        return normalize_epoch(v, default_ms=default_ms)
    except ValueError:
        pass
    try:
        iso = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return int(dt.timestamp())
    except ValueError:
        return 0


def safe_int(value: Any) -> int:
    try:
        if value is None or isinstance(value, bool):
            return 0
        return max(0, int(float(value)))
    except (TypeError, ValueError, OverflowError):
        return 0


def reconcile_total(components_sum: int, source_total: int) -> tuple[int, int]:
    """返回 (total, unknown)。源总量大于已拆组件时，差额放进未知桶。"""
    comp = max(0, int(components_sum or 0))
    src = max(0, int(source_total or 0))
    if src <= 0:
        return comp, 0
    if src >= comp:
        return src, src - comp
    # 个别旧记录组件之和大于 total 时，以组件之和为准，保证拆分条一致。
    return comp, 0


def path_basename(value: Any) -> str | None:
    if not value:
        return None
    s = str(value).strip().rstrip("\\/")
    if not s:
        return None
    base = ntpath.basename(s)
    return base or None


def pretty_path(path: str | Path) -> str:
    p = str(path)
    try:
        home = str(Path.home())
        if p.lower().startswith(home.lower()):
            p = "~" + p[len(home):]
    except Exception:
        pass
    return p


def sqlite_ro(path: str | Path) -> sqlite3.Connection:
    resolved = Path(path).resolve()
    raw = quote(resolved.as_posix(), safe="/:")
    con = sqlite3.connect(f"file:{raw}?mode=ro", uri=True, timeout=2.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON")
    con.execute("PRAGMA busy_timeout = 2000")
    return con


def table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in con.execute(f'PRAGMA table_info("{table}")')}
    except sqlite3.Error:
        return set()