use crate::db::table_columns;
use crate::model::{
    env_path, normalize_epoch_value, reconcile_total, safe_int_value, sql_truthy_string,
    truncate_chars, AppScanResult, UsageEvent,
};
use rusqlite::types::Value as SqlValue;
use rusqlite::{Connection, OpenFlags};
use std::collections::{BTreeMap, HashMap};
use std::path::{Path, PathBuf};

const REQUIRED: [&str; 18] = [
    "id",
    "record_kind",
    "request_count",
    "message_kind",
    "message_id",
    "provider_id",
    "provider_name",
    "model_id",
    "model_name",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost",
    "cost_currency",
    "created_at",
];

const WANTED: [&str; 23] = [
    "id",
    "request_id",
    "record_kind",
    "request_count",
    "message_kind",
    "message_id",
    "provider_id",
    "provider_name",
    "model_id",
    "model_name",
    "source_type",
    "source_id",
    "source_name",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost",
    "cost_currency",
    "cost_source",
    "created_at",
];

fn candidate_path(home: &str) -> PathBuf {
    if let Some(p) = env_path("CHERRYSTUDIO_DB", home) {
        return p;
    }
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(appdata) = std::env::var("APPDATA") {
        if !appdata.trim().is_empty() {
            candidates.push(
                Path::new(appdata.trim())
                    .join("CherryStudio")
                    .join("Data")
                    .join("cherrystudio.sqlite"),
            );
        }
    }
    candidates.push(
        Path::new(home)
            .join(".config")
            .join("CherryStudio")
            .join("Data")
            .join("cherrystudio.sqlite"),
    );
    candidates.push(
        Path::new(home)
            .join("Library")
            .join("Application Support")
            .join("CherryStudio")
            .join("Data")
            .join("cherrystudio.sqlite"),
    );
    if let Some(found) = candidates.iter().find(|p| p.exists()) {
        return found.clone();
    }
    candidates
        .into_iter()
        .next()
        .unwrap_or_else(|| PathBuf::from("cherrystudio.sqlite"))
}

fn get(row: &rusqlite::Row<'_>, idx: usize) -> SqlValue {
    row.get::<_, SqlValue>(idx)
        .unwrap_or(SqlValue::Null)
}

pub fn scan(home: &str) -> AppScanResult {
    let db_path = candidate_path(home);
    let source = db_path.to_string_lossy().to_string();
    if !db_path.exists() {
        return AppScanResult::new(
            "cherrystudio",
            "not_found",
            "未找到 Cherry Studio 本地数据库",
            source,
        );
    }
    match scan_inner(&db_path, &source) {
        Ok(res) => res,
        Err(err) => AppScanResult::error(
            "cherrystudio",
            format!("读取 Cherry Studio 数据失败：{}", err),
            source,
        ),
    }
}

fn scan_inner(db_path: &Path, source: &str) -> Result<AppScanResult, String> {
    let con = Connection::open_with_flags(db_path, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .map_err(|e| e.to_string())?;
    let _ = con.execute_batch("PRAGMA query_only = ON; PRAGMA busy_timeout = 2000;");
    let cols = table_columns(&con, "ai_usage_record");
    if cols.is_empty() {
        let mut res = AppScanResult::new(
            "cherrystudio",
            "unsupported",
            "Cherry Studio 数据库中尚无 ai_usage_record 表（版本较旧或尚未产生用量）",
            source,
        );
        res.extra = serde_json::json!({ "schema_ok": false });
        return Ok(res);
    }
    let missing: Vec<String> = {
        let mut m: Vec<String> = REQUIRED
            .iter()
            .filter(|c| !cols.contains(**c))
            .map(|c| c.to_string())
            .collect();
        m.sort();
        m
    };
    if !missing.is_empty() {
        let mut res = AppScanResult::error(
            "cherrystudio",
            format!(
                "Cherry Studio 数据库结构不匹配：ai_usage_record 缺少字段 {}",
                missing.join(", ")
            ),
            source,
        );
        res.extra = serde_json::json!({ "schema_ok": false, "missing_columns": missing });
        return Ok(res);
    }

    let select_sql = WANTED
        .iter()
        .map(|c| {
            if cols.contains(*c) {
                (*c).to_string()
            } else {
                format!("NULL AS {}", c)
            }
        })
        .collect::<Vec<_>>()
        .join(", ");
    let idx: HashMap<&str, usize> = WANTED.iter().enumerate().map(|(i, n)| (*n, i)).collect();
    let rows_total: i64 = con
        .query_row("SELECT COUNT(*) FROM ai_usage_record", [], |row| row.get(0))
        .map_err(|e| e.to_string())?;
    let sql = format!(
        "SELECT {} FROM ai_usage_record \
         WHERE record_kind IN ('invocation', 'legacy-aggregate') \
         ORDER BY created_at ASC, id ASC",
        select_sql
    );
    let mut stmt = con.prepare(&sql).map_err(|e| e.to_string())?;
    let mut rows = stmt.query([]).map_err(|e| e.to_string())?;

    let mut events: Vec<UsageEvent> = Vec::new();
    let mut rows_selected = 0i64;
    let mut skipped_zero = 0i64;
    let mut skipped_time = 0i64;
    let mut cache_overflow = 0i64;
    let mut legacy_rows = 0i64;
    let mut recorded_rows = 0i64;
    let mut unpriced_rows = 0i64;
    let mut kinds: BTreeMap<String, i64> = BTreeMap::new();
    let mut currencies: BTreeMap<String, i64> = BTreeMap::new();

    while let Some(row) = rows.next().map_err(|e| e.to_string())? {
        rows_selected += 1;
        let getv = |name: &str| -> SqlValue {
            idx.get(name)
                .map(|i| get(row, *i))
                .unwrap_or(SqlValue::Null)
        };
        let record_kind_raw = sql_truthy_string(Some(&getv("record_kind")));
        let record_kind = if record_kind_raw.is_empty() {
            "invocation".to_string()
        } else {
            record_kind_raw
        };
        if record_kind != "invocation" && record_kind != "legacy-aggregate" {
            continue;
        }
        let input_all = safe_int_value(Some(&getv("input_tokens")));
        let output_tokens = safe_int_value(Some(&getv("output_tokens")));
        let raw_cache_read = safe_int_value(Some(&getv("cache_read_tokens")));
        let raw_cache_write = safe_int_value(Some(&getv("cache_write_tokens")));
        let cache_write = raw_cache_write.min(input_all);
        let cache_read = raw_cache_read.min((input_all - cache_write).max(0));
        if raw_cache_read + raw_cache_write > input_all {
            cache_overflow += 1;
        }
        let uncached_input = (input_all - cache_write - cache_read).max(0);
        let reasoning = safe_int_value(Some(&getv("reasoning_tokens"))).min(output_tokens);

        let components = uncached_input + cache_read + cache_write + output_tokens;
        let mut source_total = safe_int_value(Some(&getv("total_tokens")));
        if source_total <= 0 {
            source_total = input_all + output_tokens;
        }
        let (total_tokens, unknown_tokens) = reconcile_total(components, source_total);
        if total_tokens <= 0 {
            skipped_zero += 1;
            continue;
        }
        let created_val = getv("created_at");
        let ts = normalize_epoch_value(Some(&created_val));
        if ts <= 0 {
            skipped_time += 1;
            continue;
        }

        let mut native_cost: Option<f64> = None;
        let mut native_currency: Option<String> = None;
        let raw_cost = getv("cost");
        let parsed_cost: Option<f64> = match raw_cost {
            SqlValue::Real(f) => Some(f),
            SqlValue::Integer(i) => Some(i as f64),
            SqlValue::Text(ref s) => s.trim().parse::<f64>().ok(),
            _ => None,
        };
        if let Some(val) = parsed_cost {
            if val.is_finite() && val >= 0.0 {
                native_cost = Some(val);
                let cur = sql_truthy_string(Some(&getv("cost_currency")));
                let cur = cur.trim().to_uppercase();
                if !cur.is_empty() {
                    native_currency = Some(cur.clone());
                }
                let key = if cur.is_empty() { "缺失".to_string() } else { cur };
                *currencies.entry(key).or_insert(0) += 1;
            }
        }
        if native_cost.is_some()
            && matches!(native_currency.as_deref(), Some("USD") | Some("CNY"))
        {
            recorded_rows += 1;
        } else {
            unpriced_rows += 1;
        }

        let row_id = sql_truthy_string(Some(&getv("id"))).trim().to_string();
        let request_id = sql_truthy_string(Some(&getv("request_id")))
            .trim()
            .to_string();
        let event_key = format!(
            "cherrystudio:{}",
            if !row_id.is_empty() {
                row_id.clone()
            } else if !request_id.is_empty() {
                request_id.clone()
            } else {
                format!("row-{}", ts)
            }
        );
        let mut session_id = sql_truthy_string(Some(&getv("source_id"))).trim().to_string();
        if session_id.is_empty() {
            session_id = sql_truthy_string(Some(&getv("message_id")))
                .trim()
                .to_string();
        }
        if session_id.is_empty() {
            session_id = "unlinked".to_string();
        }
        let source_name = sql_truthy_string(Some(&getv("source_name")))
            .trim()
            .to_string();
        let project = if source_name.is_empty() {
            None
        } else {
            Some(truncate_chars(&source_name, 120))
        };
        let mut model = sql_truthy_string(Some(&getv("model_id")));
        if model.trim().is_empty() {
            model = sql_truthy_string(Some(&getv("model_name")));
        }
        let model = {
            let t = model.trim();
            if t.is_empty() {
                "未知模型".to_string()
            } else {
                t.to_string()
            }
        };
        let mut provider = sql_truthy_string(Some(&getv("provider_name")));
        if provider.trim().is_empty() {
            provider = sql_truthy_string(Some(&getv("provider_id")));
        }
        let provider = {
            let t = provider.trim();
            if t.is_empty() {
                "Cherry Studio".to_string()
            } else {
                t.to_string()
            }
        };
        let msg_kind_raw = sql_truthy_string(Some(&getv("message_kind")))
            .trim()
            .to_string();
        let message_kind = if msg_kind_raw.is_empty() {
            "unlinked".to_string()
        } else {
            msg_kind_raw
        };
        if record_kind == "legacy-aggregate" {
            legacy_rows += 1;
        }
        *kinds
            .entry(format!("{}:{}", record_kind, message_kind))
            .or_insert(0) += 1;

        let mut calls = safe_int_value(Some(&getv("request_count")));
        if calls <= 0 && record_kind == "invocation" {
            calls = 1;
        }

        let mut ev = UsageEvent::new(event_key, "cherrystudio", "cherrystudio.sqlite", ts, session_id);
        ev.project = project;
        ev.model = model;
        ev.provider = Some(provider);
        ev.input_tokens = uncached_input;
        ev.cache_read_tokens = cache_read;
        ev.cache_write_tokens = cache_write;
        ev.output_tokens = output_tokens;
        ev.reasoning_tokens = reasoning;
        ev.unknown_tokens = unknown_tokens;
        ev.total_tokens = total_tokens;
        ev.calls = calls;
        ev.native_cost = native_cost;
        ev.native_cost_currency = native_currency;
        ev.measurement = "exact".to_string();
        ev.detail = Some(format!("{}:{}", record_kind, message_kind));
        events.push(ev);
    }

    let mut detail = format!("已读取 {} 条调用记录（ai_usage_record）", events.len());
    if skipped_zero > 0 {
        detail.push_str(&format!("，跳过 {} 条无用量行", skipped_zero));
    }
    if skipped_time > 0 {
        detail.push_str(&format!("，跳过 {} 条无效时间行", skipped_time));
    }
    if cache_overflow > 0 {
        detail.push_str(&format!(
            "；{} 条缓存计数超过输入总量，已按 input 截断拆分",
            cache_overflow
        ));
    }
    let mut res = AppScanResult::new("cherrystudio", "ok", detail, source);
    let skipped = skipped_zero + skipped_time;
    res.events = events;
    res.skipped = skipped;
    res.extra = serde_json::json!({
        "schema_ok": true,
        "rows_total": rows_total,
        "rows_selected": rows_selected,
        "rows_with_usage": res.events.len(),
        "legacy_rows": legacy_rows,
        "kinds": kinds,
        "recorded_cost_rows": recorded_rows,
        "unpriced_rows": unpriced_rows,
        "cost_currencies": currencies,
        "skipped_zero": skipped_zero,
        "skipped_invalid_time": skipped_time,
        "cache_overflow_rows": cache_overflow,
    });
    Ok(res)
}