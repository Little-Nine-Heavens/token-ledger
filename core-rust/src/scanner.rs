use crate::adapters;
use crate::catalog::{app_meta, APP_IDS};
use crate::db::Store;
use crate::model;
use serde_json::{json, Value as JsonValue};
use std::path::Path;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

pub fn home_dir(cli_home: Option<String>) -> String {
    if let Some(h) = cli_home {
        if !h.trim().is_empty() {
            return h;
        }
    }
    for key in ["USERPROFILE", "HOME"] {
        if let Ok(v) = std::env::var(key) {
            if !v.trim().is_empty() {
                return v;
            }
        }
    }
    std::env::current_dir()
        .map(|p| p.to_string_lossy().to_string())
        .unwrap_or_else(|_| ".".to_string())
}

pub fn run_scan(data_dir: &Path, home: &str, pretty: bool) -> Result<JsonValue, String> {
    let started = Instant::now();
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    let db_path = data_dir.join("usage.db");
    let mut store = Store::open(&db_path)?;
    let mut apps_out: Vec<JsonValue> = Vec::new();

    for app_id in APP_IDS {
        let app_name = app_meta(app_id).name;
        let app_started = Instant::now();
        let result = match app_id {
            "opencode" => adapters::opencode::scan(home),
            "codex" => adapters::codex::scan(home, data_dir),
            "workbuddy" => adapters::workbuddy::scan(home, &store),
            "cherrystudio" => adapters::cherrystudio::scan(home),
            "traework" => adapters::traework::scan(home),
            "claudecode" => adapters::claudecode::scan(home, &store),
            "cline" => adapters::cline::scan(home, &store),
            _ => model::AppScanResult::error(app_id, "未知应用", ""),
        };
        let events_scanned = result.events.len() as i64;
        let changed_count = result.changed_files.len() as i64;

        if matches!(app_id, "workbuddy" | "claudecode" | "cline") && result.status == "ok" {
            if !result.changed_files.is_empty() {
                store.replace_app_events(app_id, &result.events, now)?;
                store.mark_files(app_id, &result.changed_files, now)?;
                let keep: Vec<String> = result
                    .changed_files
                    .iter()
                    .map(|f| f.path.clone())
                    .collect();
                store.prune_file_cache(app_id, &keep)?;
            }
            if app_id == "workbuddy" {
                store.set_meta("workbuddy_full_sync", "1")?;
            }
        } else if app_id == "codex" && result.status == "ok" {
            // rollout 校准后的线程自身用量可能低于线程表旧值（fork 继承基线），必须原子全量替换。
            store.replace_app_events(app_id, &result.events, now)?;
        } else {
            if !result.events.is_empty() {
                store.upsert_events(&result.events, now)?;
            }
            if !result.changed_files.is_empty() {
                store.mark_files(app_id, &result.changed_files, now)?;
            }
        }

        let status_row = store.update_app_status(
            app_id,
            &result.status,
            &result.detail,
            &result.source_path,
            &result.extra,
            now,
        )?;
        let app_elapsed_ms = app_started.elapsed().as_millis() as i64;
        apps_out.push(json!({
            "app": app_id,
            "name": app_name,
            "status": result.status,
            "detail": result.detail,
            "events_scanned": events_scanned,
            "records": status_row.records,
            "total_tokens": status_row.total_tokens,
            "changed_files": changed_count,
            "elapsed_ms": app_elapsed_ms,
        }));
    }

    let elapsed_ms = started.elapsed().as_millis() as i64;
    store.set_meta("last_scan", &now.to_string())?;
    store.set_meta("last_scan_duration_ms", &elapsed_ms.to_string())?;
    store.close();

    let payload = json!({
        "ok": true,
        "core": "rust",
        "version": crate::catalog::VERSION,
        "elapsed_ms": elapsed_ms,
        "apps": apps_out,
    });
    let _ = pretty;
    Ok(payload)
}