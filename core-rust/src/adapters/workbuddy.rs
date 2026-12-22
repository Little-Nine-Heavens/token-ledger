use crate::db::{table_columns, Store};
use crate::model::{
    env_path, json_scalar_to_string, json_truthy_string, normalize_epoch_json, path_basename,
    reconcile_total, safe_int_json, sql_scalar_to_string, sql_truthy_string, AppScanResult,
    ChangedFile, UsageEvent,
};
use rusqlite::types::Value as SqlValue;
use rusqlite::{Connection, OpenFlags};
use serde_json::Value as JsonValue;
use sha1::{Digest, Sha1};
use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

struct SessionInfo {
    model: Option<String>,
    cwd: Option<String>,
}

fn collect_jsonl(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let Ok(ft) = entry.file_type() else {
            continue;
        };
        if ft.is_dir() {
            collect_jsonl(&path, out);
        } else if path
            .extension()
            .and_then(|e| e.to_str())
            .map(|e| e.eq_ignore_ascii_case("jsonl"))
            .unwrap_or(false)
        {
            out.push(path);
        }
    }
}

fn clean_path_key(path: &Path) -> String {
    let canon = fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
    let raw = canon.to_string_lossy().to_string();
    raw.strip_prefix(r"\\?\").unwrap_or(&raw).to_string()
}

fn mtime_ns(meta: &fs::Metadata) -> i64 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos().min(i64::MAX as u128) as i64)
        .unwrap_or(0)
}

fn load_sessions(db_path: &Path) -> HashMap<String, SessionInfo> {
    let mut out = HashMap::new();
    if !db_path.exists() {
        return out;
    }
    let Ok(con) = Connection::open_with_flags(db_path, OpenFlags::SQLITE_OPEN_READ_ONLY) else {
        return out;
    };
    let _ = con.execute_batch("PRAGMA query_only = ON; PRAGMA busy_timeout = 2000;");
    let cols = table_columns(&con, "sessions");
    if !cols.contains("id") {
        return out;
    }
    let fields: Vec<&str> = ["id", "model", "cwd"]
        .into_iter()
        .filter(|c| cols.contains(*c))
        .collect();
    let idx: HashMap<&str, usize> = fields.iter().enumerate().map(|(i, f)| (*f, i)).collect();
    let sql = format!("SELECT {} FROM sessions", fields.join(", "));
    let Ok(mut stmt) = con.prepare(&sql) else {
        return out;
    };
    let Ok(rows) = stmt.query_map([], |row| {
        let get = |name: &str| -> SqlValue {
            idx.get(name)
                .and_then(|i| row.get::<_, SqlValue>(*i).ok())
                .unwrap_or(SqlValue::Null)
        };
        let id = sql_truthy_string(Some(&get("id")));
        let model = sql_scalar_to_string(&get("model"))
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty());
        let cwd = sql_truthy_string(Some(&get("cwd")));
        let cwd = if cwd.is_empty() { None } else { Some(cwd) };
        Ok((id, model, cwd))
    }) else {
        return out;
    };
    for (id, model, cwd) in rows.flatten() {
        out.insert(id, SessionInfo { model, cwd });
    }
    out
}

fn sha1_prefix_20(line: &str) -> String {
    let mut hasher = Sha1::new();
    hasher.update(line.as_bytes());
    let digest = hasher.finalize();
    let mut hex = String::with_capacity(40);
    for b in digest {
        hex.push_str(&format!("{:02x}", b));
    }
    hex.chars().take(20).collect()
}

fn normalize_line(buf: &[u8]) -> String {
    let s = String::from_utf8_lossy(buf).to_string();
    if let Some(stripped) = s.strip_suffix("\r\n") {
        format!("{}\n", stripped)
    } else if let Some(stripped) = s.strip_suffix('\r') {
        format!("{}\n", stripped)
    } else {
        s
    }
}

pub fn default_paths(home: &str) -> (PathBuf, PathBuf, PathBuf) {
    let base = env_path("WORKBUDDY_HOME", home).unwrap_or_else(|| Path::new(home).join(".workbuddy"));
    let projects = base.join("projects");
    let db = base.join("workbuddy.db");
    (base, projects, db)
}

pub fn scan(home: &str, store: &Store) -> AppScanResult {
    let (_base, projects_dir, db_path) = default_paths(home);
    let source = projects_dir.to_string_lossy().to_string();
    if !projects_dir.exists() || !projects_dir.is_dir() {
        return AppScanResult::new(
            "workbuddy",
            "not_found",
            "未找到 WorkBuddy 项目日志目录",
            source,
        );
    }
    let mut files: Vec<PathBuf> = Vec::new();
    collect_jsonl(&projects_dir, &mut files);
    files.sort_by(|a, b| a.to_string_lossy().cmp(&b.to_string_lossy()));
    if files.is_empty() {
        return AppScanResult::new(
            "workbuddy",
            "not_found",
            "WorkBuddy 项目目录中没有 JSONL 用量日志",
            source,
        );
    }

    struct CurrentFile {
        path: PathBuf,
        path_key: String,
        mtime_ns: i64,
        size: i64,
        mtime_sec: i64,
    }

    let mut current: Vec<CurrentFile> = Vec::new();
    for path in &files {
        let Ok(meta) = fs::metadata(path) else {
            continue;
        };
        let mtime_ns_v = mtime_ns(&meta);
        current.push(CurrentFile {
            path_key: clean_path_key(path),
            mtime_ns: mtime_ns_v,
            size: meta.len().min(i64::MAX as u64) as i64,
            mtime_sec: mtime_ns_v.div_euclid(1_000_000_000),
            path: path.clone(),
        });
    }
    if current.is_empty() {
        return AppScanResult::new(
            "workbuddy",
            "not_found",
            "未找到可读取的 WorkBuddy JSONL 用量日志",
            source,
        );
    }

    let cached_files = store.get_file_cache("workbuddy");
    let current_paths: HashSet<String> = current.iter().map(|f| f.path_key.clone()).collect();
    let unchanged = !cached_files.is_empty()
        && cached_files.len() == current_paths.len()
        && current_paths.iter().all(|p| cached_files.contains_key(p))
        && current.iter().all(|f| {
            cached_files
                .get(&f.path_key)
                .map(|(m, s)| *m == f.mtime_ns && *s == f.size)
                .unwrap_or(false)
        });

    if unchanged {
        let mut res = AppScanResult::new(
            "workbuddy",
            "ok",
            format!("{} 个文件未变化，使用本地缓存", current.len()),
            source,
        );
        res.extra = serde_json::json!({
            "files_total": current.len(),
            "files_changed": 0,
            "files_cached": current.len(),
            "full_scan": false,
            "duplicates_merged": 0,
            "error_lines": 0,
            "skipped_records": 0,
        });
        return res;
    }

    let sessions = load_sessions(&db_path);
    let mut events_by_key: HashMap<String, UsageEvent> = HashMap::new();
    let mut changed_files: Vec<ChangedFile> = Vec::new();
    let mut duplicates_merged = 0i64;
    let mut skipped_records = 0i64;
    let mut error_lines = 0i64;

    for cf in &current {
        let Ok(file) = File::open(&cf.path) else {
            continue;
        };
        let mut reader = BufReader::new(file);
        let mut buf: Vec<u8> = Vec::new();
        let mut file_events = 0i64;
        let file_session_fallback = cf
            .path
            .file_stem()
            .map(|s| s.to_string_lossy().to_string())
            .unwrap_or_default();
        let mut read_failed = false;
        loop {
            buf.clear();
            let n = match reader.read_until(b'\n', &mut buf) {
                Ok(n) => n,
                Err(_) => {
                    read_failed = true;
                    break;
                }
            };
            if n == 0 {
                break;
            }
            if !buf.windows(7).any(|w| w == b"\"usage\"") {
                continue;
            }
            let line = normalize_line(&buf);
            let val: JsonValue = match serde_json::from_str(&line) {
                Ok(v) => v,
                Err(_) => {
                    error_lines += 1;
                    continue;
                }
            };
            let Some(obj) = val.as_object() else {
                continue;
            };
            let Some(msg) = obj.get("message").and_then(|v| v.as_object()) else {
                continue;
            };
            let Some(usage) = msg.get("usage").and_then(|v| v.as_object()) else {
                continue;
            };
            let pd = obj.get("providerData").and_then(|v| v.as_object());
            let raw_usage = pd
                .and_then(|m| m.get("rawUsage"))
                .and_then(|v| v.as_object());
            let mut session_id = json_truthy_string(obj.get("sessionId"));
            if session_id.is_empty() {
                session_id = file_session_fallback.clone();
            }
            let sess = sessions.get(&session_id);

            let mut message_id = pd
                .and_then(|m| m.get("messageId"))
                .map(|v| json_truthy_string(Some(v)))
                .unwrap_or_default();
            if message_id.is_empty() {
                message_id = json_truthy_string(obj.get("id"));
            }
            if message_id.is_empty() {
                message_id = sha1_prefix_20(&line);
            }
            let event_key = format!("workbuddy:{}:{}", session_id, message_id);

            let input_total = safe_int_json(usage.get("input_tokens"));
            let output_tokens = safe_int_json(usage.get("output_tokens"));
            let cache_read =
                safe_int_json(usage.get("cache_read_input_tokens")).min(input_total);
            let raw_cache_write = raw_usage
                .map(|r| safe_int_json(r.get("cache_creation_input_tokens")))
                .unwrap_or(0);
            let cache_write = raw_cache_write.min((input_total - cache_read).max(0));
            let uncached_input = (input_total - cache_read - cache_write).max(0);
            let reasoning_tokens = raw_usage
                .map(|r| safe_int_json(r.get("completion_thinking_tokens")))
                .unwrap_or(0)
                .min(output_tokens);

            let components = uncached_input + cache_read + cache_write + output_tokens;
            let mut source_total = safe_int_json(usage.get("total_tokens"));
            if source_total <= 0 {
                source_total = input_total + output_tokens;
            }
            let (total_tokens, unknown_tokens) = reconcile_total(components, source_total);
            if total_tokens <= 0 {
                skipped_records += 1;
                continue;
            }

            let mut raw_model = pd
                .and_then(|m| m.get("model"))
                .map(|v| json_truthy_string(Some(v)))
                .unwrap_or_default();
            if raw_model.is_empty() {
                raw_model = pd
                    .and_then(|m| m.get("requestModelId"))
                    .map(|v| json_truthy_string(Some(v)))
                    .unwrap_or_default();
            }
            if raw_model.is_empty() {
                raw_model = sess.and_then(|s| s.model.clone()).unwrap_or_default();
            }
            let model = {
                let trimmed = raw_model.trim();
                if trimmed.is_empty() {
                    "未知模型".to_string()
                } else {
                    trimmed.to_string()
                }
            };

            let mut ts = normalize_epoch_json(obj.get("timestamp"));
            if ts <= 0 {
                ts = cf.mtime_sec;
            }
            let project = path_basename(
                obj.get("cwd")
                    .filter(|v| !v.is_null())
                    .and_then(json_scalar_to_string)
                    .as_deref(),
            )
            .or_else(|| {
                sess.and_then(|s| s.cwd.as_deref())
                    .and_then(|c| path_basename(Some(c)))
            });

            let mut ev = UsageEvent::new(event_key.clone(), "workbuddy", "projects_jsonl", ts, session_id);
            ev.project = project;
            ev.model = model;
            ev.provider = Some("workbuddy".to_string());
            ev.input_tokens = uncached_input;
            ev.cache_read_tokens = cache_read;
            ev.cache_write_tokens = cache_write;
            ev.output_tokens = output_tokens;
            ev.reasoning_tokens = reasoning_tokens;
            ev.unknown_tokens = unknown_tokens;
            ev.total_tokens = total_tokens;
            ev.calls = 1;
            ev.measurement = "exact".to_string();
            ev.detail = Some("response".to_string());
            file_events += 1;

            if let Some(previous) = events_by_key.get(&event_key) {
                duplicates_merged += 1;
                if ev.total_tokens >= previous.total_tokens {
                    events_by_key.insert(event_key, ev);
                }
            } else {
                events_by_key.insert(event_key, ev);
            }
        }
        if read_failed {
            continue;
        }
        changed_files.push(ChangedFile {
            path: cf.path_key.clone(),
            mtime_ns: cf.mtime_ns,
            size: cf.size,
            event_count: file_events,
        });
    }

    let events: Vec<UsageEvent> = events_by_key.into_values().collect();
    let mut detail = format!(
        "全量重扫 {} 个文件，{} 条去重后用量",
        changed_files.len(),
        events.len()
    );
    if !cached_files.is_empty() {
        detail.push_str("（日志有变化，已按当前文件重新汇总）");
    }
    if duplicates_merged > 0 {
        detail.push_str(&format!("；合并重复 {} 条", duplicates_merged));
    }
    if !cached_files.is_empty() {
        let removed = cached_files
            .keys()
            .filter(|k| !current_paths.contains(*k))
            .count();
        if removed > 0 {
            detail.push_str(&format!("；清理 {} 个已不存在的日志", removed));
        }
    }

    let mut res = AppScanResult::new("workbuddy", "ok", detail, source);
    res.events = events;
    res.skipped = skipped_records;
    res.changed_files = changed_files;
    res.extra = serde_json::json!({
        "files_total": files.len(),
        "files_changed": res.changed_files.len(),
        "files_cached": 0,
        "full_scan": true,
        "duplicates_merged": duplicates_merged,
        "error_lines": error_lines,
        "skipped_records": skipped_records,
    });
    res
}