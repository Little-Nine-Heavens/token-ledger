use crate::model::EventRow;
use serde_json::{json, Map, Value as JsonValue};
use std::collections::BTreeMap;
use std::fs;
use std::path::Path;
use std::sync::OnceLock;

pub const PRICE_FIELDS: [&str; 5] = ["input", "cache_read", "cache_write", "output", "blended"];
pub const PRICE_SNAPSHOT_DATE: &str = "2026-12-22";
pub const FREE_MODEL_POLICY_NOTICE: &str = "带 free 标记的模型（如 -free / :free / (free)）默认计入 Token 与费用统计：无原始记录费用时按 0 元估算并标为 FREE；应用记录了费用时优先保留记录费用。可在设置中关闭「计入 Free 模型」，关闭后仅从总览、会话与导出中排除，不删除本地缓存。";
static BUILTIN_PRICES_BYTES: &[u8] = include_bytes!("../assets/builtin_prices.json");

pub fn price_field_label(key: &str) -> &'static str {
    match key {
        "input" => "输入（未缓存）",
        "cache_read" => "缓存读取",
        "cache_write" => "缓存写入",
        "output" => "输出（含推理）",
        "blended" => "综合（仅汇总口径）",
        _ => "",
    }
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct PriceEntry {
    pub input: Option<f64>,
    pub cache_read: Option<f64>,
    pub cache_write: Option<f64>,
    pub output: Option<f64>,
    pub blended: Option<f64>,
}

impl PriceEntry {
    pub fn get(&self, field: &str) -> Option<f64> {
        match field {
            "input" => self.input,
            "cache_read" => self.cache_read,
            "cache_write" => self.cache_write,
            "output" => self.output,
            "blended" => self.blended,
            _ => None,
        }
    }

    fn set(&mut self, field: &str, value: Option<f64>) {
        match field {
            "input" => self.input = value,
            "cache_read" => self.cache_read = value,
            "cache_write" => self.cache_write = value,
            "output" => self.output = value,
            "blended" => self.blended = value,
            _ => {}
        }
    }

    pub fn to_json(&self) -> JsonValue {
        let mut map = Map::new();
        for field in PRICE_FIELDS {
            map.insert(
                field.to_string(),
                match self.get(field) {
                    Some(v) => json!(v),
                    None => JsonValue::Null,
                },
            );
        }
        JsonValue::Object(map)
    }
}

#[derive(Clone, Debug)]
pub struct Config {
    pub version: i64,
    pub currency: String,
    pub usd_to_cny: f64,
    pub prices: BTreeMap<String, PriceEntry>,
    pub price_snapshot_date: String,
    /// 手动从 Codex 官方面板读取的累计 Token 锚点（仅用于口径对照，不影响本地统计与费用）。
    pub codex_official_tokens: Option<i64>,
    /// Free 模型是否计入总览/会话/导出统计（默认 true；关闭不删本地缓存）。
    pub include_free_models: bool,
}

fn p(input: Option<f64>, cache_read: Option<f64>, cache_write: Option<f64>, output: Option<f64>, blended: Option<f64>) -> PriceEntry {
    PriceEntry {
        input,
        cache_read,
        cache_write,
        output,
        blended,
    }
}

fn f(v: f64) -> Option<f64> {
    Some(v)
}

fn default_price_map() -> BTreeMap<String, PriceEntry> {
    let mut prices = BTreeMap::new();
    // OpenAI / Codex（官方 API Standard 标价；blended 按约 97% 缓存读 + 2.8% 普通输入 + 0.2% 输出折算）
    prices.insert("gpt-6.2-sol".into(), p(f(2.00), f(0.10), f(2.50), f(10.00), f(0.1742)));
    prices.insert("gpt-6.2-astra".into(), p(f(8.00), f(0.40), f(10.00), f(40.00), f(0.6920)));
    prices.insert("gpt-6.3-astra".into(), p(f(8.00), f(0.40), f(10.00), f(40.00), f(0.6893)));
    prices.insert("gpt-6-astra".into(), p(f(10.00), f(1.00), f(12.50), f(50.00), f(1.3500)));
    prices.insert("gpt-6.1-sol".into(), p(f(2.00), f(0.10), f(2.50), f(10.00), f(0.1730)));
    prices.insert("gpt-6-sol".into(), p(f(2.00), f(0.20), f(2.50), f(10.00), f(0.2700)));
    prices.insert("gpt-6-luna".into(), p(f(0.10), f(0.01), f(0.125), f(0.50), f(0.0126)));
    prices.insert("gpt-6.1-terra".into(), p(f(1.00), f(0.05), f(1.25), f(5.00), f(0.1055)));
    prices.insert("gpt-5.6-luna".into(), p(f(0.20), f(0.02), f(0.25), f(1.20), f(0.0274)));
    prices.insert("gpt-5.6-terra".into(), p(f(2.00), f(0.20), f(2.50), f(12.00), f(0.2740)));
    prices.insert("gpt-5.5".into(), p(f(5.00), f(0.50), f(5.00), f(30.00), f(0.6850)));
    // codex-auto-review：API key 登录对应 gpt-5.6-luna，按该模型标价估算
    prices.insert("codex-auto-review".into(), p(f(0.20), f(0.02), f(0.25), f(1.20), f(0.0274)));
    // DeepSeek（标准空闲时段官方价；高峰时段为 2 倍）
    prices.insert("deepseek-v4.1-flash".into(), p(f(0.15), f(0.003), f(0.0), f(0.60), None));
    prices.insert("deepseek-v4-flash".into(), p(f(0.15), f(0.003), f(0.0), f(0.60), None));
    prices.insert("deepseek-v4.1-flash-expires-on-0910".into(), p(f(0.15), f(0.003), f(0.0), f(0.60), None));
    prices.insert("deepseek-v4.1-flash-free".into(), p(f(0.0), f(0.0), f(0.0), f(0.0), None));
    prices.insert("deepseek-v4-pro".into(), p(f(0.66), f(0.022), f(0.0), f(1.98), None));
    // AMD 托管的 DeepSeek V4.1 Flash 1214：按 DeepSeek 官方同权重空闲时段价估算
    prices.insert("amd/deepseek-v4.1-flash-1214-amd".into(), p(f(0.15), f(0.003), f(0.0), f(0.60), None));
    // 智谱 GLM（官网人民币价按 7.2 折算）
    prices.insert("glm-5.3-flash".into(), p(f(0.1111), f(0.0319), f(0.0), f(0.3889), None));
    prices.insert("glm-5.3".into(), p(f(1.1111), f(0.2778), f(0.0), f(3.8889), None));
    prices.insert("glm-5.2".into(), p(f(1.1111), f(0.2778), f(0.0), f(3.8889), None));
    prices.insert("glm-5.2-x".into(), p(f(1.1111), f(0.2778), f(0.0), f(3.8889), None));
    // 腾讯混元
    prices.insert("hy4-preview".into(), p(f(0.834), f(0.042), f(0.0), f(2.501), None));
    prices.insert("hy4-preview-x".into(), p(f(0.834), f(0.042), f(0.0), f(2.501), None));
    prices.insert("hy4".into(), p(f(0.834), f(0.042), f(0.0), f(2.501), None));
    prices.insert("hy4-free".into(), p(f(0.0), f(0.0), f(0.0), f(0.0), None));
    prices.insert("hy4-flash-free".into(), p(f(0.0), f(0.0), f(0.0), f(0.0), None));
    prices.insert("hy3".into(), p(f(0.1389), f(0.0347), f(0.0), f(0.5556), None));
    prices.insert("hy3-x".into(), p(f(0.1389), f(0.0347), f(0.0), f(0.5556), None));
    // 小米 MiMo
    prices.insert("mimo-v2.6-pro".into(), p(f(0.4167), f(0.0035), f(0.0), f(0.8333), None));
    prices.insert("mimo-v2.6-flash-free".into(), p(f(0.0), f(0.0), f(0.0), f(0.0), None));
    // Kimi（官方国际站 USD 标价）
    prices.insert("kimi-k3.1-pro".into(), p(f(2.00), f(0.20), f(2.00), f(10.00), None));
    prices.insert("kimi-k3".into(), p(f(3.00), f(0.30), f(3.00), f(15.00), None));
    prices.insert("kimi-k3-1".into(), p(f(3.00), f(0.30), f(3.00), f(15.00), None));
    prices.insert("kimi-k2.7".into(), p(f(0.95), f(0.19), f(0.0), f(4.00), None));
    prices.insert("kimi-k2.6".into(), p(f(0.95), f(0.16), f(0.0), f(4.00), None));
    // MiniMax（官方国际站 USD 标价；space-bunny = MiniMax M3.1 Flash 早期版本）
    prices.insert("minimax-m3".into(), p(f(0.30), f(0.06), f(0.0), f(1.20), None));
    prices.insert("minimax-m3.1-flash".into(), p(f(0.15), f(0.015), f(0.0), f(0.60), None));
    prices.insert("space-bunny".into(), p(f(0.15), f(0.015), f(0.0), f(0.60), None));
    prices.insert("minimax-m4".into(), p(f(0.80), f(0.05), f(0.0), f(3.10), None));
    // 阶跃星辰
    prices.insert("step-5-preview".into(), p(f(1.00), f(0.10), f(0.0), f(2.70), None));
    // 阿里云千问 / 通义（qwen4 按 Qwen4-Max、qwen 按 Qwen3.8-27B 官方国际站价估算）
    prices.insert("qwen4".into(), p(f(1.50), f(0.075), f(1.875), f(4.50), None));
    prices.insert("qwen".into(), p(f(0.50), f(0.10), f(0.625), f(3.00), None));
    prices
}

pub fn default_config() -> Config {
    Config {
        version: 1,
        currency: "CNY".into(),
        usd_to_cny: 7.2,
        prices: default_price_map(),
        price_snapshot_date: PRICE_SNAPSHOT_DATE.into(),
        codex_official_tokens: None,
        include_free_models: true,
    }
}

/// 与 Python pricing.is_free_model 一致：识别 -free / :free / (free) / （free） / _free / 空格分隔，
/// 不把 freeform、freedom、carefree 等普通单词误判为免费模型。
pub fn is_free_model(model: &str) -> bool {
    let lower = model.trim().to_lowercase();
    let chars: Vec<char> = lower.chars().collect();
    if chars.len() < 4 {
        return false;
    }
    let mut i = 0usize;
    while i + 4 <= chars.len() {
        if chars[i] == 'f' && chars[i + 1] == 'r' && chars[i + 2] == 'e' && chars[i + 3] == 'e' {
            let before_ok = i == 0 || is_free_before_sep(chars[i - 1]);
            let after_ok = i + 4 == chars.len() || is_free_after_sep(chars[i + 4]);
            if before_ok && after_ok {
                return true;
            }
        }
        i += 1;
    }
    false
}

fn is_free_before_sep(c: char) -> bool {
    matches!(c, '.' | '_' | ':' | '-' | '(' | '（' | '[' | '【') || c.is_whitespace()
}

fn is_free_after_sep(c: char) -> bool {
    matches!(c, ')' | '）' | ']' | '】' | '-') || c.is_whitespace()
}

fn free_zero_price() -> PriceEntry {
    p(Some(0.0), Some(0.0), Some(0.0), Some(0.0), Some(0.0))
}

pub fn builtin_price_meta() -> JsonValue {
    let parsed = serde_json::from_slice::<JsonValue>(BUILTIN_PRICES_BYTES).ok();
    let snapshot_date = parsed
        .as_ref()
        .and_then(|v| v.get("snapshot_date"))
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let source_commit = parsed
        .as_ref()
        .and_then(|v| v.get("source_commit"))
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let count = parsed
        .as_ref()
        .and_then(|v| v.get("models"))
        .and_then(|v| v.as_object())
        .map(|m| m.len())
        .unwrap_or(0);
    json!({
        "count": count,
        "snapshot_date": snapshot_date,
        "source_commit": source_commit,
        "preset_count": default_price_map().len(),
    })
}

fn builtin_prices_map() -> BTreeMap<String, PriceEntry> {
    static CACHE: OnceLock<BTreeMap<String, PriceEntry>> = OnceLock::new();
    CACHE
        .get_or_init(|| {
            let mut out = BTreeMap::new();
            let Ok(root) = serde_json::from_slice::<JsonValue>(BUILTIN_PRICES_BYTES) else {
                return out;
            };
            let Some(models) = root.get("models").and_then(|v| v.as_object()) else {
                return out;
            };
            for (model, entry) in models {
                let key = model.trim().to_lowercase();
                if key.is_empty() {
                    continue;
                }
                if let Ok(Some(parsed)) = normalize_price_entry(entry) {
                    out.insert(key, parsed);
                }
            }
            out
        })
        .clone()
}

fn parse_price_number(field: &str, value: &JsonValue) -> Result<Option<f64>, String> {
    match value {
        JsonValue::Null => Ok(None),
        JsonValue::String(s) if s.trim().is_empty() => Ok(None),
        JsonValue::Bool(_) => Err(format!("单价字段 {} 不是有效数字", field)),
        JsonValue::Number(n) => {
            let num = n.as_f64().unwrap_or(f64::NAN);
            if !num.is_finite() || num < 0.0 || num > 1_000_000.0 {
                return Err(format!("单价字段 {} 超出允许范围", field));
            }
            Ok(Some(num))
        }
        JsonValue::String(s) => {
            let num = s.trim().parse::<f64>().map_err(|_| format!("单价字段 {} 不是有效数字", field))?;
            if !num.is_finite() || num < 0.0 || num > 1_000_000.0 {
                return Err(format!("单价字段 {} 超出允许范围", field));
            }
            Ok(Some(num))
        }
        _ => Err(format!("单价字段 {} 不是有效数字", field)),
    }
}

fn normalize_price_entry(entry: &JsonValue) -> Result<Option<PriceEntry>, String> {
    let Some(obj) = entry.as_object() else {
        return Ok(None);
    };
    let mut out = PriceEntry::default();
    let mut provided = false;
    for field in PRICE_FIELDS {
        let value = obj.get(field).unwrap_or(&JsonValue::Null);
        let parsed = parse_price_number(field, value)?;
        if parsed.is_some() {
            provided = true;
        }
        out.set(field, parsed);
    }
    if !provided {
        return Ok(None);
    }
    Ok(Some(out))
}

pub fn normalize_prices(raw: &JsonValue) -> Result<BTreeMap<String, PriceEntry>, String> {
    let Some(obj) = raw.as_object() else {
        return Err("prices 必须是对象".into());
    };
    let mut out = BTreeMap::new();
    for (model, entry) in obj {
        let name = model.trim();
        if name.is_empty() {
            continue;
        }
        if name.chars().count() > 200 {
            return Err("模型名过长".into());
        }
        if let Some(normalized) = normalize_price_entry(entry)? {
            out.insert(name.to_string(), normalized);
        }
    }
    Ok(out)
}

pub fn prices_to_json(prices: &BTreeMap<String, PriceEntry>) -> JsonValue {
    let mut map = Map::new();
    for (name, entry) in prices {
        map.insert(name.clone(), entry.to_json());
    }
    JsonValue::Object(map)
}

pub fn config_to_json(cfg: &Config) -> JsonValue {
    json!({
        "config_version": cfg.version,
        "currency": cfg.currency,
        "usd_to_cny": cfg.usd_to_cny,
        "prices": prices_to_json(&cfg.prices),
        "price_snapshot_date": cfg.price_snapshot_date,
        "codex_official_tokens": cfg.codex_official_tokens,
        "include_free_models": cfg.include_free_models,
    })
}

pub fn config_public_json(cfg: &Config) -> JsonValue {
    json!({
        "currency": cfg.currency,
        "usd_to_cny": cfg.usd_to_cny,
        "prices": prices_to_json(&cfg.prices),
        "price_snapshot_date": cfg.price_snapshot_date,
        "codex_official_tokens": cfg.codex_official_tokens,
        "include_free_models": cfg.include_free_models,
    })
}

fn write_json_atomic(path: &Path, payload: &JsonValue) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("创建数据目录失败：{}", e))?;
    }
    let mut tmp = path.as_os_str().to_os_string();
    tmp.push(".tmp");
    let tmp_path = std::path::PathBuf::from(tmp);
    let text = serde_json::to_string_pretty(payload).map_err(|e| e.to_string())? + "\n";
    fs::write(&tmp_path, text.as_bytes()).map_err(|e| format!("写入配置失败：{}", e))?;
    if fs::rename(&tmp_path, path).is_err() {
        // Windows 某些情况下目标存在时 rename 失败，删除后重试（仍写本工具自己的 data 目录）。
        let _ = fs::remove_file(path);
        fs::rename(&tmp_path, path).map_err(|e| format!("替换配置失败：{}", e))?;
    }
    Ok(())
}

pub fn load_config(data_dir: &Path) -> Config {
    let path = data_dir.join("config.json");
    if !path.exists() {
        let cfg = default_config();
        let _ = write_json_atomic(&path, &config_to_json(&cfg));
        return cfg;
    }
    let parsed = fs::read_to_string(&path)
        .ok()
        .and_then(|text| serde_json::from_str::<JsonValue>(&text).ok());
    let Some(raw) = parsed else {
        return default_config();
    };
    let Some(obj) = raw.as_object() else {
        return default_config();
    };
    let mut cfg = default_config();
    if let Some(JsonValue::String(currency)) = obj.get("currency") {
        if currency == "CNY" || currency == "USD" {
            cfg.currency = currency.clone();
        }
    }
    if let Some(fx) = obj.get("usd_to_cny") {
        if let Some(num) = fx.as_f64() {
            if fx.is_number() && num.is_finite() && num > 0.0 && num <= 100.0 {
                cfg.usd_to_cny = num;
            }
        }
    }
    let has_prices = obj.get("prices").is_some();
    if let Some(prices_val) = obj.get("prices") {
        let normalized_input = match prices_val {
            JsonValue::Null => json!({}),
            JsonValue::Object(m) if m.is_empty() => json!({}),
            other => other.clone(),
        };
        match normalize_prices(&normalized_input) {
            Ok(prices) => cfg.prices = prices,
            Err(_) => return default_config(),
        }
    }
    if let Some(anchor) = obj.get("codex_official_tokens") {
        let parsed = match anchor {
            JsonValue::Number(n) => n.as_i64(),
            JsonValue::String(s) => s.trim().parse::<i64>().ok(),
            _ => None,
        };
        if let Some(v) = parsed {
            if (1..=1_000_000_000_000_000).contains(&v) {
                cfg.codex_official_tokens = Some(v);
            }
        }
    }
    if let Some(JsonValue::Bool(v)) = obj.get("include_free_models") {
            cfg.include_free_models = *v;
        }
        // 价格快照升级迁移：旧配置缺少的新模型预置价自动补齐，保留用户已有/自定义的条目；
        // 写回当前快照日期后，用户在设置中删除的行不会被再次自动补回。
    let snapshot_current = obj
        .get("price_snapshot_date")
        .and_then(|v| v.as_str())
        .map(|s| s.trim() >= PRICE_SNAPSHOT_DATE)
        .unwrap_or(false);
    if has_prices && !snapshot_current {
        let defaults = default_config().prices;
        for (model, entry) in defaults {
            cfg.prices.entry(model).or_insert(entry);
        }
        cfg.price_snapshot_date = PRICE_SNAPSHOT_DATE.into();
        let _ = write_json_atomic(&path, &config_to_json(&cfg));
    }
    cfg
}

pub fn save_config(data_dir: &Path, payload: &JsonValue, current: &Config) -> Result<Config, String> {
    let Some(obj) = payload.as_object() else {
        return Err("设置内容格式不正确".into());
    };
    let mut cfg = current.clone();
    if let Some(currency_val) = obj.get("currency") {
        match currency_val.as_str() {
            Some("CNY") => cfg.currency = "CNY".into(),
            Some("USD") => cfg.currency = "USD".into(),
            _ => return Err("显示货币只能是 CNY 或 USD".into()),
        }
    }
    if let Some(fx_val) = obj.get("usd_to_cny") {
        if fx_val.is_boolean() {
            return Err("汇率不是有效数字".into());
        }
        let fx_num = match fx_val {
            JsonValue::Number(n) => n.as_f64().filter(|v| v.is_finite()),
            JsonValue::String(s) => s.trim().parse::<f64>().ok().filter(|v| v.is_finite()),
            _ => None,
        };
        let Some(fx_num) = fx_num else {
            return Err("汇率不是有效数字".into());
        };
        if !(0.1..=100.0).contains(&fx_num) {
            return Err("汇率需在 0.1 到 100 之间".into());
        }
        cfg.usd_to_cny = (fx_num * 10000.0).round() / 10000.0;
    }
    if let Some(prices_val) = obj.get("prices") {
        cfg.prices = normalize_prices(prices_val)?;
    }
    if let Some(anchor) = obj.get("codex_official_tokens") {
        match anchor {
            JsonValue::Null => cfg.codex_official_tokens = None,
            JsonValue::String(s) if s.trim().is_empty() => cfg.codex_official_tokens = None,
            JsonValue::Bool(_) => return Err("Codex 官方 Token 锚点不是有效数字".into()),
            JsonValue::Number(n) => {
                let Some(v) = n.as_i64() else {
                    return Err("Codex 官方 Token 锚点需为整数".into());
                };
                if !(1..=1_000_000_000_000_000).contains(&v) {
                    return Err("Codex 官方 Token 锚点需在 1 到 1000000000000000 之间".into());
                }
                cfg.codex_official_tokens = Some(v);
            }
            JsonValue::String(s) => {
                let compact: String = s.chars().filter(|c| !c.is_whitespace() && *c != ',').collect();
                let v = compact
                    .parse::<i64>()
                    .map_err(|_| "Codex 官方 Token 锚点不是有效数字".to_string())?;
                if !(1..=1_000_000_000_000_000).contains(&v) {
                    return Err("Codex 官方 Token 锚点需在 1 到 1000000000000000 之间".into());
                }
                cfg.codex_official_tokens = Some(v);
            }
            _ => return Err("Codex 官方 Token 锚点不是有效数字".into()),
        }
    }
    if let Some(free_val) = obj.get("include_free_models") {
        match free_val {
            JsonValue::Bool(v) => cfg.include_free_models = *v,
            _ => return Err("include_free_models 必须是布尔值".into()),
        }
    }
    cfg.version = 1;
    cfg.price_snapshot_date = PRICE_SNAPSHOT_DATE.into();
    write_json_atomic(&data_dir.join("config.json"), &config_to_json(&cfg))?;
    Ok(cfg)
}

pub fn build_price_lookup(prices: &BTreeMap<String, PriceEntry>) -> BTreeMap<String, PriceEntry> {
    // 分层合并：LiteLLM 快照 < 43 条手工精校预置 < 用户 config（最高优先级）。
    let mut lookup = builtin_prices_map();
    for (model, entry) in default_price_map() {
        let key = model.trim().to_lowercase();
        if !key.is_empty() {
            lookup.insert(key, entry);
        }
    }
    let mut user_layer: BTreeMap<String, PriceEntry> = BTreeMap::new();
    for (model, entry) in prices {
        let key = model.trim().to_lowercase();
        if !key.is_empty() {
            user_layer.entry(key).or_insert_with(|| entry.clone());
        }
    }
    for (key, entry) in user_layer {
        lookup.insert(key, entry);
    }
    lookup
}

fn provider_stripped_key(key: &str) -> Option<String> {
    if let Some(pos) = key.rfind('/') {
        let suffix = key[pos + 1..].trim();
        if !suffix.is_empty() {
            return Some(suffix.to_string());
        }
    }
    if let Some(pos) = key.rfind(':') {
        let suffix = key[pos + 1..].trim();
        // 严禁把 ":free" 当作 provider 前缀剥离（否则可能误匹配到付费基础模型）。
        if !suffix.is_empty() && suffix != "free" {
            return Some(suffix.to_string());
        }
    }
    None
}

fn is_date_token(tail: &str) -> bool {
    let bytes = tail.as_bytes();
    if bytes.len() == 8 && tail.starts_with("20") && bytes.iter().all(|b| b.is_ascii_digit()) {
        return true;
    }
    if bytes.len() == 10
        && tail.starts_with("20")
        && bytes[4] == b'-'
        && bytes[7] == b'-'
        && bytes[..4].iter().all(|b| b.is_ascii_digit())
        && bytes[5..7].iter().all(|b| b.is_ascii_digit())
        && bytes[8..].iter().all(|b| b.is_ascii_digit())
    {
        return true;
    }
    false
}

fn strip_date_suffix(cur: &str) -> Option<String> {
    if let Some(base) = cur.strip_suffix("-latest") {
        if !base.is_empty() {
            return Some(base.to_string());
        }
    }
    if let Some(pos) = cur.rfind('@') {
        if pos > 0 && is_date_token(&cur[pos + 1..]) {
            return Some(cur[..pos].to_string());
        }
    }
    let mut positions: Vec<usize> = cur.match_indices('-').map(|(idx, _)| idx).collect();
    positions.sort_unstable();
    for idx in positions.into_iter().rev() {
        if idx == 0 {
            continue;
        }
        if is_date_token(&cur[idx + 1..]) {
            return Some(cur[..idx].to_string());
        }
    }
    None
}

fn convert_numeric_sep(input: &str, from: char, to: char) -> String {
    let chars: Vec<char> = input.chars().collect();
    let mut out = String::with_capacity(input.len());
    for (idx, ch) in chars.iter().enumerate() {
        if *ch == from
            && idx > 0
            && idx + 1 < chars.len()
            && chars[idx - 1].is_ascii_digit()
            && chars[idx + 1].is_ascii_digit()
        {
            out.push(to);
        } else {
            out.push(*ch);
        }
    }
    out
}

fn normalized_variants(key: &str) -> Vec<String> {
    // 只处理日期后缀、-latest、数字间 -/. 别名，绝不剥离 free 标记。
    let mut bases: Vec<String> = Vec::new();
    let mut seen_bases: Vec<String> = vec![key.to_string()];
    let mut queue: Vec<String> = vec![key.to_string()];
    while !queue.is_empty() {
        let current = queue.remove(0);
        bases.push(current.clone());
        if let Some(stripped) = strip_date_suffix(&current) {
            if !stripped.is_empty() && !seen_bases.contains(&stripped) {
                seen_bases.push(stripped.clone());
                queue.push(stripped);
            }
        }
    }
    let mut variants: Vec<String> = Vec::new();
    let mut seen: Vec<String> = Vec::new();
    for base in bases {
        for value in [
            base.clone(),
            convert_numeric_sep(&base, '-', '.'),
            convert_numeric_sep(&base, '.', '-'),
        ] {
            if !value.is_empty() && !seen.contains(&value) {
                seen.push(value.clone());
                variants.push(value);
            }
        }
    }
    variants
}

pub fn resolve_model_entry<'a>(
    model: &str,
    lookup: &'a BTreeMap<String, PriceEntry>,
) -> Option<&'a PriceEntry> {
    let key = model.trim().to_lowercase();
    if key.is_empty() {
        return None;
    }
    if let Some(entry) = lookup.get(&key) {
        return Some(entry);
    }
    let suffix = provider_stripped_key(&key);
    if let Some(stripped) = suffix.as_ref() {
        if let Some(entry) = lookup.get(stripped) {
            return Some(entry);
        }
    }
    let mut bases: Vec<&str> = Vec::new();
    if let Some(stripped) = suffix.as_ref() {
        bases.push(stripped.as_str());
    }
    bases.push(key.as_str());
    for base in bases {
        for candidate in normalized_variants(base) {
            if candidate == key {
                continue;
            }
            if let Some(entry) = lookup.get(&candidate) {
                return Some(entry);
            }
        }
    }
    None
}

/// 价格解析：命中价格表则用该价格；带 free 标记但未命中时按 0 元估算（不标未定价）。
pub fn effective_model_entry(model: &str, lookup: &BTreeMap<String, PriceEntry>) -> Option<PriceEntry> {
    if let Some(entry) = resolve_model_entry(model, lookup) {
        return Some(entry.clone());
    }
    if is_free_model(model) {
        return Some(free_zero_price());
    }
    None
}

/// 与 Python pricing.cost_for_event 一致：返回 (USD 费用, 状态 recorded/estimated/unpriced)。
pub fn cost_for_event(
    event: &EventRow,
    lookup: &BTreeMap<String, PriceEntry>,
    fx_rate: f64,
) -> (Option<f64>, &'static str) {
    if let Some(native) = event.native_cost {
        let currency = event
            .native_cost_currency
            .as_deref()
            .unwrap_or("USD")
            .trim()
            .to_uppercase();
        if native.is_finite() && native >= 0.0 {
            if currency == "USD" {
                return (Some(native), "recorded");
            }
            if currency == "CNY" && fx_rate > 0.0 {
                return (Some(native / fx_rate), "recorded");
            }
        }
    }

    let entry_owned = effective_model_entry(&event.model, lookup);
    let Some(entry) = entry_owned.as_ref() else {
        return (None, "unpriced");
    };

    let total_tokens = event.total_tokens.max(0) as f64;
    let unknown = event.unknown_tokens.max(0);

    if unknown > 0 {
        if let Some(blended) = entry.blended {
            if blended.is_finite() {
                return (Some(total_tokens / 1_000_000.0 * blended), "estimated");
            }
        }
        return (None, "unpriced");
    }

    let comp_rates = [entry.input, entry.cache_read, entry.cache_write, entry.output];
    if comp_rates.iter().all(|r| r.is_none()) {
        if let Some(blended) = entry.blended {
            if blended.is_finite() {
                return (Some(total_tokens / 1_000_000.0 * blended), "estimated");
            }
        }
        return (None, "unpriced");
    }

    let weighted = [
        (event.input_tokens.max(0), entry.input),
        (event.cache_read_tokens.max(0), entry.cache_read),
        (event.cache_write_tokens.max(0), entry.cache_write),
        (event.output_tokens.max(0), entry.output),
    ];
    let mut cost = 0.0f64;
    for (tokens, rate) in weighted {
        if tokens <= 0 {
            continue;
        }
        let Some(rate) = rate else {
            return (None, "unpriced");
        };
        if !rate.is_finite() {
            return (None, "unpriced");
        }
        cost += tokens as f64 / 1_000_000.0 * rate;
    }
    (Some(cost), "estimated")
}

/// 与 Python pricing.cache_savings_for_event 一致：缓存读相比全部未缓存输入全价的参考节省（USD）。
pub fn cache_savings_for_event(
    event: &EventRow,
    lookup: &BTreeMap<String, PriceEntry>,
) -> f64 {
    if event.measurement != "exact" {
        return 0.0;
    }
    if event.unknown_tokens > 0 || event.cache_read_tokens <= 0 {
        return 0.0;
    }
    let Some(entry) = resolve_model_entry(&event.model, lookup) else {
        return 0.0;
    };
    let (Some(full), Some(cached)) = (entry.input, entry.cache_read) else {
        return 0.0;
    };
    if !full.is_finite() || !cached.is_finite() {
        return 0.0;
    }
    let diff = full - cached;
    if diff <= 0.0 {
        return 0.0;
    }
    event.cache_read_tokens as f64 / 1_000_000.0 * diff
}