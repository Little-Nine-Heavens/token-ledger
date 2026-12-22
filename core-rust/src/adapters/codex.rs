use crate::db::table_columns;
use crate::model::{
    date_from_ts, env_path, normalize_epoch_json, normalize_epoch_value, path_basename,
    reconcile_total, safe_int_value, sql_scalar_to_string, sql_truthy_string, AppScanResult,
    UsageEvent,
};
use rusqlite::types::Value as SqlValue;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value as JsonValue};
use sha1::{Digest, Sha1};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs::{self, File};
use std::io::{BufRead, BufReader, Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicI64, AtomicUsize, Ordering};
use std::sync::Mutex;
use std::thread;
use std::time::UNIX_EPOCH;

const WANTED: [&str; 10] = [
    "id",
    "created_at",
    "created_at_ms",
    "updated_at",
    "updated_at_ms",
    "model",
    "model_provider",
    "tokens_used",
    "cwd",
    "thread_source",
];

const ROLLOUT_CACHE_VERSION: i64 = 2;

#[derive(Clone)]
struct Rec {
    rid: String,
    ts: i64,
    model: String,
    input: i64,
    cache_read: i64,
    cache_write: i64,
    output: i64,
    reasoning: i64,
    total: i64,
}

impl Rec {
    fn to_json(&self) -> JsonValue {
        json!([
            self.rid,
            self.ts,
            self.model,
            self.input,
            self.cache_read,
            self.cache_write,
            self.output,
            self.reasoning,
            self.total
        ])
    }

    fn from_json(v: &JsonValue) -> Option<Self> {
        let arr = v.as_array()?;
        if arr.len() != 9 {
            return None;
        }
        let rid = arr[0].as_str()?.to_string();
        if rid.is_empty() {
            return None;
        }
        Some(Self {
            rid,
            ts: arr[1].as_i64().unwrap_or(0),
            model: arr[2].as_str().unwrap_or("").to_string(),
            input: arr[3].as_i64().unwrap_or(0).max(0),
            cache_read: arr[4].as_i64().unwrap_or(0).max(0),
            cache_write: arr[5].as_i64().unwrap_or(0).max(0),
            output: arr[6].as_i64().unwrap_or(0).max(0),
            reasoning: arr[7].as_i64().unwrap_or(0).max(0),
            total: arr[8].as_i64().unwrap_or(0).max(0),
        })
    }
}

#[derive(Clone)]
struct Legacy {
    ts: i64,
    model: String,
    input: i64,
    cache_read: i64,
    cache_write: i64,
    output: i64,
    reasoning: i64,
    total: i64,
}

impl Legacy {
    fn to_json(&self) -> JsonValue {
        json!([
            self.ts,
            self.model,
            self.input,
            self.cache_read,
            self.cache_write,
            self.output,
            self.reasoning,
            self.total
        ])
    }

    fn from_json(v: &JsonValue) -> Option<Self> {
        let arr = v.as_array()?;
        if arr.len() != 8 {
            return None;
        }
        Some(Self {
            ts: arr[0].as_i64().unwrap_or(0),
            model: arr[1].as_str().unwrap_or("").to_string(),
            input: arr[2].as_i64().unwrap_or(0).max(0),
            cache_read: arr[3].as_i64().unwrap_or(0).max(0),
            cache_write: arr[4].as_i64().unwrap_or(0).max(0),
            output: arr[5].as_i64().unwrap_or(0).max(0),
            reasoning: arr[6].as_i64().unwrap_or(0).max(0),
            total: arr[7].as_i64().unwrap_or(0).max(0),
        })
    }
}

#[derive(Clone)]
struct Meta {
    project: Option<String>,
    model: String,
    model_provider: String,
    thread_source: String,
    ts: i64,
}

impl Default for Meta {
    fn default() -> Self {
        Self {
            project: None,
            model: String::new(),
            model_provider: "openai".to_string(),
            thread_source: String::new(),
            ts: 0,
        }
    }
}

impl Meta {
    fn to_json(&self) -> JsonValue {
        json!({
            "project": self.project,
            "model": self.model,
            "model_provider": self.model_provider,
            "thread_source": self.thread_source,
            "ts": self.ts,
        })
    }

    fn from_json(v: &JsonValue) -> Self {
        let mut meta = Self::default();
        if let Some(obj) = v.as_object() {
            meta.project = obj
                .get("project")
                .and_then(JsonValue::as_str)
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string());
            meta.model = obj
                .get("model")
                .and_then(JsonValue::as_str)
                .unwrap_or("")
                .to_string();
            let provider = obj
                .get("model_provider")
                .and_then(JsonValue::as_str)
                .unwrap_or("");
            if !provider.is_empty() {
                meta.model_provider = provider.to_string();
            }
            meta.thread_source = obj
                .get("thread_source")
                .and_then(JsonValue::as_str)
                .unwrap_or("")
                .to_string();
            meta.ts = obj.get("ts").map(json_int).unwrap_or(0);
        }
        meta
    }
}

#[derive(Clone)]
struct RolloutSummary {
    tid: String,
    size: i64,
    mtime_ns: i64,
    records: Vec<Rec>,
    legacy: Option<Legacy>,
    meta: Meta,
}

impl RolloutSummary {
    fn to_json(&self) -> JsonValue {
        json!({
            "tid": self.tid,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "records": self.records.iter().map(|r| r.to_json()).collect::<Vec<_>>(),
            "legacy": self.legacy.as_ref().map(|l| l.to_json()),
            "meta": self.meta.to_json(),
        })
    }

    fn from_json(v: &JsonValue) -> Option<Self> {
        let tid = v.get("tid")?.as_str()?.to_string();
        let size = v.get("size")?.as_i64()?;
        let mtime_ns = v.get("mtime_ns")?.as_i64()?;
        let arr = v.get("records")?.as_array()?;
        let mut records = Vec::with_capacity(arr.len());
        for item in arr {
            if let Some(rec) = Rec::from_json(item) {
                records.push(rec);
            }
        }
        let legacy = v
            .get("legacy")
            .filter(|x| !x.is_null())
            .and_then(Legacy::from_json);
        let meta = v.get("meta").map(Meta::from_json).unwrap_or_default();
        Some(Self {
            tid,
            size,
            mtime_ns,
            records,
            legacy,
            meta,
        })
    }
}

#[derive(Default)]
struct RolloutStats {
    files: i64,
    files_parsed: i64,
    files_cached: i64,
    parse_errors: i64,
    compressed_files: i64,
    no_record_files: i64,
}

#[derive(Clone)]
struct Bucket {
    ts: i64,
    input: i64,
    cache_read: i64,
    cache_write: i64,
    output: i64,
    reasoning: i64,
    total: i64,
    calls: i64,
}

impl Bucket {
    fn new(ts: i64) -> Self {
        Self {
            ts,
            input: 0,
            cache_read: 0,
            cache_write: 0,
            output: 0,
            reasoning: 0,
            total: 0,
            calls: 0,
        }
    }
}

struct Merged {
    exact: BTreeMap<(String, String), Bucket>,
    legacy: BTreeMap<(String, String), Bucket>,
    total: i64,
    calls: i64,
    duplicate_records: i64,
    meta: Meta,
}

fn plan_type_label(plan_type: &str) -> String {
    match plan_type {
        "plus" => "ChatGPT Plus".to_string(),
        "pro" => "ChatGPT Pro".to_string(),
        "team" => "ChatGPT Team".to_string(),
        "business" => "ChatGPT Business".to_string(),
        "enterprise" => "ChatGPT Enterprise".to_string(),
        "edu" => "ChatGPT Edu".to_string(),
        "free" => "ChatGPT Free".to_string(),
        other => other.to_string(),
    }
}

fn parse_plan_type_tail(tail: &str) -> Option<String> {
    let mut end = tail.len();
    while end > 0 {
        let Some(pos) = tail[..end].rfind("\"plan_type\"") else {
            return None;
        };
        let rest = &tail[pos + "\"plan_type\"".len()..];
        let bytes = rest.as_bytes();
        let mut i = 0usize;
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i < bytes.len() && bytes[i] == b':' {
            i += 1;
            while i < bytes.len() && bytes[i].is_ascii_whitespace() {
                i += 1;
            }
            if i < bytes.len() && bytes[i] == b'"' {
                i += 1;
                let start = i;
                while i < bytes.len()
                    && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_' || bytes[i] == b'-')
                {
                    i += 1;
                }
                if i < bytes.len() && bytes[i] == b'"' && i > start && (i - start) <= 32 {
                    return Some(rest[start..i].to_ascii_lowercase());
                }
            }
        }
        end = pos;
    }
    None
}

pub fn detect_plan_type(sessions_dir: &Path) -> Option<String> {
    if !sessions_dir.exists() || !sessions_dir.is_dir() {
        return None;
    }
    let mut candidates: Vec<(u128, PathBuf)> = Vec::new();
    collect_jsonl(sessions_dir, &mut candidates);
    candidates.sort_by(|a, b| b.0.cmp(&a.0));
    for (_, path) in candidates.into_iter().take(5) {
        let Ok(meta) = fs::metadata(&path) else {
            continue;
        };
        let size = meta.len();
        let Ok(mut fh) = File::open(&path) else {
            continue;
        };
        let tail_bytes: u64 = 512 * 1024;
        let start = size.saturating_sub(tail_bytes);
        if fh.seek(SeekFrom::Start(start)).is_err() {
            continue;
        }
        let mut buf = Vec::new();
        if fh.read_to_end(&mut buf).is_err() {
            continue;
        }
        let text = String::from_utf8_lossy(&buf);
        if let Some(plan) = parse_plan_type_tail(&text) {
            return Some(plan);
        }
    }
    None
}

fn collect_jsonl(dir: &Path, out: &mut Vec<(u128, PathBuf)>) {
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
            if let Ok(meta) = fs::metadata(&path) {
                let mtime_ns = meta
                    .modified()
                    .ok()
                    .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                    .map(|d| d.as_nanos())
                    .unwrap_or(0);
                out.push((mtime_ns, path));
            }
        }
    }
}

// ------------------------------------------------------------ rollout parsing

fn is_rollout_name(name: &str) -> bool {
    !name.contains(".repaired") && (name.ends_with(".jsonl") || name.ends_with(".jsonl.zst"))
}

fn rollout_thread_id(path: &Path) -> Option<String> {
    let name = path.file_name()?.to_str()?;
    let bytes = name.as_bytes();
    if bytes.len() < 65 || !name.starts_with("rollout-") || !bytes[..64].is_ascii() {
        return None;
    }
    let candidate = &name[28..64];
    let cb = candidate.as_bytes();
    for (i, &b) in cb.iter().enumerate() {
        match i {
            8 | 13 | 18 | 23 => {
                if b != b'-' {
                    return None;
                }
            }
            _ => {
                if !b.is_ascii_hexdigit() {
                    return None;
                }
            }
        }
    }
    if !matches!(bytes.get(64), Some(b'.') | Some(b'_')) {
        return None;
    }
    Some(candidate.to_ascii_lowercase())
}

fn collect_rollout_paths_in(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let Ok(ft) = entry.file_type() else {
            continue;
        };
        if ft.is_dir() {
            collect_rollout_paths_in(&path, out);
        } else if let Some(name) = path.file_name().and_then(|s| s.to_str()) {
            if is_rollout_name(name) {
                out.push(path);
            }
        }
    }
}

fn collect_rollout_files(sessions_dir: &Path) -> Vec<PathBuf> {
    let mut roots: Vec<PathBuf> = Vec::new();
    if sessions_dir.is_dir() {
        roots.push(sessions_dir.to_path_buf());
    }
    if let Some(archive) = sessions_dir.parent().map(|p| p.join("archived_sessions")) {
        if archive.is_dir() && archive != sessions_dir {
            roots.push(archive);
        }
    }
    let mut out: Vec<PathBuf> = Vec::new();
    for root in &roots {
        collect_rollout_paths_in(root, &mut out);
    }
    out.sort();
    out.dedup();
    out
}

fn file_mtime_ns(meta: &fs::Metadata) -> i64 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos().min(i64::MAX as u128) as i64)
        .unwrap_or(0)
}

fn json_int(v: &JsonValue) -> i64 {
    if let Some(i) = v.as_i64() {
        return i.max(0);
    }
    if let Some(u) = v.as_u64() {
        return u.min(i64::MAX as u64) as i64;
    }
    if let Some(f) = v.as_f64() {
        return if f > 0.0 { f as i64 } else { 0 };
    }
    if let Some(s) = v.as_str() {
        let t = s.trim();
        if let Ok(i) = t.parse::<i64>() {
            return i.max(0);
        }
        if let Ok(f) = t.parse::<f64>() {
            return if f > 0.0 { f as i64 } else { 0 };
        }
    }
    0
}

fn get_json_int(obj: &JsonValue, key: &str) -> i64 {
    obj.get(key).map(json_int).unwrap_or(0)
}

fn first_json_int(obj: &JsonValue, keys: &[&str]) -> i64 {
    for key in keys {
        if let Some(v) = obj.get(*key) {
            if !v.is_null() {
                return json_int(v);
            }
        }
    }
    0
}

fn json_str_trimmed(obj: &JsonValue, key: &str) -> String {
    obj.get(key)
        .and_then(JsonValue::as_str)
        .map(|s| s.trim().to_string())
        .unwrap_or_default()
}

fn sha1_hex(value: &str) -> String {
    let mut hasher = Sha1::new();
    hasher.update(value.as_bytes());
    let digest = hasher.finalize();
    let mut out = String::with_capacity(40);
    for b in digest.iter() {
        out.push_str(&format!("{:02x}", b));
    }
    out
}

/// 返回 (未缓存输入, 缓存读, 缓存写, 输出, 推理, 总量)。
fn parse_usage(usage: &JsonValue) -> Option<(i64, i64, i64, i64, i64, i64)> {
    if !usage.is_object() {
        return None;
    }
    let input_total = first_json_int(usage, &["input_tokens", "input"]);
    let cache_read = first_json_int(
        usage,
        &[
            "cached_input_tokens",
            "cache_read_input_tokens",
            "cache_read_tokens",
        ],
    );
    let cache_write = first_json_int(
        usage,
        &["cache_write_input_tokens", "cache_write_tokens"],
    );
    let output = first_json_int(usage, &["output_tokens", "output"]);
    let reasoning = first_json_int(usage, &["reasoning_output_tokens", "reasoning_tokens"]);
    let uncached_input = (input_total - cache_read).max(0);
    let components = uncached_input + cache_read + cache_write + output;
    let raw_total = usage.get("total_tokens").filter(|v| !v.is_null());
    let source_total = raw_total.map(json_int).unwrap_or(0);
    let (total, _unknown) = reconcile_total(components, source_total);
    if total <= 0 {
        return None;
    }
    Some((uncached_input, cache_read, cache_write, output, reasoning, total))
}

fn parse_usage_or_total(usage: &JsonValue) -> Option<(i64, i64, i64, i64, i64, i64)> {
    if let Some(parsed) = parse_usage(usage) {
        return Some(parsed);
    }
    if usage.is_object() {
        let total = get_json_int(usage, "total_tokens");
        if total > 0 {
            return Some((0, 0, 0, 0, 0, total));
        }
    }
    None
}

fn line_has_marker(line: &[u8]) -> bool {
    for marker in [
        b"\"token_usage_record\"" as &[u8],
        b"\"token_count\"" as &[u8],
        b"\"session_meta\"" as &[u8],
        b"\"turn_context\"" as &[u8],
        b"\"thread_settings\"" as &[u8],
    ] {
        if memchr::memmem::find(line, marker).is_some() {
            return true;
        }
    }
    false
}

fn parse_rollout_summary(path: &Path, tid: &str) -> Result<RolloutSummary, String> {
    let meta_fs = fs::metadata(path).map_err(|e| e.to_string())?;
    let size = meta_fs.len().min(i64::MAX as u64) as i64;
    let mtime_ns = file_mtime_ns(&meta_fs);
    let mtime_s = (mtime_ns / 1_000_000_000).max(0);
    let file = File::open(path).map_err(|e| e.to_string())?;
    let is_zst = path
        .file_name()
        .and_then(|s| s.to_str())
        .map(|s| s.ends_with(".jsonl.zst"))
        .unwrap_or(false);
    let mut reader: Box<dyn BufRead> = if is_zst {
        let decoder = zstd::stream::read::Decoder::new(file).map_err(|e| e.to_string())?;
        Box::new(BufReader::with_capacity(1 << 20, decoder))
    } else {
        Box::new(BufReader::with_capacity(1 << 20, file))
    };
    let mut line: Vec<u8> = Vec::with_capacity(8192);
    let mut current_model = String::new();
    let mut meta = Meta::default();
    let mut meta_ts = 0i64;
    let mut last_ts = 0i64;
    let mut records: Vec<Rec> = Vec::new();
    let mut record_idx: HashMap<String, usize> = HashMap::new();
    let mut fallback_seq = 0i64;
    let mut last_tc: Option<Legacy> = None;
    let file_name = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("rollout")
        .to_string();

    loop {
        line.clear();
        let n = reader.read_until(b'\n', &mut line).map_err(|e| e.to_string())?;
        if n == 0 {
            break;
        }
        if !line_has_marker(&line) {
            continue;
        }
        let text = String::from_utf8_lossy(&line);
        let Ok(obj) = serde_json::from_str::<JsonValue>(&text) else {
            continue;
        };
        let Some(line_type) = obj.get("type").and_then(JsonValue::as_str) else {
            continue;
        };
        let Some(payload) = obj.get("payload").filter(|p| p.is_object()) else {
            continue;
        };
        let ts = normalize_epoch_json(obj.get("timestamp"));
        if ts > 0 {
            last_ts = ts;
        }
        match line_type {
            "session_meta" => {
                if let Some(cwd) = payload.get("cwd").and_then(JsonValue::as_str) {
                    if meta.project.is_none() {
                        meta.project = path_basename(Some(cwd));
                    }
                }
                let m = json_str_trimmed(payload, "model");
                if !m.is_empty() && meta.model.is_empty() {
                    meta.model = m.clone();
                    if current_model.is_empty() {
                        current_model = m;
                    }
                }
                let prov = json_str_trimmed(payload, "model_provider");
                if !prov.is_empty() {
                    meta.model_provider = prov;
                }
                let source = json_str_trimmed(payload, "thread_source");
                if !source.is_empty() {
                    meta.thread_source = source;
                } else {
                    let source = json_str_trimmed(payload, "source");
                    if !source.is_empty() {
                        meta.thread_source = source;
                    }
                }
                let payload_ts = normalize_epoch_json(payload.get("timestamp"));
                let ts_meta = if payload_ts > 0 { payload_ts } else { ts };
                if ts_meta > 0 && (meta_ts == 0 || ts_meta < meta_ts) {
                    meta_ts = ts_meta;
                }
            }
            "turn_context" => {
                let m = json_str_trimmed(payload, "model");
                if !m.is_empty() {
                    current_model = m.clone();
                    if meta.model.is_empty() {
                        meta.model = m;
                    }
                }
                if let Some(cwd) = payload.get("cwd").and_then(JsonValue::as_str) {
                    if meta.project.is_none() {
                        meta.project = path_basename(Some(cwd));
                    }
                }
            }
            "token_usage_record" => {
                if let Some(tid2) = payload.get("thread_id").and_then(JsonValue::as_str) {
                    if !tid2.is_empty() && !tid2.eq_ignore_ascii_case(tid) {
                        continue;
                    }
                }
                let rid = payload
                    .get("response_id")
                    .and_then(JsonValue::as_str)
                    .unwrap_or("");
                let rid_hash = if rid.is_empty() {
                    fallback_seq += 1;
                    sha1_hex(&format!("{}|#{}|{}", tid, fallback_seq, file_name))
                } else {
                    sha1_hex(&format!("{}|{}", tid, rid))
                };
                let Some(usage) = payload.get("usage") else {
                    continue;
                };
                let Some((uncached, cr, cw, out, reasoning, total)) = parse_usage(usage) else {
                    continue;
                };
                let mut rec_model = json_str_trimmed(payload, "model");
                if rec_model.is_empty() {
                    rec_model = current_model.clone();
                }
                let mut rec_ts = if ts > 0 { ts } else { last_ts };
                if rec_ts <= 0 {
                    rec_ts = mtime_s;
                }
                let record = Rec {
                    rid: rid_hash.clone(),
                    ts: rec_ts,
                    model: rec_model,
                    input: uncached,
                    cache_read: cr,
                    cache_write: cw,
                    output: out,
                    reasoning,
                    total,
                };
                if let Some(&idx) = record_idx.get(&rid_hash) {
                    if record.total > records[idx].total {
                        records[idx] = record;
                    }
                } else {
                    record_idx.insert(rid_hash, records.len());
                    records.push(record);
                }
            }
            "event_msg" => match payload.get("type").and_then(JsonValue::as_str) {
                Some("token_count") => {
                    if let Some(total_usage) = payload
                        .get("info")
                        .and_then(|info| info.get("total_token_usage"))
                    {
                        if let Some((uncached, cr, cw, out, reasoning, total)) =
                            parse_usage_or_total(total_usage)
                        {
                            let mut tc_ts = if ts > 0 { ts } else { last_ts };
                            if tc_ts <= 0 {
                                tc_ts = mtime_s;
                            }
                            last_tc = Some(Legacy {
                                ts: tc_ts,
                                model: current_model.clone(),
                                input: uncached,
                                cache_read: cr,
                                cache_write: cw,
                                output: out,
                                reasoning,
                                total,
                            });
                        }
                    }
                }
                Some("thread_settings") => {
                    if let Some(settings) = payload.get("thread_settings") {
                        let m = json_str_trimmed(settings, "model");
                        if !m.is_empty() {
                            current_model = m.clone();
                            if meta.model.is_empty() {
                                meta.model = m;
                            }
                        }
                    }
                }
                _ => {}
            },
            _ => {}
        }
    }

    if records.is_empty() {
        // 旧格式只有 token_count：保留最后一次累计值，作为线程级汇总事件。
    }
    let legacy = if records.is_empty() { last_tc } else { None };
    meta.ts = if meta_ts > 0 {
        meta_ts
    } else if last_ts > 0 {
        last_ts
    } else {
        mtime_s
    };
    Ok(RolloutSummary {
        tid: tid.to_string(),
        size,
        mtime_ns,
        records,
        legacy,
        meta,
    })
}

fn load_rollout_cache(path: &Path) -> HashMap<String, RolloutSummary> {
    let mut out = HashMap::new();
    let Ok(text) = fs::read_to_string(path) else {
        return out;
    };
    let Ok(v) = serde_json::from_str::<JsonValue>(&text) else {
        return out;
    };
    if v.get("version").and_then(JsonValue::as_i64) != Some(ROLLOUT_CACHE_VERSION) {
        return out;
    }
    let Some(files) = v.get("files").and_then(JsonValue::as_object) else {
        return out;
    };
    for (key, val) in files {
        let Some(tid) = rollout_thread_id(Path::new(key)) else {
            continue;
        };
        let Some(summary) = RolloutSummary::from_json(val) else {
            continue;
        };
        if summary.tid.eq_ignore_ascii_case(&tid) {
            out.insert(key.clone(), summary);
        }
    }
    out
}

fn save_rollout_cache(path: &Path, files: &HashMap<String, RolloutSummary>) {
    let Some(parent) = path.parent() else {
        return;
    };
    if fs::create_dir_all(parent).is_err() {
        return;
    }
    let mut map = serde_json::Map::new();
    for (key, value) in files {
        map.insert(key.clone(), value.to_json());
    }
    let payload = json!({"version": ROLLOUT_CACHE_VERSION, "files": map});
    let Ok(text) = serde_json::to_string(&payload) else {
        return;
    };
    let file_name = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("codex_rollout_index.json");
    let tmp = path.with_file_name(format!("{}.tmp", file_name));
    if fs::write(&tmp, text).is_err() {
        return;
    }
    if fs::rename(&tmp, path).is_err() {
        let _ = fs::remove_file(path);
        let _ = fs::rename(&tmp, path);
    }
}

fn scan_rollouts(
    sessions_dir: &Path,
    cache_path: Option<&Path>,
) -> (HashMap<String, Vec<RolloutSummary>>, RolloutStats) {
    let paths = collect_rollout_files(sessions_dir);
    let old_cache = cache_path.map(load_rollout_cache).unwrap_or_default();
    let mut new_cache: HashMap<String, RolloutSummary> = HashMap::new();
    let mut stats = RolloutStats::default();
    let mut pending: Vec<(String, PathBuf, String)> = Vec::new();
    let mut summaries: Vec<RolloutSummary> = Vec::new();

    for path in paths {
        let Some(tid) = rollout_thread_id(&path) else {
            continue;
        };
        let Ok(meta) = fs::metadata(&path) else {
            continue;
        };
        let size = meta.len().min(i64::MAX as u64) as i64;
        let mtime_ns = file_mtime_ns(&meta);
        let key = path.to_string_lossy().to_string();
        stats.files += 1;
        if path
            .file_name()
            .and_then(|s| s.to_str())
            .map(|s| s.ends_with(".jsonl.zst"))
            .unwrap_or(false)
        {
            stats.compressed_files += 1;
        }
        if let Some(entry) = old_cache.get(&key) {
            if entry.tid.eq_ignore_ascii_case(&tid) && entry.size == size && entry.mtime_ns == mtime_ns {
                new_cache.insert(key, entry.clone());
                summaries.push(entry.clone());
                stats.files_cached += 1;
                continue;
            }
        }
        pending.push((key, path, tid));
    }

    if !pending.is_empty() {
        let results: Mutex<Vec<(String, RolloutSummary)>> = Mutex::new(Vec::new());
        let errors = AtomicI64::new(0);
        let next = AtomicUsize::new(0);
        let workers = thread::available_parallelism()
            .map(|n| n.get())
            .unwrap_or(4)
            .clamp(1, 8)
            .min(pending.len());
        thread::scope(|scope| {
            for _ in 0..workers {
                scope.spawn(|| loop {
                    let idx = next.fetch_add(1, Ordering::Relaxed);
                    if idx >= pending.len() {
                        break;
                    }
                    let (key, path, tid) = &pending[idx];
                    match parse_rollout_summary(path, tid) {
                        Ok(summary) => {
                            if let Ok(mut guard) = results.lock() {
                                guard.push((key.clone(), summary));
                            }
                        }
                        Err(_) => {
                            errors.fetch_add(1, Ordering::Relaxed);
                        }
                    }
                });
            }
        });
        for (key, summary) in results.into_inner().unwrap_or_default() {
            stats.files_parsed += 1;
            new_cache.insert(key, summary.clone());
            summaries.push(summary);
        }
        stats.parse_errors += errors.load(Ordering::Relaxed);
    }

    if let Some(cache_file) = cache_path {
        if !pending.is_empty() || new_cache.len() != old_cache.len() {
            save_rollout_cache(cache_file, &new_cache);
        }
    }

    let mut by_tid: HashMap<String, Vec<RolloutSummary>> = HashMap::new();
    for summary in summaries {
        if summary.records.is_empty() && summary.legacy.is_some() {
            stats.no_record_files += 1;
        }
        by_tid
            .entry(summary.tid.to_ascii_lowercase())
            .or_default()
            .push(summary);
    }
    (by_tid, stats)
}

fn merge_rollouts(entries: &[RolloutSummary], fallback_model: &str) -> Merged {
    let mut unique: HashMap<String, Rec> = HashMap::new();
    let mut duplicate_records = 0i64;
    let mut legacy_rows: Vec<Legacy> = Vec::new();
    let mut meta = Meta::default();
    for entry in entries {
        if meta.project.is_none() && entry.meta.project.is_some() {
            meta.project = entry.meta.project.clone();
        }
        if meta.model.is_empty() && !entry.meta.model.is_empty() {
            meta.model = entry.meta.model.clone();
        }
        if !entry.meta.model_provider.is_empty() {
            meta.model_provider = entry.meta.model_provider.clone();
        }
        if meta.thread_source.is_empty() && !entry.meta.thread_source.is_empty() {
            meta.thread_source = entry.meta.thread_source.clone();
        }
        if entry.meta.ts > meta.ts {
            meta.ts = entry.meta.ts;
        }
        for rec in &entry.records {
            if let Some(prev) = unique.get(&rec.rid) {
                duplicate_records += 1;
                if rec.total > prev.total {
                    unique.insert(rec.rid.clone(), rec.clone());
                }
            } else {
                unique.insert(rec.rid.clone(), rec.clone());
            }
        }
        if let Some(leg) = &entry.legacy {
            legacy_rows.push(leg.clone());
        }
    }

    let model_for = |value: &str| -> String {
        if !value.is_empty() {
            value.to_string()
        } else if !fallback_model.is_empty() {
            fallback_model.to_string()
        } else if !meta.model.is_empty() {
            meta.model.clone()
        } else {
            "未知模型".to_string()
        }
    };

    let mut exact: BTreeMap<(String, String), Bucket> = BTreeMap::new();
    for rec in unique.values() {
        let key = (date_from_ts(rec.ts), model_for(&rec.model));
        let agg = exact.entry(key).or_insert_with(|| Bucket::new(rec.ts));
        agg.ts = agg.ts.max(rec.ts);
        agg.input += rec.input;
        agg.cache_read += rec.cache_read;
        agg.cache_write += rec.cache_write;
        agg.output += rec.output;
        agg.reasoning += rec.reasoning;
        agg.total += rec.total;
        agg.calls += 1;
    }

    let mut legacy: BTreeMap<(String, String), Bucket> = BTreeMap::new();
    for row in &legacy_rows {
        let key = (date_from_ts(row.ts), model_for(&row.model));
        let agg = legacy.entry(key).or_insert_with(|| Bucket::new(row.ts));
        agg.ts = agg.ts.max(row.ts);
        agg.input += row.input;
        agg.cache_read += row.cache_read;
        agg.cache_write += row.cache_write;
        agg.output += row.output;
        agg.reasoning += row.reasoning;
        agg.total += row.total;
    }

    let total_tokens = exact.values().map(|b| b.total).sum::<i64>()
        + legacy.values().map(|b| b.total).sum::<i64>();
    Merged {
        exact,
        legacy,
        total: total_tokens,
        calls: unique.len() as i64,
        duplicate_records,
        meta,
    }
}

#[allow(clippy::too_many_arguments)]
fn bucket_event(
    source: &str,
    event_key: String,
    tid: &str,
    project: Option<&str>,
    model: &str,
    provider: &str,
    bucket: &Bucket,
    measurement: &str,
    detail: &str,
) -> UsageEvent {
    let mut ev = UsageEvent::new(
        event_key,
        "codex",
        source,
        bucket.ts,
        tid.to_string(),
    );
    ev.project = project.map(|s| s.to_string());
    ev.model = model.to_string();
    ev.provider = Some(provider.to_string());
    ev.input_tokens = bucket.input;
    ev.cache_read_tokens = bucket.cache_read;
    ev.cache_write_tokens = bucket.cache_write;
    ev.output_tokens = bucket.output;
    ev.reasoning_tokens = bucket.reasoning;
    let components = bucket.input + bucket.cache_read + bucket.cache_write + bucket.output;
    let (total, unknown) = reconcile_total(components, bucket.total);
    ev.total_tokens = total;
    ev.unknown_tokens = unknown;
    ev.calls = bucket.calls;
    ev.measurement = measurement.to_string();
    ev.detail = Some(detail.to_string());
    ev
}

fn emit_rollout_events(
    merged: &Merged,
    tid: &str,
    project: Option<&str>,
    provider: &str,
    detail_exact: &str,
    detail_legacy: &str,
    out: &mut Vec<UsageEvent>,
) -> (i64, i64) {
    let mut exact_events = 0i64;
    let mut legacy_events = 0i64;
    for ((date, model), bucket) in &merged.exact {
        out.push(bucket_event(
            "rollout",
            format!("codex:{}:{}:{}", tid, date, model),
            tid,
            project,
            model,
            provider,
            bucket,
            "exact",
            detail_exact,
        ));
        exact_events += 1;
    }
    for ((date, model), bucket) in &merged.legacy {
        out.push(bucket_event(
            "rollout_legacy",
            format!("codex:{}:{}:{}:legacy", tid, date, model),
            tid,
            project,
            model,
            provider,
            bucket,
            "aggregate",
            detail_legacy,
        ));
        legacy_events += 1;
    }
    (exact_events, legacy_events)
}

pub fn default_paths(home: &str) -> (PathBuf, PathBuf, bool) {
    let db_path = env_path("CODEX_STATE_DB", home).unwrap_or_else(|| {
        Path::new(home)
            .join(".codex")
            .join("state_5.sqlite")
    });
    if let Some(sessions) = env_path("CODEX_SESSIONS_DIR", home) {
        (db_path, sessions, true)
    } else {
        let sessions = db_path
            .parent()
            .map(|p| p.join("sessions"))
            .unwrap_or_else(|| PathBuf::from("sessions"));
        (db_path, sessions, false)
    }
}

pub fn scan(home: &str, data_dir: &Path) -> AppScanResult {
    let (db_path, sessions_dir, _) = default_paths(home);
    let source = db_path.to_string_lossy().to_string();
    if !db_path.exists() {
        return AppScanResult::new("codex", "not_found", "未找到 Codex 本地线程数据库", source);
    }
    let cache_path = data_dir.join("codex_rollout_index.json");
    match scan_inner(&db_path, &sessions_dir, Some(&cache_path), &source) {
        Ok(res) => res,
        Err(err) => AppScanResult::error("codex", format!("读取 Codex 数据失败：{}", err), source),
    }
}

fn scan_inner(
    db_path: &Path,
    sessions_dir: &Path,
    cache_path: Option<&Path>,
    source: &str,
) -> Result<AppScanResult, String> {
    let con = Connection::open_with_flags(db_path, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .map_err(|e| e.to_string())?;
    let _ = con.execute_batch("PRAGMA query_only = ON; PRAGMA busy_timeout = 2000;");
    let cols = table_columns(&con, "threads");
    if !cols.contains("id") || !cols.contains("tokens_used") {
        return Ok(AppScanResult::error(
            "codex",
            "Codex 数据库结构不匹配：缺少 threads 表字段",
            source,
        ));
    }
    let select_cols: Vec<&str> = WANTED
        .into_iter()
        .filter(|c| cols.contains(*c))
        .collect();
    let idx: HashMap<&str, usize> = select_cols
        .iter()
        .enumerate()
        .map(|(i, n)| (*n, i))
        .collect();

    let (rollout_by_tid, rollout_stats) = scan_rollouts(sessions_dir, cache_path);
    let sql = format!("SELECT {} FROM threads", select_cols.join(", "));
    let mut stmt = con.prepare(&sql).map_err(|e| e.to_string())?;
    let mut rows = stmt.query([]).map_err(|e| e.to_string())?;

    let mut events: Vec<UsageEvent> = Vec::new();
    let mut skipped = 0i64;
    let mut auto_threads = 0i64;
    let mut total_rows = 0i64;
    let mut threads_with_usage = 0i64;
    let mut db_tokens_sum = 0i64;
    let mut rollout_tokens_sum = 0i64;
    let mut rollout_threads = 0i64;
    let mut threads_recalibrated = 0i64;
    let mut tokens_added_vs_db = 0i64;
    let mut tokens_removed_vs_db = 0i64;
    let mut rollout_calls = 0i64;
    let mut duplicate_records = 0i64;
    let mut exact_events = 0i64;
    let mut legacy_events = 0i64;
    let mut orphan_threads = 0i64;
    let mut orphan_tokens = 0i64;
    let mut seen_tids: HashSet<String> = HashSet::new();

    while let Some(row) = rows.next().map_err(|e| e.to_string())? {
        total_rows += 1;
        let get = |name: &str| -> SqlValue {
            idx.get(name)
                .and_then(|i| row.get::<_, SqlValue>(*i).ok())
                .unwrap_or(SqlValue::Null)
        };
        let id = sql_truthy_string(Some(&get("id")));
        let tid_key = id.to_ascii_lowercase();
        seen_tids.insert(tid_key.clone());
        let db_total = safe_int_value(Some(&get("tokens_used")));
        db_tokens_sum += db_total;

        let mut ts = 0i64;
        for field in ["updated_at_ms", "updated_at", "created_at_ms", "created_at"] {
            if !idx.contains_key(field) {
                continue;
            }
            let val = get(field);
            if matches!(val, SqlValue::Null) {
                continue;
            }
            ts = normalize_epoch_value(Some(&val));
            if ts > 0 {
                break;
            }
        }
        let thread_source_val = if idx.contains_key("thread_source") {
            get("thread_source")
        } else {
            SqlValue::Null
        };
        let thread_source = sql_truthy_string(Some(&thread_source_val));
        if thread_source == "guardian_review" || thread_source == "subagent" {
            auto_threads += 1;
        }
        let model = sql_truthy_string(Some(&get("model")))
            .trim()
            .to_string();
        let provider = sql_truthy_string(Some(&get("model_provider")))
            .trim()
            .to_string();
        let cwd_text = sql_scalar_to_string(&get("cwd"));
        let project = path_basename(cwd_text.as_deref());

        let entries = rollout_by_tid.get(&tid_key);
        let merged = entries
            .filter(|items| !items.is_empty())
            .map(|items| merge_rollouts(items, &model));
        let roll_total = merged.as_ref().map(|m| m.total).unwrap_or(0);
        let used_rollout = roll_total > 0;
        let total = if used_rollout { roll_total } else { db_total };
        if total <= 0 {
            skipped += 1;
            continue;
        }
        threads_with_usage += 1;

        if used_rollout {
            if let Some(m) = &merged {
                rollout_threads += 1;
                rollout_tokens_sum += roll_total;
                rollout_calls += m.calls;
                duplicate_records += m.duplicate_records;
                if roll_total != db_total {
                    threads_recalibrated += 1;
                    if roll_total > db_total {
                        tokens_added_vs_db += roll_total - db_total;
                    } else {
                        tokens_removed_vs_db += db_total - roll_total;
                    }
                }
                let provider_str = if provider.is_empty() {
                    "openai"
                } else {
                    provider.as_str()
                };
                let (ex, leg) = emit_rollout_events(
                    m,
                    &id,
                    project.as_deref(),
                    provider_str,
                    "thread+rollout",
                    "rollout_legacy_token_count",
                    &mut events,
                );
                exact_events += ex;
                legacy_events += leg;
            }
        } else {
            let mut ev = UsageEvent::new(format!("codex:{}", id), "codex", "state_5.sqlite", ts, id);
            ev.project = project;
            ev.model = if model.is_empty() {
                "未知模型".to_string()
            } else {
                model
            };
            ev.provider = Some(if provider.is_empty() {
                "openai".to_string()
            } else {
                provider
            });
            ev.unknown_tokens = db_total;
            ev.total_tokens = db_total;
            ev.calls = 0;
            ev.measurement = "aggregate".to_string();
            ev.detail = Some("thread".to_string());
            events.push(ev);
        }
    }

    // 孤儿 rollout 补采。
    let mut orphan_keys: Vec<String> = rollout_by_tid
        .keys()
        .filter(|k| !seen_tids.contains(*k))
        .cloned()
        .collect();
    orphan_keys.sort();
    for tid_key in orphan_keys {
        let Some(items) = rollout_by_tid.get(&tid_key) else {
            continue;
        };
        if items.is_empty() {
            continue;
        }
        let merged = merge_rollouts(items, "");
        if merged.total <= 0 {
            continue;
        }
        orphan_threads += 1;
        orphan_tokens += merged.total;
        rollout_calls += merged.calls;
        duplicate_records += merged.duplicate_records;
        let provider = if merged.meta.model_provider.is_empty() {
            "openai".to_string()
        } else {
            merged.meta.model_provider.clone()
        };
        let (ex, leg) = emit_rollout_events(
            &merged,
            &tid_key,
            merged.meta.project.as_deref(),
            &provider,
            "orphan_rollout",
            "orphan_rollout_legacy",
            &mut events,
        );
        exact_events += ex;
        legacy_events += leg;
    }

    let plan_type = detect_plan_type(sessions_dir);
    let mut detail = format!(
        "已读取 {} 个有用量线程（rollout 逐次四项拆分/按日按模型归因",
        threads_with_usage
    );
    if rollout_threads > 0 {
        detail.push_str(&format!("；其中 {} 个线程已按 rollout 校准", rollout_threads));
    }
    detail.push('）');
    if orphan_threads > 0 {
        detail.push_str(&format!("，另补采 {} 个孤儿 rollout", orphan_threads));
    }
    if skipped > 0 {
        detail.push_str(&format!("，{} 个零用量线程未计入", skipped));
    }
    if rollout_stats.parse_errors > 0 {
        detail.push_str(&format!("，{} 个 rollout 文件解析失败", rollout_stats.parse_errors));
    }
    let plan_label = plan_type.as_ref().map(|p| plan_type_label(p));
    if let Some(label) = &plan_label {
        detail.push_str(&format!("；本地限流记录显示套餐类型：{}", label));
    }
    let mut res = AppScanResult::new("codex", "ok", detail, source);
    res.events = events;
    res.skipped = skipped;
    res.extra = json!({
        "threads_total": total_rows,
        "threads_with_usage": threads_with_usage,
        "auto_threads": auto_threads,
        "skipped_records": skipped,
        "plan_type": plan_type,
        "plan_label": plan_label,
        "billing_mode": if plan_type.is_some() { "subscription" } else { "unknown" },
        "cost_is_official_bill": false,
        "rollout_threads": rollout_threads,
        "rollout_files": rollout_stats.files,
        "rollout_files_parsed": rollout_stats.files_parsed,
        "rollout_files_cached": rollout_stats.files_cached,
        "rollout_parse_errors": rollout_stats.parse_errors,
        "rollout_compressed_files": rollout_stats.compressed_files,
        "rollout_calls": rollout_calls,
        "rollout_duplicate_records": duplicate_records,
        "rollout_no_record_files": rollout_stats.no_record_files,
        "exact_events": exact_events,
        "legacy_events": legacy_events,
        "orphan_rollout_threads": orphan_threads,
        "orphan_rollout_tokens": orphan_tokens,
        "threads_recalibrated": threads_recalibrated,
        "db_tokens_sum": db_tokens_sum,
        "rollout_tokens_sum": rollout_tokens_sum,
        "tokens_added_vs_db": tokens_added_vs_db,
        "tokens_removed_vs_db": tokens_removed_vs_db,
    });
    Ok(res)
}