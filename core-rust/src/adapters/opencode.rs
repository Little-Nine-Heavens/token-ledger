use crate::db::table_columns;
use crate::model::{
    env_path, json_scalar_to_string, normalize_epoch_value, path_basename, reconcile_total,
    safe_int_json, sql_truthy_string, AppScanResult, UsageEvent,
};
use rusqlite::types::Value as SqlValue;
use rusqlite::{Connection, OpenFlags};
use serde_json::Value as JsonValue;
use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};

#[derive(Clone)]
struct SessionInfo {
    project: Option<String>,
    model: Option<String>,
    provider: Option<String>,
}

fn get(row: &rusqlite::Row<'_>, idx: usize) -> SqlValue {
    row.get::<_, SqlValue>(idx)
        .unwrap_or(SqlValue::Null)
}

pub fn default_db_path(home: &str) -> PathBuf {
    if let Some(p) = env_path("OPENCODE_DB", home) {
        return p;
    }
    Path::new(home)
        .join(".local")
        .join("share")
        .join("opencode")
        .join("opencode.db")
}

pub fn scan(home: &str) -> AppScanResult {
    let db_path = default_db_path(home);
    let source = db_path.to_string_lossy().to_string();
    if !db_path.exists() {
        return AppScanResult::new(
            "opencode",
            "not_found",
            "未找到 OpenCode 本地数据库",
            source,
        );
    }
    match scan_inner(&db_path, &source) {
        Ok(res) => res,
        Err(err) => AppScanResult::error(
            "opencode",
            format!("读取 OpenCode 数据失败：{}", err),
            source,
        ),
    }
}

fn clean_text(value: Option<String>) -> Option<String> {
    value
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
}

fn extract_session_model_provider(raw: &SqlValue) -> (Option<String>, Option<String>) {
    let SqlValue::Text(raw_text) = raw else {
        return (None, None);
    };
    if raw_text.is_empty() {
        return (None, None);
    }
    match serde_json::from_str::<JsonValue>(raw_text) {
        Ok(JsonValue::Object(map)) => {
            let model = ["id", "modelID", "model"]
                .iter()
                .find_map(|k| map.get(*k).and_then(json_scalar_to_string));
            let provider = ["providerID", "provider"]
                .iter()
                .find_map(|k| map.get(*k).and_then(json_scalar_to_string));
            (clean_text(model), clean_text(provider))
        }
        Ok(JsonValue::Null) | Err(_) => (clean_text(Some(raw_text.clone())), None),
        Ok(_) => (None, None),
    }
}

fn load_session_map(
    con: &Connection,
    table: &str,
    project_map: &HashMap<String, String>,
) -> HashMap<String, SessionInfo> {
    let mut session_map: HashMap<String, SessionInfo> = HashMap::new();
    let scols = table_columns(con, table);
    if !scols.contains("id") {
        return session_map;
    }
    let fields: Vec<&str> = ["id", "project_id", "directory", "model"]
        .into_iter()
        .filter(|c| scols.contains(*c))
        .collect();
    let sql = format!("SELECT {} FROM {}", fields.join(", "), table);
    let idx_id = fields.iter().position(|f| *f == "id").unwrap_or(0);
    let idx_project = fields.iter().position(|f| *f == "project_id");
    let idx_dir = fields.iter().position(|f| *f == "directory");
    let idx_model = fields.iter().position(|f| *f == "model");
    if let Ok(mut stmt) = con.prepare(&sql) {
        if let Ok(rows) = stmt.query_map([], |row| {
            let sid = sql_truthy_string(Some(&get(row, idx_id)));
            let project_id = idx_project
                .map(|i| sql_truthy_string(Some(&get(row, i))))
                .unwrap_or_default();
            let directory = idx_dir
                .map(|i| sql_truthy_string(Some(&get(row, i))))
                .unwrap_or_default();
            let (model_name, provider_name) = idx_model
                .map(|i| extract_session_model_provider(&get(row, i)))
                .unwrap_or((None, None));
            Ok((
                sid,
                project_id,
                directory,
                model_name,
                provider_name,
            ))
        }) {
            for (sid, project_id, directory, model_name, provider_name) in rows.flatten() {
                if sid.is_empty() {
                    continue;
                }
                let project = project_map
                    .get(&project_id)
                    .cloned()
                    .or_else(|| path_basename(Some(&directory)));
                session_map.insert(
                    sid,
                    SessionInfo {
                        project,
                        model: model_name,
                        provider: provider_name,
                    },
                );
            }
        }
    }
    session_map
}

fn message_model_provider(data: &JsonValue, sess: Option<&SessionInfo>) -> (String, String) {
    let obj = data.as_object();
    let nested = obj
        .and_then(|o| o.get("model"))
        .and_then(|v| v.as_object());

    let mut model: Option<String> = None;
    if let Some(o) = obj {
        model = clean_text(o.get("modelID").and_then(json_scalar_to_string));
        if model.is_none() {
            if let Some(m) = nested {
                model = clean_text(
                    ["id", "modelID", "model"]
                        .iter()
                        .find_map(|k| m.get(*k).and_then(json_scalar_to_string)),
                );
            }
        }
        if model.is_none() {
            if let Some(v) = o.get("model") {
                if !v.is_object() && !v.is_array() {
                    model = clean_text(json_scalar_to_string(v));
                }
            }
        }
    }
    let model = model
        .or_else(|| sess.and_then(|s| clean_text(s.model.clone())))
        .unwrap_or_else(|| "未知模型".to_string());

    let mut provider: Option<String> = None;
    if let Some(o) = obj {
        provider = clean_text(o.get("providerID").and_then(json_scalar_to_string));
        if provider.is_none() {
            if let Some(m) = nested {
                provider = clean_text(
                    ["providerID", "provider"]
                        .iter()
                        .find_map(|k| m.get(*k).and_then(json_scalar_to_string)),
                );
            }
        }
        if provider.is_none() {
            provider = clean_text(o.get("provider").and_then(json_scalar_to_string));
        }
    }
    let provider = provider
        .or_else(|| sess.and_then(|s| clean_text(s.provider.clone())))
        .unwrap_or_else(|| "opencode".to_string());

    (model, provider)
}

fn build_usage_event(
    id: &str,
    session_id: &str,
    time_created: &SqlValue,
    kind: &str,
    data: &JsonValue,
    session_map: &HashMap<String, SessionInfo>,
) -> Option<UsageEvent> {
    let obj = data.as_object()?;
    let tokens = obj.get("tokens")?.as_object()?;
    let cache = tokens.get("cache").and_then(|v| v.as_object());
    let input_tokens = safe_int_json(tokens.get("input"));
    let raw_output = safe_int_json(tokens.get("output"));
    let reasoning_tokens = safe_int_json(tokens.get("reasoning"));
    let cache_read = cache.map(|c| safe_int_json(c.get("read"))).unwrap_or(0);
    let cache_write = cache.map(|c| safe_int_json(c.get("write"))).unwrap_or(0);
    let output_total = raw_output + reasoning_tokens;
    let components = input_tokens + cache_read + cache_write + output_total;
    let (total_tokens, unknown_tokens) =
        reconcile_total(components, safe_int_json(tokens.get("total")));
    if total_tokens <= 0 {
        return None;
    }

    let sess = session_map.get(session_id);
    let (model, provider) = message_model_provider(data, sess);
    let mut ts = normalize_epoch_value(Some(time_created));
    if ts <= 0 {
        if let Some(created) = obj
            .get("time")
            .and_then(|v| v.as_object())
            .and_then(|t| t.get("created"))
        {
            ts = normalize_epoch_value(Some(&SqlValue::Text(
                json_scalar_to_string(created).unwrap_or_default(),
            )));
            if ts <= 0 {
                if let Some(n) = created.as_f64() {
                    ts = normalize_epoch_value(Some(&SqlValue::Real(n)));
                }
            }
        }
    }
    let native_cost = match obj.get("cost") {
        Some(JsonValue::Number(n)) => n.as_f64().filter(|v| v.is_finite()),
        Some(JsonValue::String(s)) => s.trim().parse::<f64>().ok().filter(|v| v.is_finite()),
        _ => None,
    };
    let mut ev = UsageEvent::new(
        format!("opencode:{}", id),
        "opencode",
        "opencode.db",
        ts,
        session_id.to_string(),
    );
    ev.project = sess.and_then(|s| s.project.clone());
    ev.model = model;
    ev.provider = Some(provider);
    ev.input_tokens = input_tokens;
    ev.cache_read_tokens = cache_read;
    ev.cache_write_tokens = cache_write;
    ev.output_tokens = output_total;
    ev.reasoning_tokens = reasoning_tokens;
    ev.unknown_tokens = unknown_tokens;
    ev.total_tokens = total_tokens;
    ev.calls = 1;
    ev.native_cost = native_cost;
    ev.measurement = "exact".to_string();
    ev.detail = Some(if kind == "compaction" {
        "compaction_message".to_string()
    } else {
        "assistant_message".to_string()
    });
    Some(ev)
}

fn parse_data_text(raw_data: SqlValue) -> Result<JsonValue, ()> {
    let data_text = match raw_data {
        SqlValue::Text(s) => s,
        SqlValue::Blob(b) => String::from_utf8_lossy(&b).to_string(),
        _ => return Err(()),
    };
    serde_json::from_str(&data_text).map_err(|_| ())
}

fn scan_inner(db_path: &Path, source: &str) -> Result<AppScanResult, String> {
    let con = Connection::open_with_flags(db_path, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .map_err(|e| e.to_string())?;
    let _ = con.execute_batch("PRAGMA query_only = ON; PRAGMA busy_timeout = 2000;");

    let legacy_cols = table_columns(&con, "message");
    let legacy_ready = ["id", "session_id", "time_created", "data"]
        .iter()
        .all(|c| legacy_cols.contains(*c));
    let v2_cols = table_columns(&con, "session_message");
    let v2_ready = ["id", "session_id", "type", "data"]
        .iter()
        .all(|c| v2_cols.contains(*c));
    if !legacy_ready && !v2_ready {
        return Ok(AppScanResult::error(
            "opencode",
            "OpenCode 数据库结构不匹配：缺少 message / session_message 表字段",
            source,
        ));
    }

    // project map
    let mut project_map: HashMap<String, String> = HashMap::new();
    let pcols = table_columns(&con, "project");
    if !pcols.is_empty() && pcols.contains("id") {
        let fields: Vec<&str> = ["id", "worktree", "name"]
            .into_iter()
            .filter(|c| pcols.contains(*c))
            .collect();
        let sql = format!("SELECT {} FROM project", fields.join(", "));
        let idx_id = fields.iter().position(|f| *f == "id").unwrap_or(0);
        let idx_name = fields.iter().position(|f| *f == "name");
        let idx_worktree = fields.iter().position(|f| *f == "worktree");
        if let Ok(mut stmt) = con.prepare(&sql) {
            if let Ok(rows) = stmt.query_map([], |row| {
                let rid = sql_truthy_string(Some(&get(row, idx_id)));
                let name = idx_name
                    .map(|i| sql_truthy_string(Some(&get(row, i))))
                    .unwrap_or_default();
                let worktree = idx_worktree
                    .map(|i| sql_truthy_string(Some(&get(row, i))))
                    .unwrap_or_default();
                let value = if !name.is_empty() {
                    name
                } else {
                    path_basename(Some(&worktree)).unwrap_or_default()
                };
                Ok((rid, value.trim().to_string()))
            }) {
                for (rid, value) in rows.flatten() {
                    if !rid.is_empty() && !value.is_empty() {
                        project_map.insert(rid, value);
                    }
                }
            }
        }
    }

    // 旧版 session + 新版 session_v2；同 ID 时以 v2 覆盖。
    let mut session_map = load_session_map(&con, "session", &project_map);
    session_map.extend(load_session_map(&con, "session_v2", &project_map));

    let mut events: Vec<UsageEvent> = Vec::new();
    let mut skipped = 0i64;
    let mut emitted_ids: HashSet<String> = HashSet::new();
    let mut legacy_zero_ids: HashSet<String> = HashSet::new();
    let mut compaction_count = 0i64;

    // 1) 旧版 message 表
    if legacy_ready {
        let mut rows: Vec<(String, String, SqlValue, SqlValue)> = Vec::new();
        let assistant_sql = "SELECT id, session_id, time_created, data FROM message \
                             WHERE json_extract(data, '$.role') = 'assistant'";
        let fallback_sql = "SELECT id, session_id, time_created, data FROM message";
        let mut query_err = false;
        match con.prepare(assistant_sql) {
            Ok(mut stmt) => match stmt.query_map([], |row| {
                Ok((get(row, 0), get(row, 1), get(row, 2), get(row, 3)))
            }) {
                Ok(mapped) => {
                    for item in mapped {
                        if let Ok((id, sid, tc, data)) = item {
                            rows.push((
                                sql_truthy_string(Some(&id)),
                                sql_truthy_string(Some(&sid)),
                                tc,
                                data,
                            ));
                        }
                    }
                }
                Err(_) => query_err = true,
            },
            Err(_) => query_err = true,
        }
        if query_err {
            rows.clear();
            let mut stmt = con.prepare(fallback_sql).map_err(|e| e.to_string())?;
            let mapped = stmt
                .query_map([], |row| {
                    Ok((get(row, 0), get(row, 1), get(row, 2), get(row, 3)))
                })
                .map_err(|e| e.to_string())?;
            for item in mapped.flatten() {
                rows.push((
                    sql_truthy_string(Some(&item.0)),
                    sql_truthy_string(Some(&item.1)),
                    item.2,
                    item.3,
                ));
            }
        }

        for (id, session_id, time_created, raw_data) in rows {
            let Ok(data) = parse_data_text(raw_data) else {
                skipped += 1;
                continue;
            };
            let Some(obj) = data.as_object() else {
                continue;
            };
            if obj.get("role").and_then(|v| v.as_str()) != Some("assistant") {
                continue;
            }
            if let Some(ev) = build_usage_event(
                &id,
                &session_id,
                &time_created,
                "assistant",
                &data,
                &session_map,
            ) {
                events.push(ev);
                emitted_ids.insert(id);
            } else {
                skipped += 1;
                if obj.get("tokens").map(|v| v.is_object()).unwrap_or(false) {
                    legacy_zero_ids.insert(id);
                }
            }
        }
    }

    // 2) 新版 session_message 表（assistant + compaction 均可能带 tokens；默认无 total）。
    if v2_ready {
        let has_time = v2_cols.contains("time_created");
        let sql = if has_time {
            "SELECT id, session_id, time_created, type, data FROM session_message \
             WHERE type IN ('assistant', 'compaction')"
        } else {
            "SELECT id, session_id, type, data FROM session_message \
             WHERE type IN ('assistant', 'compaction')"
        };
        if let Ok(mut stmt) = con.prepare(sql) {
            let mapped = stmt.query_map([], |row| {
                if has_time {
                    Ok((
                        get(row, 0),
                        get(row, 1),
                        get(row, 2),
                        sql_truthy_string(Some(&get(row, 3))),
                        get(row, 4),
                    ))
                } else {
                    Ok((
                        get(row, 0),
                        get(row, 1),
                        SqlValue::Null,
                        sql_truthy_string(Some(&get(row, 2))),
                        get(row, 3),
                    ))
                }
            });
            if let Ok(rows) = mapped {
                for (raw_id, raw_sid, time_created, kind, raw_data) in rows.flatten() {
                    let id = sql_truthy_string(Some(&raw_id));
                    if emitted_ids.contains(&id) {
                        continue;
                    }
                    let Ok(data) = parse_data_text(raw_data) else {
                        if kind == "assistant" && !legacy_zero_ids.contains(&id) {
                            skipped += 1;
                        }
                        continue;
                    };
                    if !data.is_object() {
                        continue;
                    }
                    let session_id = sql_truthy_string(Some(&raw_sid));
                    if let Some(ev) = build_usage_event(
                        &id,
                        &session_id,
                        &time_created,
                        &kind,
                        &data,
                        &session_map,
                    ) {
                        events.push(ev);
                        emitted_ids.insert(id);
                        if kind == "compaction" {
                            compaction_count += 1;
                        }
                    } else if kind == "assistant" && !legacy_zero_ids.contains(&id) {
                        skipped += 1;
                    }
                }
            }
        }
    }

    let mut res = AppScanResult::new("opencode", "ok", "", source);
    let mut detail = format!("已读取 {} 条助手消息", events.len());
    if compaction_count > 0 {
        detail.push_str(&format!("（含 {} 条压缩摘要调用）", compaction_count));
    }
    if skipped > 0 {
        detail.push_str(&format!("，跳过 {} 条无用量记录", skipped));
    }
    res.detail = detail;
    res.events = events;
    res.skipped = skipped;
    res.extra = serde_json::json!({ "skipped_records": skipped });
    Ok(res)
}