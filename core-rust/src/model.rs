use chrono::{Local, NaiveDateTime, TimeZone};
use rusqlite::types::Value as SqlValue;
use serde_json::Value as JsonValue;

#[derive(Clone, Debug)]
pub struct UsageEvent {
    pub event_key: String,
    pub app: String,
    pub source: String,
    pub ts: i64,
    pub session_id: String,
    pub project: Option<String>,
    pub model: String,
    pub provider: Option<String>,
    pub input_tokens: i64,
    pub cache_read_tokens: i64,
    pub cache_write_tokens: i64,
    pub output_tokens: i64,
    pub reasoning_tokens: i64,
    pub unknown_tokens: i64,
    pub total_tokens: i64,
    pub calls: i64,
    pub native_cost: Option<f64>,
    pub native_cost_currency: Option<String>,
    pub measurement: String,
    pub detail: Option<String>,
}

#[derive(Clone, Debug)]
pub struct EventRow {
    pub event_key: String,
    pub app: String,
    pub source: String,
    pub ts: i64,
    pub event_date: String,
    pub session_id: String,
    pub project: Option<String>,
    pub model: String,
    pub provider: Option<String>,
    pub input_tokens: i64,
    pub cache_read_tokens: i64,
    pub cache_write_tokens: i64,
    pub output_tokens: i64,
    pub reasoning_tokens: i64,
    pub unknown_tokens: i64,
    pub total_tokens: i64,
    pub calls: i64,
    pub native_cost: Option<f64>,
    pub native_cost_currency: Option<String>,
    pub measurement: String,
    pub detail: Option<String>,
}

impl UsageEvent {
    pub fn new(event_key: String, app: &str, source: &str, ts: i64, session_id: String) -> Self {
        Self {
            event_key,
            app: app.to_string(),
            source: source.to_string(),
            ts,
            session_id,
            project: None,
            model: "未知模型".to_string(),
            provider: None,
            input_tokens: 0,
            cache_read_tokens: 0,
            cache_write_tokens: 0,
            output_tokens: 0,
            reasoning_tokens: 0,
            unknown_tokens: 0,
            total_tokens: 0,
            calls: 0,
            native_cost: None,
            native_cost_currency: None,
            measurement: "exact".to_string(),
            detail: None,
        }
    }

    pub fn to_row(&self, _now: i64) -> EventRow {
        let mut ts = self.ts.max(0);
        let mut event_date = date_from_ts(ts);
        if event_date.is_empty() {
            ts = 0;
            event_date = "1970-01-01".to_string();
        }
        EventRow {
            event_key: self.event_key.clone(),
            app: self.app.clone(),
            source: self.source.clone(),
            ts,
            event_date,
            session_id: self.session_id.clone(),
            project: self.project.clone(),
            model: self.model.clone(),
            provider: self.provider.clone(),
            input_tokens: self.input_tokens.max(0),
            cache_read_tokens: self.cache_read_tokens.max(0),
            cache_write_tokens: self.cache_write_tokens.max(0),
            output_tokens: self.output_tokens.max(0),
            reasoning_tokens: self.reasoning_tokens.max(0),
            unknown_tokens: self.unknown_tokens.max(0),
            total_tokens: self.total_tokens.max(0),
            calls: self.calls.max(0),
            native_cost: self.native_cost,
            native_cost_currency: self
                .native_cost_currency
                .as_ref()
                .map(|s| s.to_uppercase()),
            measurement: self.measurement.clone(),
            detail: self.detail.clone(),
        }
    }
}

#[derive(Clone, Debug)]
pub struct ChangedFile {
    pub path: String,
    pub mtime_ns: i64,
    pub size: i64,
    pub event_count: i64,
}

#[derive(Clone, Debug)]
pub struct AppScanResult {
    #[allow(dead_code)]
    pub app: String,
    pub status: String,
    pub detail: String,
    pub source_path: String,
    pub events: Vec<UsageEvent>,
    pub skipped: i64,
    pub changed_files: Vec<ChangedFile>,
    pub extra: JsonValue,
}

impl AppScanResult {
    pub fn new(app: &str, status: &str, detail: impl Into<String>, source_path: impl Into<String>) -> Self {
        Self {
            app: app.to_string(),
            status: status.to_string(),
            detail: detail.into(),
            source_path: source_path.into(),
            events: Vec::new(),
            skipped: 0,
            changed_files: Vec::new(),
            extra: serde_json::json!({}),
        }
    }

    pub fn error(app: &str, detail: impl Into<String>, source_path: impl Into<String>) -> Self {
        Self::new(app, "error", detail, source_path)
    }
}

pub fn date_from_ts(ts: i64) -> String {
    match Local.timestamp_opt(ts, 0).single() {
        Some(dt) => dt.format("%Y-%m-%d").to_string(),
        None => String::new(),
    }
}

pub fn reconcile_total(components_sum: i64, source_total: i64) -> (i64, i64) {
    let comp = components_sum.max(0);
    let src = source_total.max(0);
    if src <= 0 {
        return (comp, 0);
    }
    if src >= comp {
        (src, src - comp)
    } else {
        (comp, 0)
    }
}

pub fn normalize_epoch_value(value: Option<&SqlValue>) -> i64 {
    match value {
        None | Some(SqlValue::Null) => 0,
        Some(SqlValue::Integer(v)) => normalize_epoch_num(*v as f64),
        Some(SqlValue::Real(v)) => normalize_epoch_num(*v),
        Some(SqlValue::Text(s)) => normalize_epoch_str(s),
        Some(SqlValue::Blob(_)) => 0,
    }
}

pub fn normalize_epoch_json(value: Option<&JsonValue>) -> i64 {
    match value {
        None | Some(JsonValue::Null) => 0,
        Some(JsonValue::Number(n)) => normalize_epoch_num(n.as_f64().unwrap_or(0.0)),
        Some(JsonValue::String(s)) => normalize_epoch_str(s),
        _ => 0,
    }
}

fn normalize_epoch_num(v: f64) -> i64 {
    if !v.is_finite() || v <= 0.0 {
        return 0;
    }
    let mut x = v;
    if x > 1e15 {
        x /= 1_000_000.0;
    } else if x > 1e11 {
        x /= 1_000.0;
    }
    x as i64
}

fn normalize_epoch_str(raw: &str) -> i64 {
    let s = raw.trim();
    if s.is_empty() {
        return 0;
    }
    if let Ok(v) = s.parse::<f64>() {
        return normalize_epoch_num(v);
    }
    if let Ok(dt) = chrono::DateTime::parse_from_rfc3339(s) {
        return dt.timestamp();
    }
    let candidates = ["%Y-%m-%dT%H:%M:%S%.f", "%Y-%m-%d %H:%M:%S%.f"];
    for fmt in candidates {
        if let Ok(naive) = NaiveDateTime::parse_from_str(s, fmt) {
            if let Some(dt) = Local.from_local_datetime(&naive).single() {
                return dt.timestamp();
            }
            if let Some(dt) = Local.from_local_datetime(&naive).earliest() {
                return dt.timestamp();
            }
        }
    }
    0
}

pub fn safe_int_value(value: Option<&SqlValue>) -> i64 {
    match value {
        None | Some(SqlValue::Null) => 0,
        Some(SqlValue::Integer(v)) => (*v).max(0),
        Some(SqlValue::Real(v)) => {
            if v.is_finite() && *v > 0.0 {
                *v as i64
            } else {
                0
            }
        }
        Some(SqlValue::Text(s)) => s
            .trim()
            .parse::<f64>()
            .ok()
            .filter(|v| v.is_finite() && *v > 0.0)
            .map(|v| v as i64)
            .unwrap_or(0),
        Some(SqlValue::Blob(_)) => 0,
    }
}

pub fn safe_int_json(value: Option<&JsonValue>) -> i64 {
    match value {
        None | Some(JsonValue::Null) => 0,
        Some(JsonValue::Bool(_)) => 0,
        Some(JsonValue::Number(n)) => n
            .as_f64()
            .filter(|v| v.is_finite() && *v > 0.0)
            .map(|v| v as i64)
            .unwrap_or(0),
        Some(JsonValue::String(s)) => s
            .trim()
            .parse::<f64>()
            .ok()
            .filter(|v| v.is_finite() && *v > 0.0)
            .map(|v| v as i64)
            .unwrap_or(0),
        _ => 0,
    }
}

pub fn sql_scalar_to_string(v: &SqlValue) -> Option<String> {
    match v {
        SqlValue::Null => None,
        SqlValue::Integer(i) => Some(i.to_string()),
        SqlValue::Real(f) => Some(f.to_string()),
        SqlValue::Text(s) => Some(s.clone()),
        SqlValue::Blob(_) => None,
    }
}

pub fn json_scalar_to_string(v: &JsonValue) -> Option<String> {
    match v {
        JsonValue::Null => None,
        JsonValue::String(s) => Some(s.clone()),
        JsonValue::Number(n) => Some(n.to_string()),
        JsonValue::Bool(b) => Some(b.to_string()),
        _ => None,
    }
}

pub fn sql_truthy_string(v: Option<&SqlValue>) -> String {
    match v {
        Some(SqlValue::Text(s)) if !s.is_empty() => s.clone(),
        Some(SqlValue::Integer(i)) if *i != 0 => i.to_string(),
        Some(SqlValue::Real(f)) if *f != 0.0 => f.to_string(),
        _ => String::new(),
    }
}

pub fn json_truthy_string(v: Option<&JsonValue>) -> String {
    match v {
        Some(JsonValue::String(s)) if !s.is_empty() => s.clone(),
        Some(JsonValue::Number(n)) => {
            let f = n.as_f64().unwrap_or(0.0);
            if f != 0.0 { n.to_string() } else { String::new() }
        }
        Some(JsonValue::Bool(true)) => "True".to_string(),
        _ => String::new(),
    }
}

pub fn path_basename(value: Option<&str>) -> Option<String> {
    let raw = value?.trim();
    if raw.is_empty() {
        return None;
    }
    let trimmed = raw.trim_end_matches(['\\', '/']);
    if trimmed.is_empty() {
        return None;
    }
    let base = trimmed
        .rsplit(|c| c == '\\' || c == '/')
        .next()
        .unwrap_or(trimmed);
    // 与 Python ntpath.basename 对齐：单独的盘符（如 "C:"、剥离尾斜杠后的 "\\\\?\\G:"）返回空。
    if base.len() == 2
        && base.as_bytes()[0].is_ascii_alphabetic()
        && base.as_bytes()[1] == b':'
    {
        return None;
    }
    if base.is_empty() {
        None
    } else {
        Some(base.to_string())
    }
}

pub fn expand_tilde(path: &str, home: &str) -> String {
    if path == "~" {
        home.to_string()
    } else if let Some(rest) = path.strip_prefix("~/").or_else(|| path.strip_prefix("~\\")) {
        format!("{}{}{}", home, std::path::MAIN_SEPARATOR, rest)
    } else {
        path.to_string()
    }
}

pub fn env_path(name: &str, home: &str) -> Option<std::path::PathBuf> {
    let raw = std::env::var(name).ok()?;
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    Some(std::path::PathBuf::from(expand_tilde(trimmed, home)))
}

pub fn truncate_chars(s: &str, max_chars: usize) -> String {
    s.chars().take(max_chars).collect()
}