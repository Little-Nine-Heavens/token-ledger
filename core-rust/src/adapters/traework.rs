use crate::model::{env_path, AppScanResult};
use std::fs::{self, File};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

const SQLITE_MAGIC: &[u8] = b"SQLite format 3\0";

fn default_path(home: &str) -> PathBuf {
    if let Some(p) = env_path("TRAEWORK_DB", home) {
        return p;
    }
    if let Some(base) = env_path("TRAEWORK_HOME", home) {
        return base
            .join("ModularData")
            .join("ai-agent")
            .join("database.db");
    }
    let base = std::env::var("APPDATA")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            Path::new(home)
                .join("AppData")
                .join("Roaming")
        });
    base.join("TRAE SOLO CN")
        .join("ModularData")
        .join("ai-agent")
        .join("database.db")
}

pub fn scan(home: &str) -> AppScanResult {
    let db_path = default_path(home);
    let source = db_path.to_string_lossy().to_string();
    if !db_path.exists() || !db_path.is_file() {
        let mut res = AppScanResult::new(
            "traework",
            "not_found",
            "未找到 TraeWork CN 本地数据库",
            source,
        );
        res.extra = serde_json::json!({ "detected": false });
        return res;
    }
    let meta = match fs::metadata(&db_path) {
        Ok(m) => m,
        Err(err) => {
            let mut res = AppScanResult::error(
                "traework",
                format!("无法读取 TraeWork CN 数据库文件头：{}", err),
                source,
            );
            res.extra = serde_json::json!({ "detected": true });
            return res;
        }
    };
    let file_mtime = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    let mut header = [0u8; 16];
    let read_n = match File::open(&db_path).and_then(|mut f| f.read(&mut header)) {
        Ok(n) => n,
        Err(err) => {
            let mut res = AppScanResult::error(
                "traework",
                format!("无法读取 TraeWork CN 数据库文件头：{}", err),
                source,
            );
            res.extra = serde_json::json!({ "detected": true });
            return res;
        }
    };
    let header = &header[..read_n];
    let base_extra = serde_json::json!({
        "detected": true,
        "db_size": meta.len(),
        "file_mtime": file_mtime,
        "safe_skip": true,
        "attempted_queries": 0,
        "read_process_memory": false,
        "network_requests": 0,
    });

    if header.is_empty() {
        let mut res = AppScanResult::error(
            "traework",
            "TraeWork CN 数据库文件为空，无法判断格式；未读取内容",
            source,
        );
        let mut obj = base_extra.as_object().cloned().unwrap_or_default();
        obj.insert("header_kind".to_string(), serde_json::json!("empty"));
        res.extra = serde_json::Value::Object(obj);
        return res;
    }
    if header.starts_with(SQLITE_MAGIC) {
        let mut res = AppScanResult::new(
            "traework",
            "unsupported",
            "检测到明文 SQLite 数据库，但当前 TraeWork CN 版本未确认用量表结构；出于安全考虑未读取内容",
            source,
        );
        let mut obj = base_extra.as_object().cloned().unwrap_or_default();
        obj.insert(
            "header_kind".to_string(),
            serde_json::json!("sqlite_plaintext"),
        );
        res.extra = serde_json::Value::Object(obj);
        return res;
    }

    let header_hex: String = header
        .iter()
        .take(8)
        .map(|b| format!("{:02x}", b))
        .collect();
    let mut res = AppScanResult::new(
        "traework",
        "locked",
        "检测到 TraeWork CN 本地数据库为非明文加密格式（SQLCipher / 私有格式）。\
         为避免封号与安全风险，不读取进程内存、不提取密钥、不破解数据库、不调用在线接口；\
         因此不统计其 Token，请以官方客户端用量页为准。",
        source,
    );
    let mut obj = base_extra.as_object().cloned().unwrap_or_default();
    obj.insert(
        "header_kind".to_string(),
        serde_json::json!("non_sqlite_encrypted"),
    );
    obj.insert("encrypted".to_string(), serde_json::json!(true));
    obj.insert("header_hex".to_string(), serde_json::json!(header_hex));
    res.extra = serde_json::Value::Object(obj);
    res
}