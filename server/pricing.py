from __future__ import annotations

import copy
import json
import math
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

PRICE_FIELDS = ("input", "cache_read", "cache_write", "output", "blended")
PRICE_FIELD_LABELS = {
    "input": "输入（未缓存）",
    "cache_read": "缓存读取",
    "cache_write": "缓存写入",
    "output": "输出（含推理）",
    "blended": "综合（仅汇总口径）",
}
PRICE_SNAPSHOT_DATE = "2026-12-22"
BUILTIN_PRICES_PATH = Path(__file__).resolve().parents[1] / "core-rust" / "assets" / "builtin_prices.json"

# 带 free 标记的模型（-free / :free / (free) / （free） / _free / 空格分隔），
# 但不会把 freeform、freedom、carefree 等普通单词误判为免费模型。
FREE_MODEL_PATTERN = re.compile(
    r"(?:^|[._:\-\s(（\[【])(?:free)(?:$|[)\]）\s\-】])",
    re.IGNORECASE,
)
FREE_MODEL_POLICY_NOTICE = (
    "带 free 标记的模型（如 -free / :free / (free)）默认计入 Token 与费用统计："
    "无原始记录费用时按 0 元估算并标为 FREE；应用记录了费用时优先保留记录费用。"
    "可在设置中关闭「计入 Free 模型」，关闭后仅从总览、会话与导出中排除，不删除本地缓存。"
)
FREE_ZERO_PRICE: dict[str, float | None] = {
    "input": 0.0,
    "cache_read": 0.0,
    "cache_write": 0.0,
    "output": 0.0,
    "blended": 0.0,
}

# 公开 API 标价快照，单位：USD / 100 万 Token。所有价格都可以在面板的“设置”里改写。
# Codex 只有线程汇总总量，blended 是按本机 rollout 观察到的约 97% 缓存读 / 2.8% 普通输入 /
# 0.2% 输出结构折算的综合单价（估算假设）：0.97*cache_read + 0.028*input + 0.002*output。
DEFAULT_PRICE_PRESETS: dict[str, dict[str, float | None]] = {
    # OpenAI / Codex（官方 API Standard 标价，短上下文 ≤272K）
    "gpt-6.2-sol": {"input": 2.00, "cache_read": 0.10, "cache_write": 2.50, "output": 10.00, "blended": 0.1742},
    "gpt-6.2-astra": {"input": 8.00, "cache_read": 0.40, "cache_write": 10.00, "output": 40.00, "blended": 0.6920},
    "gpt-6.3-astra": {"input": 8.00, "cache_read": 0.40, "cache_write": 10.00, "output": 40.00, "blended": 0.6893},
    "gpt-6-astra": {"input": 10.00, "cache_read": 1.00, "cache_write": 12.50, "output": 50.00, "blended": 1.3500},
    "gpt-6.1-sol": {"input": 2.00, "cache_read": 0.10, "cache_write": 2.50, "output": 10.00, "blended": 0.1730},
    "gpt-6-sol": {"input": 2.00, "cache_read": 0.20, "cache_write": 2.50, "output": 10.00, "blended": 0.2700},
    "gpt-6-luna": {"input": 0.10, "cache_read": 0.01, "cache_write": 0.125, "output": 0.50, "blended": 0.0126},
    "gpt-6.1-terra": {"input": 1.00, "cache_read": 0.05, "cache_write": 1.25, "output": 5.00, "blended": 0.1055},
    "gpt-5.6-luna": {"input": 0.20, "cache_read": 0.02, "cache_write": 0.25, "output": 1.20, "blended": 0.0274},
    "gpt-5.6-terra": {"input": 2.00, "cache_read": 0.20, "cache_write": 2.50, "output": 12.00, "blended": 0.2740},
    "gpt-5.5": {"input": 5.00, "cache_read": 0.50, "cache_write": 5.00, "output": 30.00, "blended": 0.6850},
    # codex-auto-review 无公开 API 单价；官方说明 API key 登录时使用 gpt-5.6-luna，按该模型标价估算。
    # （ChatGPT 账号登录自 2026-10-06 起 Auto-review 免费且不占套餐额度，此处仅作 API 标价参考。）
    "codex-auto-review": {"input": 0.20, "cache_read": 0.02, "cache_write": 0.25, "output": 1.20, "blended": 0.0274},
    # DeepSeek（标准空闲时段官方价；高峰时段为 2 倍，可自行修改）
    "deepseek-v4.1-flash": {"input": 0.15, "cache_read": 0.003, "cache_write": 0.0, "output": 0.60, "blended": None},
    "deepseek-v4-flash": {"input": 0.15, "cache_read": 0.003, "cache_write": 0.0, "output": 0.60, "blended": None},
    "deepseek-v4.1-flash-expires-on-0910": {"input": 0.15, "cache_read": 0.003, "cache_write": 0.0, "output": 0.60, "blended": None},
    "deepseek-v4.1-flash-free": {"input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "output": 0.0, "blended": None},
    "deepseek-v4-pro": {"input": 0.66, "cache_read": 0.022, "cache_write": 0.0, "output": 1.98, "blended": None},
    # AMD 托管的 DeepSeek V4.1 Flash 1214：无独立公开 API 价，按 DeepSeek 官方同权重大盘价（空闲时段）估算
    "amd/deepseek-v4.1-flash-1214-amd": {"input": 0.15, "cache_read": 0.003, "cache_write": 0.0, "output": 0.60, "blended": None},
    # 智谱 GLM（官网人民币价按 7.2 折算）
    "glm-5.3-flash": {"input": 0.1111, "cache_read": 0.0319, "cache_write": 0.0, "output": 0.3889, "blended": None},
    "glm-5.3": {"input": 1.1111, "cache_read": 0.2778, "cache_write": 0.0, "output": 3.8889, "blended": None},
    "glm-5.2": {"input": 1.1111, "cache_read": 0.2778, "cache_write": 0.0, "output": 3.8889, "blended": None},
    # WorkBuddy 的 glm-5.2-x 在本地记录里 requestModelId 明确为 glm-5.2，按同价计
    "glm-5.2-x": {"input": 1.1111, "cache_read": 0.2778, "cache_write": 0.0, "output": 3.8889, "blended": None},
    # 腾讯混元
    "hy4-preview": {"input": 0.834, "cache_read": 0.042, "cache_write": 0.0, "output": 2.501, "blended": None},
    "hy4-preview-x": {"input": 0.834, "cache_read": 0.042, "cache_write": 0.0, "output": 2.501, "blended": None},
    "hy4": {"input": 0.834, "cache_read": 0.042, "cache_write": 0.0, "output": 2.501, "blended": None},
    "hy4-free": {"input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "output": 0.0, "blended": None},
    "hy4-flash-free": {"input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "output": 0.0, "blended": None},
    "hy3": {"input": 0.1389, "cache_read": 0.0347, "cache_write": 0.0, "output": 0.5556, "blended": None},
    "hy3-x": {"input": 0.1389, "cache_read": 0.0347, "cache_write": 0.0, "output": 0.5556, "blended": None},
    # 小米 MiMo（官网人民币价按 7.2 折算）
    "mimo-v2.6-pro": {"input": 0.4167, "cache_read": 0.0035, "cache_write": 0.0, "output": 0.8333, "blended": None},
    "mimo-v2.6-flash-free": {"input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "output": 0.0, "blended": None},
    # Kimi（官方开放平台国际站 USD 标价；kimi-k3-1 的 requestModelName 为 Kimi-K3）
    "kimi-k3.1-pro": {"input": 2.00, "cache_read": 0.20, "cache_write": 2.00, "output": 10.00, "blended": None},
    "kimi-k3": {"input": 3.00, "cache_read": 0.30, "cache_write": 3.00, "output": 15.00, "blended": None},
    "kimi-k3-1": {"input": 3.00, "cache_read": 0.30, "cache_write": 3.00, "output": 15.00, "blended": None},
    "kimi-k2.7": {"input": 0.95, "cache_read": 0.19, "cache_write": 0.0, "output": 4.00, "blended": None},
    "kimi-k2.6": {"input": 0.95, "cache_read": 0.16, "cache_write": 0.0, "output": 4.00, "blended": None},
    # MiniMax（官方国际站 USD 标价；space-bunny 官方确认为 MiniMax M3.1 Flash 早期版本）
    "minimax-m3": {"input": 0.30, "cache_read": 0.06, "cache_write": 0.0, "output": 1.20, "blended": None},
    "minimax-m3.1-flash": {"input": 0.15, "cache_read": 0.015, "cache_write": 0.0, "output": 0.60, "blended": None},
    "space-bunny": {"input": 0.15, "cache_read": 0.015, "cache_write": 0.0, "output": 0.60, "blended": None},
    "minimax-m4": {"input": 0.80, "cache_read": 0.05, "cache_write": 0.0, "output": 3.10, "blended": None},
    # 阶跃星辰（官方国际站 USD 标价；缓存未命中输入已含写入）
    "step-5-preview": {"input": 1.00, "cache_read": 0.10, "cache_write": 0.0, "output": 2.70, "blended": None},
    # 阿里云千问 / 通义（官方国际站 USD 标价；qwen4 按旗舰 Qwen4-Max 估算，qwen 按 Qwen3.8-27B 估算）
    "qwen4": {"input": 1.50, "cache_read": 0.075, "cache_write": 1.875, "output": 4.50, "blended": None},
    "qwen": {"input": 0.50, "cache_read": 0.10, "cache_write": 0.625, "output": 3.00, "blended": None},
}

DEFAULT_CONFIG: dict[str, Any] = {
    "config_version": 1,
    "currency": "CNY",
    "usd_to_cny": 7.2,
    "prices": DEFAULT_PRICE_PRESETS,
    "price_snapshot_date": PRICE_SNAPSHOT_DATE,
    "codex_official_tokens": None,
    "include_free_models": True,
}


def is_free_model(model: Any) -> bool:
    text = str(model or "").strip()
    return bool(text) and bool(FREE_MODEL_PATTERN.search(text))


@lru_cache(maxsize=1)
def _builtin_snapshot() -> dict[str, Any]:
    try:
        raw = json.loads(BUILTIN_PRICES_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        models = raw.get("models")
        if not isinstance(models, dict):
            return {}
        return raw
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {}


@lru_cache(maxsize=1)
def builtin_litellm_prices() -> dict[str, dict[str, float | None]]:
    snapshot = _builtin_snapshot()
    models = snapshot.get("models") if isinstance(snapshot.get("models"), dict) else {}
    out: dict[str, dict[str, float | None]] = {}
    for model, entry in models.items():
        if not isinstance(model, str) or not isinstance(entry, dict):
            continue
        normalized = _normalize_price_entry(entry)
        if normalized is not None:
            out[model.strip().lower()] = normalized
    return out


def builtin_price_meta() -> dict[str, Any]:
    snapshot = _builtin_snapshot()
    return {
        "count": len(builtin_litellm_prices()),
        "snapshot_date": snapshot.get("snapshot_date"),
        "source_commit": snapshot.get("source_commit"),
        "preset_count": len(DEFAULT_PRICE_PRESETS),
    }


def _normalize_price_entry(entry: Any) -> dict[str, float | None] | None:
    if not isinstance(entry, dict):
        return None
    out: dict[str, float | None] = {}
    provided = False
    for field in PRICE_FIELDS:
        value = entry.get(field)
        if value is None or (isinstance(value, str) and value.strip() == ""):
            out[field] = None
            continue
        if isinstance(value, bool):
            raise ValueError(f"单价字段 {field} 不是有效数字")
        try:
            num = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"单价字段 {field} 不是有效数字")
        if not math.isfinite(num) or num < 0 or num > 1_000_000:
            raise ValueError(f"单价字段 {field} 超出允许范围")
        out[field] = num
        provided = True
    if not provided:
        return None
    return out


def normalize_prices(raw: Any) -> dict[str, dict[str, float | None]]:
    if not isinstance(raw, dict):
        raise ValueError("prices 必须是对象")
    out: dict[str, dict[str, float | None]] = {}
    for model, entry in raw.items():
        if not isinstance(model, str):
            continue
        name = model.strip()
        if not name:
            continue
        if len(name) > 200:
            raise ValueError("模型名过长")
        normalized = _normalize_price_entry(entry)
        if normalized is not None:
            out[name] = normalized
    return out


def config_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "config.json"


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def default_config() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_CONFIG)


def load_config(data_dir: str | Path) -> dict[str, Any]:
    path = config_path(data_dir)
    if not path.exists():
        cfg = default_config()
        _write_json_atomic(path, cfg)
        return cfg
    try:
        with path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            raise ValueError("config must be an object")
        cfg = default_config()
        if raw.get("currency") in ("CNY", "USD"):
            cfg["currency"] = raw["currency"]
        fx = raw.get("usd_to_cny")
        if isinstance(fx, (int, float)) and not isinstance(fx, bool) and math.isfinite(fx) and 0 < float(fx) <= 100:
            cfg["usd_to_cny"] = float(fx)
        if "prices" in raw:
            cfg["prices"] = normalize_prices(raw.get("prices") or {})
        anchor = raw.get("codex_official_tokens")
        if isinstance(anchor, int) and not isinstance(anchor, bool) and 1 <= anchor <= 1_000_000_000_000_000:
            cfg["codex_official_tokens"] = anchor
        if isinstance(raw.get("include_free_models"), bool):
            cfg["include_free_models"] = raw["include_free_models"]
        # 价格快照升级迁移：旧配置缺少的新模型预置价自动补齐，保留用户已有/自定义的条目；
        # 迁移后写回当前快照日期，之后用户在设置中删除的行不会被再次自动补回。
        migrated = False
        raw_snapshot = raw.get("price_snapshot_date")
        snapshot_current = isinstance(raw_snapshot, str) and raw_snapshot.strip() >= PRICE_SNAPSHOT_DATE
        if "prices" in raw and not snapshot_current:
            for preset_model, preset_entry in DEFAULT_PRICE_PRESETS.items():
                if preset_model not in cfg["prices"]:
                    cfg["prices"][preset_model] = copy.deepcopy(preset_entry)
            cfg["price_snapshot_date"] = PRICE_SNAPSHOT_DATE
            migrated = True
        if migrated:
            try:
                _write_json_atomic(path, cfg)
            except OSError:
                pass
        return cfg
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return default_config()


def save_config(data_dir: str | Path, payload: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("设置内容格式不正确")
    cfg = copy.deepcopy(current)
    if "currency" in payload:
        if payload["currency"] not in ("CNY", "USD"):
            raise ValueError("显示货币只能是 CNY 或 USD")
        cfg["currency"] = payload["currency"]
    if "usd_to_cny" in payload:
        fx = payload["usd_to_cny"]
        if isinstance(fx, bool):
            raise ValueError("汇率不是有效数字")
        try:
            fx_num = float(fx)
        except (TypeError, ValueError):
            raise ValueError("汇率不是有效数字")
        if not math.isfinite(fx_num) or not (0.1 <= fx_num <= 100):
            raise ValueError("汇率需在 0.1 到 100 之间")
        cfg["usd_to_cny"] = round(fx_num, 4)
    if "prices" in payload:
        cfg["prices"] = normalize_prices(payload.get("prices"))
    if "codex_official_tokens" in payload:
        anchor = payload.get("codex_official_tokens")
        if anchor is None or (isinstance(anchor, str) and anchor.strip() == ""):
            cfg["codex_official_tokens"] = None
        elif isinstance(anchor, bool):
            raise ValueError("Codex 官方 Token 锚点不是有效数字")
        elif isinstance(anchor, int):
            if not (1 <= anchor <= 1_000_000_000_000_000):
                raise ValueError("Codex 官方 Token 锚点需在 1 到 1000000000000000 之间")
            cfg["codex_official_tokens"] = anchor
        elif isinstance(anchor, float):
            if not math.isfinite(anchor) or not anchor.is_integer():
                raise ValueError("Codex 官方 Token 锚点需为整数")
            value = int(anchor)
            if not (1 <= value <= 1_000_000_000_000_000):
                raise ValueError("Codex 官方 Token 锚点需在 1 到 1000000000000000 之间")
            cfg["codex_official_tokens"] = value
        elif isinstance(anchor, str):
            compact = "".join(ch for ch in anchor if not ch.isspace() and ch != ",")
            try:
                value = int(compact)
            except ValueError:
                raise ValueError("Codex 官方 Token 锚点不是有效数字")
            if not (1 <= value <= 1_000_000_000_000_000):
                raise ValueError("Codex 官方 Token 锚点需在 1 到 1000000000000000 之间")
            cfg["codex_official_tokens"] = value
        else:
            raise ValueError("Codex 官方 Token 锚点不是有效数字")
    if "include_free_models" in payload:
        if not isinstance(payload["include_free_models"], bool):
            raise ValueError("include_free_models 必须是布尔值")
        cfg["include_free_models"] = payload["include_free_models"]
    cfg["config_version"] = 1
    cfg["price_snapshot_date"] = PRICE_SNAPSHOT_DATE
    _write_json_atomic(config_path(data_dir), cfg)
    return cfg


def _layer_lookup(prices: dict[str, dict[str, float | None]] | None) -> dict[str, dict[str, float | None]]:
    out: dict[str, dict[str, float | None]] = {}
    for model, entry in (prices or {}).items():
        key = str(model).strip().lower()
        if key and key not in out:
            out[key] = entry
    return out


def build_price_lookup(
    prices: dict[str, dict[str, float | None]],
    include_builtin: bool = True,
) -> dict[str, dict[str, float | None]]:
    """分层合并价格表：LiteLLM 快照 < 43 条手工精校预置 < 用户 config（最高优先级）。"""
    lookup: dict[str, dict[str, float | None]] = {}
    if include_builtin:
        for key, entry in builtin_litellm_prices().items():
            lookup[key] = dict(entry)
        for key, entry in _layer_lookup(DEFAULT_PRICE_PRESETS).items():
            lookup[key] = dict(entry)
    for key, entry in _layer_lookup(prices).items():
        lookup[key] = entry
    return lookup


_PROVIDER_DATE_PATTERNS = (
    re.compile(r"^(.*?)-20\d{2}-\d{2}-\d{2}$"),
    re.compile(r"^(.*?)-20\d{6}$"),
    re.compile(r"^(.*?)[@]20\d{2}-?\d{2}-?\d{2}$"),
    re.compile(r"^(.*?)-latest$"),
)


def _normalized_variants(key: str) -> list[str]:
    """生成安全的模型名归一化候选：只处理日期后缀、-latest、数字间 -/. 别名，绝不剥离 free 标记。"""
    bases: list[str] = []
    seen_bases: set[str] = {key}
    queue = [key]
    while queue:
        current = queue.pop(0)
        bases.append(current)
        for pattern in _PROVIDER_DATE_PATTERNS:
            match = pattern.match(current)
            if not match:
                continue
            stripped = match.group(1).strip()
            if stripped and stripped not in seen_bases:
                seen_bases.add(stripped)
                queue.append(stripped)
    variants: list[str] = []
    seen_variants: set[str] = set()

    def add(value: str) -> None:
        if value and value not in seen_variants:
            seen_variants.add(value)
            variants.append(value)

    for base in bases:
        add(base)
        # 仅转换数字之间的连字符/点，覆盖 claude-3-7-sonnet <-> claude-3.7-sonnet 等安全别名。
        add(re.sub(r"(?<=\d)-(?=\d)", ".", base))
        add(re.sub(r"(?<=\d)\.(?=\d)", "-", base))
    return variants


def _provider_stripped(key: str) -> str | None:
    if "/" in key:
        suffix = key.rsplit("/", 1)[-1].strip()
        if suffix:
            return suffix
    if ":" in key:
        suffix = key.rsplit(":", 1)[-1].strip()
        # 严禁把 ":free" 当作 provider 前缀剥离（否则可能误匹配到付费基础模型）。
        if suffix and suffix != "free":
            return suffix
    return None


def resolve_model_entry(
    model: str, price_lookup: dict[str, dict[str, float | None]]
) -> dict[str, float | None] | None:
    """精确匹配优先；其次安全剥离 provider 前缀并做日期/版本别名归一化。

    例：deepseek-ai/DeepSeek-V4-Flash -> deepseek-v4-flash；
    claude-sonnet-4-5-20250929 -> claude-sonnet-4-5；
    绝不剥离 :free / (free) / -free 等 free 标记，避免把免费模型误按付费价估算。
    """
    key = str(model or "").strip().lower()
    if not key:
        return None
    entry = price_lookup.get(key)
    if entry is not None:
        return entry
    suffix = _provider_stripped(key)
    if suffix:
        entry = price_lookup.get(suffix)
        if entry is not None:
            return entry
    bases = [suffix, key] if suffix else [key]
    for base in bases:
        if not base:
            continue
        for candidate in _normalized_variants(base):
            if candidate == key:
                continue
            entry = price_lookup.get(candidate)
            if entry is not None:
                return entry
    return None


def effective_model_entry(
    model: str, price_lookup: dict[str, dict[str, float | None]]
) -> dict[str, float | None] | None:
    """价格解析：命中价格表则用该价格；带 free 标记但未命中时按 0 元估算（不标未定价）。"""
    entry = resolve_model_entry(model, price_lookup)
    if entry is not None:
        return entry
    if is_free_model(model):
        return dict(FREE_ZERO_PRICE)
    return None


def cost_for_event(
    event: dict[str, Any],
    price_lookup: dict[str, dict[str, float | None]],
    fx_rate: float = 7.2,
) -> tuple[float | None, str]:
    """返回 (USD 费用, 状态)。状态：recorded / estimated / unpriced。

    原始记录费用按 native_cost_currency 折算：USD 直接用，CNY 按 fx_rate 折 USD；
    缺失币种的旧缓存行按 USD（历史仅 OpenCode 写入 USD）；其他币种不冒险混加，回退单价估算。
    """
    native = event.get("native_cost")
    if native is not None:
        try:
            val = float(native)
            currency = str(event.get("native_cost_currency") or "USD").strip().upper()
            if math.isfinite(val) and val >= 0:
                if currency == "USD":
                    return val, "recorded"
                if currency == "CNY" and fx_rate and fx_rate > 0:
                    return val / float(fx_rate), "recorded"
        except (TypeError, ValueError):
            pass

    entry = effective_model_entry(str(event.get("model") or ""), price_lookup)
    if not entry:
        return None, "unpriced"

    total_tokens = int(event.get("total_tokens") or 0)
    unknown = int(event.get("unknown_tokens") or 0)
    blended = entry.get("blended")

    if unknown > 0:
        if blended is not None:
            return total_tokens / 1_000_000 * float(blended), "estimated"
        return None, "unpriced"

    comp_rates = [entry.get("input"), entry.get("cache_read"), entry.get("cache_write"), entry.get("output")]
    if all(rate is None for rate in comp_rates):
        if blended is not None:
            return total_tokens / 1_000_000 * float(blended), "estimated"
        return None, "unpriced"

    cost = 0.0
    weighted = (
        (int(event.get("input_tokens") or 0), entry.get("input")),
        (int(event.get("cache_read_tokens") or 0), entry.get("cache_read")),
        (int(event.get("cache_write_tokens") or 0), entry.get("cache_write")),
        (int(event.get("output_tokens") or 0), entry.get("output")),
    )
    for tokens, rate in weighted:
        if tokens <= 0:
            continue
        if rate is None:
            # 拆分口径下，只要有实际用量的分项没有单价，就按未定价处理，避免低估。
            return None, "unpriced"
        cost += tokens / 1_000_000 * float(rate)
    return cost, "estimated"


def cache_savings_for_event(
    event: dict[str, Any],
    price_lookup: dict[str, dict[str, float | None]],
) -> float:
    """缓存命中相比「全部按未缓存输入全价计费」少花的参考金额（USD）。

    仅对 exact 且无 unknown 差额、且配置了 input 与 cache_read 两个单价的已定价事件生效；
    没有 cache_read 单价或差值非正时返回 0，避免把缺失价格误算成省钱。
    """
    if str(event.get("measurement") or "") != "exact":
        return 0.0
    if int(event.get("unknown_tokens") or 0) > 0:
        return 0.0
    cache_read = int(event.get("cache_read_tokens") or 0)
    if cache_read <= 0:
        return 0.0
    entry = resolve_model_entry(str(event.get("model") or ""), price_lookup)
    if not entry:
        return 0.0
    full = entry.get("input")
    cached = entry.get("cache_read")
    if full is None or cached is None:
        return 0.0
    diff = float(full) - float(cached)
    if diff <= 0:
        return 0.0
    return cache_read / 1_000_000 * diff