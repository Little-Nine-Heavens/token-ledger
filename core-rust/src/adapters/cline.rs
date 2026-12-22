use crate::model::{
    env_path, normalize_epoch_json, safe_int_json, AppScanResult, ChangedFile, UsageEvent,
};
use serde_json::Value as JsonValue;
use sha1::{Digest, Sha1};
use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

const EXTENSIONS: [(&str, &str); 3] = [
    ("saoudrizwan.claude-dev", "cline"),
    ("rooveterinaryinc.roo-cline", "roo-code"),
    ("kilocode.kilo-code", "kilo-code"),
];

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

fn storage_roots(home: &str) -> Vec<PathBuf> {
    if let Some(env_root) = env_path("CLINE_STORAGE_DIR", home) {
        return vec![env_root];
    }
    let mut roots: Vec<PathBuf> = Vec::new();
    if let Ok(appdata) = std::env::var("APPDATA") {
        let trimmed = appdata.trim();
        if !trimmed.is_empty() {
            roots.push(
                Path::new(trimmed)
                    .join("Code")
                    .join("User")
                    .join("globalStorage"),
            );
        }
    }
    roots.push(
        Path::new(home)
            .join("AppData")
            .join("Roaming")
            .join("Code")
            .join("User")
            .join("globalStorage"),
    );
    roots.push(
        Path::new(home)
            .join("Library")
            .join("Application Support")
            .join("Code")
            .join("User")
            .join("globalStorage"),
    );
    roots.push(
        Path::new(home)
            .join(".config")
            .join("Code")
            .join("User")
            .join("globalStorage"),
    );
    let mut seen: HashSet<String> = HashSet::new();
    let mut out = Vec::new();
    for r in roots {
        let key = r.to_string_lossy().to_lowercase();
        if seen.insert(key) {
            out.push(r);
        }
    }
    out
}

fn label_for_ext(ext_id: &str) -> Option<&'static str> {
    EXTENSIONS
        .iter()
        .find(|(ext, _)| *ext == ext_id)
        .map(|(_, label)| *label)
}

fn discover(home: &str) -> (Vec<(PathBuf, &'static str, PathBuf)>, String) {
    let env_override = std::env::var("CLINE_STORAGE_DIR")
        .ok()
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false);
    let roots = storage_roots(home);
    let mut found: Vec<(PathBuf, &'static str, PathBuf)> = Vec::new();
    let mut seen_files: HashSet<String> = HashSet::new();
    for root in &roots {
        let mut candidate_dirs: Vec<(PathBuf, &'static str)> = Vec::new();
        let root_name = root
            .file_name()
            .map(|s| s.to_string_lossy().to_string())
            .unwrap_or_default();
        if let Some(label) = label_for_ext(&root_name) {
            let tasks = root.join("tasks");
            if tasks.is_dir() {
                candidate_dirs.push((tasks, label));
            }
        } else {
            for (ext_id, label) in EXTENSIONS {
                let tasks_dir = root.join(ext_id).join("tasks");
                if tasks_dir.is_dir() {
                    candidate_dirs.push((tasks_dir, label));
                }
            }
            if root_name == "tasks" && root.is_dir() {
                candidate_dirs.push((root.clone(), "cline"));
            }
        }
        for (tasks_dir, label) in candidate_dirs {
            let Ok(entries) = fs::read_dir(&tasks_dir) else {
                continue;
            };
            let mut ui_files: Vec<PathBuf> = Vec::new();
            for entry in entries.flatten() {
                let p = entry.path();
                if p.is_dir() {
                    let ui = p.join("ui_messages.json");
                    if ui.is_file() {
                        ui_files.push(ui);
                    }
                }
            }
            ui_files.sort_by(|a, b| a.to_string_lossy().cmp(&b.to_string_lossy()));
            for path in ui_files {
                let key = clean_path_key(&path);
                if seen_files.insert(key) {
                    found.push((path, label, root.clone()));
                }
            }
        }
    }
    found.sort_by(|a, b| {
        (a.1, a.0.to_string_lossy().to_string())
            .cmp(&(b.1, b.0.to_string_lossy().to_string()))
    });
    let source = if env_override {
        roots
            .first()
            .map(|p| p.to_string_lossy().to_string())
            .unwrap_or_default()
    } else if let Some(first) = found.first() {
        first.2.to_string_lossy().to_string()
    } else {
        roots
            .first()
            .map(|p| p.to_string_lossy().to_string())
            .unwrap_or_default()
    };
    (found, source)
}

fn parse_cost(v: Option<&JsonValue>) -> Option<f64> {
    match v? {
        JsonValue::Number(n) => n.as_f64().filter(|x| x.is_finite() && *x >= 0.0),
        JsonValue::String(s) => s
            .trim()
            .parse::<f64>()
            .ok()
            .filter(|x| x.is_finite() && *x >= 0.0),
        _ => None,
    }
}

pub fn scan(home: &str, store: &crate::db::Store) -> AppScanResult {
    let (discovered, source) = discover(home);
    if discovered.is_empty() {
        return AppScanResult::new(
            "cline",
            "not_found",
            "未找到 Cline / Roo Code / Kilo Code 的本地任务记录",
            source,
        );
    }

    struct CurrentFile {
        path: PathBuf,
        path_key: String,
        mtime_ns: i64,
        size: i64,
        mtime_sec: i64,
        label: &'static str,
    }
    let mut current: Vec<CurrentFile> = Vec::new();
    for (path, label, _root) in &discovered {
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
            label,
        });
    }
    if current.is_empty() {
        return AppScanResult::new(
            "cline",
            "not_found",
            "未找到可读取的 Cline 系任务记录",
            source,
        );
    }
    let mut sources: Vec<&str> = current.iter().map(|f| f.label).collect();
    sources.sort();
    sources.dedup();

    let cached_files = store.get_file_cache("cline");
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
            "cline",
            "ok",
            format!("{} 个任务文件未变化，使用本地缓存", current.len()),
            source,
        );
        res.extra = serde_json::json!({
            "files_total": current.len(),
            "files_changed": 0,
            "files_cached": current.len(),
            "full_scan": false,
            "duplicates_merged": 0,
            "skipped_records": 0,
            "error_files": 0,
            "sources": sources,
        });
        return res;
    }

    let mut events_by_key: HashMap<String, UsageEvent> = HashMap::new();
    let mut changed_files: Vec<ChangedFile> = Vec::new();
    let mut duplicates_merged = 0i64;
    let mut skipped_records = 0i64;
    let mut error_files = 0i64;

    for cf in &current {
        let fallback_ts = cf.mtime_sec;
        let task_id = cf
            .path
            .parent()
            .and_then(|p| p.file_name())
            .map(|s| s.to_string_lossy().to_string())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "unknown-task".to_string());
        let task_hash: String = sha1_hex(&task_id).chars().take(12).collect();
        let text = match fs::read_to_string(&cf.path) {
            Ok(t) => t,
            Err(_) => {
                error_files += 1;
                continue;
            }
        };
        let val: JsonValue = match serde_json::from_str(&text) {
            Ok(v) => v,
            Err(_) => {
                error_files += 1;
                continue;
            }
        };
        let Some(arr) = val.as_array() else {
            error_files += 1;
            continue;
        };
        let mut file_events = 0i64;
        for (idx, entry) in arr.iter().enumerate() {
            let Some(obj) = entry.as_object() else {
                continue;
            };
            if obj.get("say").and_then(|v| v.as_str()) != Some("api_req_started") {
                continue;
            }
            let Some(raw_text) = obj.get("text") else {
                continue;
            };
            let parsed_payload: Option<JsonValue> = match raw_text {
                JsonValue::Object(_) => Some(raw_text.clone()),
                JsonValue::String(s) => match serde_json::from_str::<JsonValue>(s) {
                    Ok(v) => Some(v),
                    Err(_) => {
                        skipped_records += 1;
                        continue;
                    }
                },
                _ => None,
            };
            let Some(payload_val) = parsed_payload else {
                continue;
            };
            let Some(payload) = payload_val.as_object() else {
                continue;
            };
            let input_tokens = safe_int_json(payload.get("tokensIn"));
            let output_tokens = safe_int_json(payload.get("tokensOut"));
            let cache_read = safe_int_json(payload.get("cacheReads"));
            let cache_write = safe_int_json(payload.get("cacheWrites"));
            let total_tokens = input_tokens + cache_read + cache_write + output_tokens;
            if total_tokens <= 0 {
                skipped_records += 1;
                continue;
            }
            let native_cost = parse_cost(payload.get("cost"));
            let mut ts = normalize_epoch_json(obj.get("ts"));
            if ts <= 0 {
                ts = normalize_epoch_json(payload.get("ts"));
            }
            if ts <= 0 {
                ts = fallback_ts;
            }
            let event_key = format!("cline:{}:{}:{}", cf.label, task_hash, idx);
            let mut ev = UsageEvent::new(
                event_key.clone(),
                "cline",
                "tasks_ui_messages",
                ts,
                task_id.clone(),
            );
            ev.project = None;
            ev.model = "未知模型".to_string();
            ev.provider = Some(cf.label.to_string());
            ev.input_tokens = input_tokens;
            ev.cache_read_tokens = cache_read;
            ev.cache_write_tokens = cache_write;
            ev.output_tokens = output_tokens;
            ev.reasoning_tokens = 0;
            ev.unknown_tokens = 0;
            ev.total_tokens = total_tokens;
            ev.calls = 1;
            ev.native_cost = native_cost;
            ev.native_cost_currency = Some("USD".to_string());
            ev.measurement = "exact".to_string();
            ev.detail = Some(cf.label.to_string());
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
        changed_files.push(ChangedFile {
            path: cf.path_key.clone(),
            mtime_ns: cf.mtime_ns,
            size: cf.size,
            event_count: file_events,
        });
    }

    let events: Vec<UsageEvent> = events_by_key.into_values().collect();
    let mut detail = format!(
        "全量重扫 {} 个任务文件，{} 条 API 请求记录",
        changed_files.len(),
        events.len()
    );
    if !cached_files.is_empty() {
        detail.push_str("（任务记录有变化，已按当前文件重新汇总）");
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
            detail.push_str(&format!("；清理 {} 个已不存在的任务文件", removed));
        }
    }

    let mut res = AppScanResult::new("cline", "ok", detail, source);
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
        "error_files": error_files,
        "sources": sources,
    });
    res
}