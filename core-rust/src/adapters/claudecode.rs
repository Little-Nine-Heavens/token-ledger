use crate::model::{
    env_path, json_truthy_string, normalize_epoch_json, path_basename, reconcile_total,
    safe_int_json, AppScanResult, ChangedFile, UsageEvent,
};
use serde_json::Value as JsonValue;
use sha1::{Digest, Sha1};
use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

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

fn sha1_hex(text: &str) -> String {
    let mut hasher = Sha1::new();
    hasher.update(text.as_bytes());
    let digest = hasher.finalize();
    let mut hex = String::with_capacity(40);
    for b in digest {
        hex.push_str(&format!("{:02x}", b));
    }
    hex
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

pub fn projects_dir(home: &str) -> PathBuf {
    let base = env_path("CLAUDE_CONFIG_DIR", home)
        .unwrap_or_else(|| Path::new(home).join(".claude"));
    base.join("projects")
}

pub fn scan(home: &str, store: &crate::db::Store) -> AppScanResult {
    let projects = projects_dir(home);
    let source = projects.to_string_lossy().to_string();
    if !projects.exists() || !projects.is_dir() {
        return AppScanResult::new(
            "claudecode",
            "not_found",
            "未找到 Claude Code 项目日志目录",
            source,
        );
    }
    let mut files: Vec<PathBuf> = Vec::new();
    collect_jsonl(&projects, &mut files);
    files.sort_by(|a, b| a.to_string_lossy().cmp(&b.to_string_lossy()));
    if files.is_empty() {
        return AppScanResult::new(
            "claudecode",
            "not_found",
            "Claude Code 项目目录中没有 JSONL 会话记录",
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
            "claudecode",
            "not_found",
            "未找到可读取的 Claude Code JSONL 会话记录",
            source,
        );
    }

    let cached_files = store.get_file_cache("claudecode");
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
            "claudecode",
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
            "skipped_records": 0,
            "error_lines": 0,
        });
        return res;
    }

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
            let rec_type = obj.get("type").and_then(|v| v.as_str()).unwrap_or("");
            let role = msg.get("role").and_then(|v| v.as_str()).unwrap_or("");
            if rec_type != "assistant" && role != "assistant" {
                continue;
            }

            let input_tokens = safe_int_json(usage.get("input_tokens"));
            let cache_read = safe_int_json(usage.get("cache_read_input_tokens"));
            let cache_write = safe_int_json(usage.get("cache_creation_input_tokens"));
            let output_tokens = safe_int_json(usage.get("output_tokens"));
            // Anthropic/Claude 的 input_tokens 本身就是未缓存输入，不做减法。
            let components = input_tokens + cache_read + cache_write + output_tokens;
            let source_total = safe_int_json(usage.get("total_tokens"));
            let (total_tokens, unknown_tokens) = reconcile_total(components, source_total);
            if total_tokens <= 0 {
                skipped_records += 1;
                continue;
            }

            let mut session_id = json_truthy_string(obj.get("sessionId"));
            if session_id.trim().is_empty() {
                session_id = file_session_fallback.clone();
            }
            let session_id = session_id.trim().to_string();
            let mut request_id = json_truthy_string(obj.get("requestId"));
            if request_id.trim().is_empty() {
                request_id = json_truthy_string(msg.get("id"));
            }
            if request_id.trim().is_empty() {
                request_id = sha1_hex(&line).chars().take(20).collect();
            }
            let dedupe_material = format!("{}:{}", session_id, request_id.trim());
            let dedupe_hash: String = sha1_hex(&dedupe_material).chars().take(20).collect();
            let session_hash: String = sha1_hex(&session_id).chars().take(12).collect();
            let event_key = format!("claudecode:{}:{}", session_hash, dedupe_hash);

            let raw_model = json_truthy_string(msg.get("model"));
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
                ts = normalize_epoch_json(obj.get("ts"));
            }
            if ts <= 0 {
                ts = cf.mtime_sec;
            }
            let project = path_basename(
                obj.get("cwd")
                    .filter(|v| !v.is_null())
                    .and_then(|v| v.as_str()),
            );
            let sidechain = obj
                .get("isSidechain")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            let detail = if sidechain { "subagent" } else { "assistant_message" };

            let mut ev = UsageEvent::new(
                event_key.clone(),
                "claudecode",
                "projects_jsonl",
                ts,
                session_id,
            );
            ev.project = project;
            ev.model = model;
            ev.provider = Some("anthropic".to_string());
            ev.input_tokens = input_tokens;
            ev.cache_read_tokens = cache_read;
            ev.cache_write_tokens = cache_write;
            ev.output_tokens = output_tokens;
            ev.reasoning_tokens = 0;
            ev.unknown_tokens = unknown_tokens;
            ev.total_tokens = total_tokens;
            ev.calls = 1;
            ev.native_cost = None;
            ev.native_cost_currency = Some("USD".to_string());
            ev.measurement = "exact".to_string();
            ev.detail = Some(detail.to_string());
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
        detail.push_str(&format!("；合并流式更新 {} 条", duplicates_merged));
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

    let mut res = AppScanResult::new("claudecode", "ok", detail, source);
    res.events = events;
    res.skipped = skipped_records;
    res.changed_files = changed_files;
    res.extra = serde_json::json!({
        "files_total": current.len(),
        "files_changed": res.changed_files.len(),
        "files_cached": 0,
        "full_scan": true,
        "duplicates_merged": duplicates_merged,
        "skipped_records": skipped_records,
        "error_lines": error_lines,
    });
    res
}