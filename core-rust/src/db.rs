use crate::model::{ChangedFile, EventRow, UsageEvent};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value as JsonValue};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::path::Path;
use std::time::Duration;

const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS events (
    event_key TEXT PRIMARY KEY,
    app TEXT NOT NULL,
    source TEXT NOT NULL,
    ts INTEGER NOT NULL,
    event_date TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    project TEXT,
    model TEXT NOT NULL,
    provider TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    unknown_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    calls INTEGER NOT NULL DEFAULT 0,
    native_cost REAL,
    native_cost_currency TEXT,
    measurement TEXT NOT NULL DEFAULT 'exact',
    detail TEXT,
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_app_date ON events(app, event_date);
CREATE INDEX IF NOT EXISTS idx_events_date ON events(event_date);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(app, session_id);
CREATE INDEX IF NOT EXISTS idx_events_model ON events(model);

CREATE TABLE IF NOT EXISTS app_status (
    app TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    source_path TEXT NOT NULL DEFAULT '',
    records INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    sessions INTEGER NOT NULL DEFAULT 0,
    models INTEGER NOT NULL DEFAULT 0,
    first_date TEXT,
    last_date TEXT,
    extra_json TEXT NOT NULL DEFAULT '{}',
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS file_cache (
    app TEXT NOT NULL,
    path TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    event_count INTEGER NOT NULL DEFAULT 0,
    scanned_at INTEGER NOT NULL,
    PRIMARY KEY (app, path)
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"#;

const INSERT_EVENT_SQL: &str = r#"
INSERT INTO events (
    event_key, app, source, ts, event_date, session_id, project, model, provider,
    input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens,
    unknown_tokens, total_tokens, calls, native_cost, native_cost_currency, measurement, detail,
    first_seen_at, last_seen_at
) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, ?19, ?20, ?21, ?22, ?23)
"#;

const UPSERT_EVENT_SQL: &str = r#"
INSERT INTO events (
    event_key, app, source, ts, event_date, session_id, project, model, provider,
    input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens,
    unknown_tokens, total_tokens, calls, native_cost, native_cost_currency, measurement, detail,
    first_seen_at, last_seen_at
) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, ?19, ?20, ?21, ?22, ?23)
ON CONFLICT(event_key) DO UPDATE SET
    source = excluded.source,
    ts = excluded.ts,
    event_date = excluded.event_date,
    session_id = excluded.session_id,
    project = excluded.project,
    model = excluded.model,
    provider = excluded.provider,
    input_tokens = excluded.input_tokens,
    cache_read_tokens = excluded.cache_read_tokens,
    cache_write_tokens = excluded.cache_write_tokens,
    output_tokens = excluded.output_tokens,
    reasoning_tokens = excluded.reasoning_tokens,
    unknown_tokens = excluded.unknown_tokens,
    total_tokens = excluded.total_tokens,
    calls = excluded.calls,
    native_cost = excluded.native_cost,
    native_cost_currency = excluded.native_cost_currency,
    measurement = excluded.measurement,
    detail = excluded.detail,
    last_seen_at = excluded.last_seen_at
WHERE excluded.total_tokens >= events.total_tokens
"#;

pub struct AppStatusRow {
    pub records: i64,
    pub total_tokens: i64,
}

#[derive(Clone, Debug)]
pub struct AppStatusFull {
    pub app: String,
    pub status: String,
    pub detail: String,
    pub source_path: String,
    pub records: i64,
    pub total_tokens: i64,
    pub sessions: i64,
    pub models: i64,
    pub first_date: Option<String>,
    pub last_date: Option<String>,
    pub extra: JsonValue,
    pub updated_at: i64,
}

#[derive(Clone, Debug)]
pub struct ModelTotal {
    pub model: String,
    pub total_tokens: i64,
    pub events: i64,
    pub calls: i64,
    pub apps: Vec<String>,
}

#[derive(Clone, Debug, Default)]
pub struct AuditApp {
    pub events: i64,
    pub total_tokens: i64,
    pub component_tokens: i64,
    pub mismatch_rows: i64,
    pub negative_rows: i64,
    pub reasoning_gt_output_rows: i64,
}

#[derive(Clone, Debug, Default)]
pub struct AuditSummary {
    pub events: i64,
    pub total_tokens: i64,
    pub component_tokens: i64,
    pub mismatch_rows: i64,
    pub negative_rows: i64,
    pub reasoning_gt_output_rows: i64,
    pub apps: BTreeMap<String, AuditApp>,
}

pub struct Store {
    conn: Connection,
}

fn bind_row(stmt: &mut rusqlite::Statement<'_>, row: &EventRow, now: i64) -> rusqlite::Result<()> {
    stmt.execute(params![
        row.event_key,
        row.app,
        row.source,
        row.ts,
        row.event_date,
        row.session_id,
        row.project,
        row.model,
        row.provider,
        row.input_tokens,
        row.cache_read_tokens,
        row.cache_write_tokens,
        row.output_tokens,
        row.reasoning_tokens,
        row.unknown_tokens,
        row.total_tokens,
        row.calls,
        row.native_cost,
        row.native_cost_currency,
        row.measurement,
        row.detail,
        now,
        now,
    ])?;
    Ok(())
}

impl Store {
    pub fn open(db_path: &Path) -> Result<Self, String> {
        if let Some(parent) = db_path.parent() {
            fs::create_dir_all(parent).map_err(|e| format!("创建缓存目录失败：{}", e))?;
        }
        let conn = Connection::open(db_path).map_err(|e| format!("打开缓存库失败：{}", e))?;
        conn.busy_timeout(Duration::from_secs(5))
            .map_err(|e| e.to_string())?;
        let _ = conn.query_row("PRAGMA journal_mode=WAL", [], |_row| Ok(()));
        let _ = conn.execute_batch("PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;");
        conn.execute_batch(SCHEMA).map_err(|e| e.to_string())?;
        let cols = table_columns(&conn, "events");
        if !cols.contains("native_cost_currency") {
            let _ = conn.execute("ALTER TABLE events ADD COLUMN native_cost_currency TEXT", []);
        }
        Ok(Self { conn })
    }

    pub fn close(self) {
        let _ = self.conn.close();
    }

    pub fn upsert_events(&mut self, events: &[UsageEvent], now: i64) -> Result<usize, String> {
        if events.is_empty() {
            return Ok(0);
        }
        let tx = self.conn.transaction().map_err(|e| e.to_string())?;
        {
            let mut stmt = tx.prepare(UPSERT_EVENT_SQL).map_err(|e| e.to_string())?;
            for ev in events {
                let row = ev.to_row(now);
                bind_row(&mut stmt, &row, now).map_err(|e| e.to_string())?;
            }
        }
        tx.commit().map_err(|e| e.to_string())?;
        Ok(events.len())
    }

    pub fn replace_app_events(
        &mut self,
        app: &str,
        events: &[UsageEvent],
        now: i64,
    ) -> Result<usize, String> {
        let tx = self.conn.transaction().map_err(|e| e.to_string())?;
        tx.execute("DELETE FROM events WHERE app = ?1", params![app])
            .map_err(|e| e.to_string())?;
        if !events.is_empty() {
            let mut stmt = tx.prepare(INSERT_EVENT_SQL).map_err(|e| e.to_string())?;
            for ev in events {
                let row = ev.to_row(now);
                bind_row(&mut stmt, &row, now).map_err(|e| e.to_string())?;
            }
        }
        tx.commit().map_err(|e| e.to_string())?;
        Ok(events.len())
    }

    pub fn get_file_cache(&self, app: &str) -> HashMap<String, (i64, i64)> {
        let mut out = HashMap::new();
        let Ok(mut stmt) =
            self.conn
                .prepare("SELECT path, mtime_ns, size FROM file_cache WHERE app = ?1")
        else {
            return out;
        };
        let Ok(rows) = stmt.query_map(params![app], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, i64>(1)?,
                row.get::<_, i64>(2)?,
            ))
        }) else {
            return out;
        };
        for item in rows.flatten() {
            out.insert(item.0, (item.1, item.2));
        }
        out
    }

    pub fn mark_files(&mut self, app: &str, files: &[ChangedFile], now: i64) -> Result<(), String> {
        if files.is_empty() {
            return Ok(());
        }
        let tx = self.conn.transaction().map_err(|e| e.to_string())?;
        {
            let mut stmt = tx
                .prepare(
                    "INSERT INTO file_cache (app, path, mtime_ns, size, event_count, scanned_at) \
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6) \
                     ON CONFLICT(app, path) DO UPDATE SET \
                     mtime_ns = excluded.mtime_ns, size = excluded.size, \
                     event_count = excluded.event_count, scanned_at = excluded.scanned_at",
                )
                .map_err(|e| e.to_string())?;
            for f in files {
                stmt.execute(params![app, f.path, f.mtime_ns, f.size, f.event_count, now])
                    .map_err(|e| e.to_string())?;
            }
        }
        tx.commit().map_err(|e| e.to_string())
    }

    pub fn prune_file_cache(&mut self, app: &str, keep_paths: &[String]) -> Result<usize, String> {
        let keep: HashSet<String> = keep_paths
            .iter()
            .filter(|p| !p.is_empty())
            .cloned()
            .collect();
        let tx = self.conn.transaction().map_err(|e| e.to_string())?;
        let mut existing: Vec<String> = Vec::new();
        {
            let mut stmt = tx
                .prepare("SELECT path FROM file_cache WHERE app = ?1")
                .map_err(|e| e.to_string())?;
            let rows = stmt
                .query_map(params![app], |row| row.get::<_, String>(0))
                .map_err(|e| e.to_string())?;
            for p in rows.flatten() {
                existing.push(p);
            }
        }
        let mut removed = 0usize;
        for path in existing {
            if !keep.contains(&path) {
                removed += tx
                    .execute(
                        "DELETE FROM file_cache WHERE app = ?1 AND path = ?2",
                        params![app, path],
                    )
                    .map_err(|e| e.to_string())?;
            }
        }
        tx.commit().map_err(|e| e.to_string())?;
        Ok(removed)
    }

    pub fn update_app_status(
        &mut self,
        app: &str,
        status: &str,
        detail: &str,
        source_path: &str,
        extra: &serde_json::Value,
        now: i64,
    ) -> Result<AppStatusRow, String> {
        let tx = self.conn.transaction().map_err(|e| e.to_string())?;
        let (records, total_tokens, sessions, models, first_date, last_date): (
            i64,
            i64,
            i64,
            i64,
            Option<String>,
            Option<String>,
        ) = tx
            .query_row(
                "SELECT COUNT(*), COALESCE(SUM(total_tokens), 0), COUNT(DISTINCT session_id), \
                 COUNT(DISTINCT model), MIN(event_date), MAX(event_date) FROM events WHERE app = ?1",
                params![app],
                |row| {
                    Ok((
                        row.get(0)?,
                        row.get(1)?,
                        row.get(2)?,
                        row.get(3)?,
                        row.get(4)?,
                        row.get(5)?,
                    ))
                },
            )
            .map_err(|e| e.to_string())?;
        let extra_json = serde_json::to_string(extra).unwrap_or_else(|_| "{}".to_string());
        tx.execute(
            "INSERT INTO app_status (app, status, detail, source_path, records, total_tokens, sessions, models, \
             first_date, last_date, extra_json, updated_at) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12) \
             ON CONFLICT(app) DO UPDATE SET status = excluded.status, detail = excluded.detail, \
             source_path = excluded.source_path, records = excluded.records, total_tokens = excluded.total_tokens, \
             sessions = excluded.sessions, models = excluded.models, first_date = excluded.first_date, \
             last_date = excluded.last_date, extra_json = excluded.extra_json, updated_at = excluded.updated_at",
            params![
                app,
                status,
                detail,
                source_path,
                records,
                total_tokens,
                sessions,
                models,
                first_date,
                last_date,
                extra_json,
                now
            ],
        )
        .map_err(|e| e.to_string())?;
        tx.commit().map_err(|e| e.to_string())?;
        Ok(AppStatusRow {
            records,
            total_tokens,
        })
    }

    pub fn set_meta(&mut self, key: &str, value: &str) -> Result<(), String> {
        self.conn
            .execute(
                "INSERT INTO meta (key, value) VALUES (?1, ?2) \
                 ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                params![key, value],
            )
            .map(|_| ())
            .map_err(|e| e.to_string())
    }

    pub fn get_meta(&self, key: &str) -> Option<String> {
        self.conn
            .query_row("SELECT value FROM meta WHERE key = ?1", params![key], |row| {
                row.get::<_, String>(0)
            })
            .optional()
            .ok()
            .flatten()
    }

    fn event_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<EventRow> {
        Ok(EventRow {
            event_key: row.get("event_key")?,
            app: row.get("app")?,
            source: row.get("source")?,
            ts: row.get("ts")?,
            event_date: row.get("event_date")?,
            session_id: row.get::<_, Option<String>>("session_id")?.unwrap_or_default(),
            project: row.get("project")?,
            model: row.get("model")?,
            provider: row.get("provider")?,
            input_tokens: row.get("input_tokens")?,
            cache_read_tokens: row.get("cache_read_tokens")?,
            cache_write_tokens: row.get("cache_write_tokens")?,
            output_tokens: row.get("output_tokens")?,
            reasoning_tokens: row.get("reasoning_tokens")?,
            unknown_tokens: row.get("unknown_tokens")?,
            total_tokens: row.get("total_tokens")?,
            calls: row.get("calls")?,
            native_cost: row.get("native_cost")?,
            native_cost_currency: row.get("native_cost_currency")?,
            measurement: row.get::<_, Option<String>>("measurement")?.unwrap_or_else(|| "exact".into()),
            detail: row.get("detail")?,
        })
    }

    pub fn get_events(
        &self,
        app: Option<&str>,
        start: Option<&str>,
        end: Option<&str>,
    ) -> Result<Vec<EventRow>, String> {
        let mut sql = String::from("SELECT * FROM events");
        let mut clauses: Vec<&str> = Vec::new();
        let mut params_vec: Vec<String> = Vec::new();
        if let Some(a) = app {
            clauses.push("app = ?");
            params_vec.push(a.to_string());
        }
        if let Some(s) = start {
            clauses.push("event_date >= ?");
            params_vec.push(s.to_string());
        }
        if let Some(e) = end {
            clauses.push("event_date <= ?");
            params_vec.push(e.to_string());
        }
        if !clauses.is_empty() {
            sql.push_str(" WHERE ");
            sql.push_str(&clauses.join(" AND "));
        }
        sql.push_str(" ORDER BY ts ASC, event_key ASC");
        let mut stmt = self.conn.prepare(&sql).map_err(|e| e.to_string())?;
        let refs: Vec<&dyn rusqlite::ToSql> = params_vec
            .iter()
            .map(|s| s as &dyn rusqlite::ToSql)
            .collect();
        let rows = stmt
            .query_map(refs.as_slice(), Self::event_row)
            .map_err(|e| e.to_string())?;
        let mut out = Vec::new();
        for row in rows {
            out.push(row.map_err(|e| e.to_string())?);
        }
        Ok(out)
    }

    pub fn event_count(&self) -> Result<i64, String> {
        self.conn
            .query_row("SELECT COUNT(*) FROM events", [], |r| r.get(0))
            .map_err(|e| e.to_string())
    }

    pub fn get_app_statuses(&self) -> BTreeMap<String, AppStatusFull> {
        let mut out = BTreeMap::new();
        let Ok(mut stmt) = self.conn.prepare("SELECT * FROM app_status ORDER BY app") else {
            return out;
        };
        let Ok(rows) = stmt.query_map([], |row| {
            let extra_raw: String = row.get::<_, Option<String>>("extra_json")?.unwrap_or_else(|| "{}".into());
            let extra = serde_json::from_str::<JsonValue>(&extra_raw).unwrap_or_else(|_| json!({}));
            Ok(AppStatusFull {
                app: row.get("app")?,
                status: row.get("status")?,
                detail: row.get::<_, Option<String>>("detail")?.unwrap_or_default(),
                source_path: row.get::<_, Option<String>>("source_path")?.unwrap_or_default(),
                records: row.get::<_, Option<i64>>("records")?.unwrap_or(0),
                total_tokens: row.get::<_, Option<i64>>("total_tokens")?.unwrap_or(0),
                sessions: row.get::<_, Option<i64>>("sessions")?.unwrap_or(0),
                models: row.get::<_, Option<i64>>("models")?.unwrap_or(0),
                first_date: row.get("first_date")?,
                last_date: row.get("last_date")?,
                extra,
                updated_at: row.get::<_, Option<i64>>("updated_at")?.unwrap_or(0),
            })
        }) else {
            return out;
        };
        for row in rows.flatten() {
            out.insert(row.app.clone(), row);
        }
        out
    }

    pub fn model_totals(&self) -> Result<Vec<ModelTotal>, String> {
        let mut stmt = self
            .conn
            .prepare(
                "SELECT model, SUM(total_tokens) AS total_tokens, COUNT(*) AS events, \
                 SUM(calls) AS calls, GROUP_CONCAT(DISTINCT app) AS apps \
                 FROM events GROUP BY model ORDER BY total_tokens DESC, model ASC",
            )
            .map_err(|e| e.to_string())?;
        let rows = stmt
            .query_map([], |row| {
                let apps_raw: Option<String> = row.get("apps")?;
                let apps = apps_raw
                    .unwrap_or_default()
                    .split(',')
                    .filter(|s| !s.is_empty())
                    .map(|s| s.to_string())
                    .collect::<Vec<_>>();
                Ok(ModelTotal {
                    model: row.get("model")?,
                    total_tokens: row.get::<_, Option<i64>>("total_tokens")?.unwrap_or(0),
                    events: row.get::<_, Option<i64>>("events")?.unwrap_or(0),
                    calls: row.get::<_, Option<i64>>("calls")?.unwrap_or(0),
                    apps,
                })
            })
            .map_err(|e| e.to_string())?;
        let mut out = Vec::new();
        for row in rows {
            out.push(row.map_err(|e| e.to_string())?);
        }
        Ok(out)
    }

    pub fn integrity(&self) -> Result<AuditSummary, String> {
        let component_expr = "COALESCE(input_tokens,0) + COALESCE(cache_read_tokens,0) + COALESCE(cache_write_tokens,0) \
             + COALESCE(output_tokens,0) + COALESCE(unknown_tokens,0)";
        let negative_expr = "(COALESCE(input_tokens,0) < 0 OR COALESCE(cache_read_tokens,0) < 0 \
             OR COALESCE(cache_write_tokens,0) < 0 OR COALESCE(output_tokens,0) < 0 \
             OR COALESCE(reasoning_tokens,0) < 0 OR COALESCE(unknown_tokens,0) < 0 \
             OR COALESCE(total_tokens,0) < 0)";
        let sql = format!(
            "SELECT app, COUNT(*) AS events, COALESCE(SUM(total_tokens),0) AS total_tokens, \
             COALESCE(SUM({component_expr}),0) AS component_tokens, \
             SUM(CASE WHEN COALESCE(total_tokens,0) != {component_expr} THEN 1 ELSE 0 END) AS mismatch_rows, \
             SUM(CASE WHEN {negative_expr} THEN 1 ELSE 0 END) AS negative_rows, \
             SUM(CASE WHEN COALESCE(reasoning_tokens,0) > COALESCE(output_tokens,0) THEN 1 ELSE 0 END) AS reasoning_gt_output_rows \
             FROM events GROUP BY app ORDER BY app"
        );
        let mut stmt = self.conn.prepare(&sql).map_err(|e| e.to_string())?;
        let rows = stmt
            .query_map([], |row| {
                Ok((
                    row.get::<_, String>("app")?,
                    AuditApp {
                        events: row.get::<_, Option<i64>>("events")?.unwrap_or(0),
                        total_tokens: row.get::<_, Option<i64>>("total_tokens")?.unwrap_or(0),
                        component_tokens: row.get::<_, Option<i64>>("component_tokens")?.unwrap_or(0),
                        mismatch_rows: row.get::<_, Option<i64>>("mismatch_rows")?.unwrap_or(0),
                        negative_rows: row.get::<_, Option<i64>>("negative_rows")?.unwrap_or(0),
                        reasoning_gt_output_rows: row.get::<_, Option<i64>>("reasoning_gt_output_rows")?.unwrap_or(0),
                    },
                ))
            })
            .map_err(|e| e.to_string())?;
        let mut summary = AuditSummary::default();
        for row in rows {
            let (app, audit) = row.map_err(|e| e.to_string())?;
            summary.events += audit.events;
            summary.total_tokens += audit.total_tokens;
            summary.component_tokens += audit.component_tokens;
            summary.mismatch_rows += audit.mismatch_rows;
            summary.negative_rows += audit.negative_rows;
            summary.reasoning_gt_output_rows += audit.reasoning_gt_output_rows;
            summary.apps.insert(app, audit);
        }
        Ok(summary)
    }
}

pub fn table_columns(conn: &Connection, table: &str) -> HashSet<String> {
    let mut out = HashSet::new();
    let sql = format!("PRAGMA table_info(\"{}\")", table.replace('"', ""));
    let Ok(mut stmt) = conn.prepare(&sql) else {
        return out;
    };
    let Ok(rows) = stmt.query_map([], |row| row.get::<_, String>(1)) else {
        return out;
    };
    for name in rows.flatten() {
        out.insert(name);
    }
    out
}