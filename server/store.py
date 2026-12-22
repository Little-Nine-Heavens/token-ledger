from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

from adapters.base import UsageEvent


SCHEMA = """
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
"""

_UPSERT_EVENT_SQL = """
INSERT INTO events (
    event_key, app, source, ts, event_date, session_id, project, model, provider,
    input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens,
    unknown_tokens, total_tokens, calls, native_cost, native_cost_currency, measurement, detail,
    first_seen_at, last_seen_at
) VALUES (
    :event_key, :app, :source, :ts, :event_date, :session_id, :project, :model, :provider,
    :input_tokens, :cache_read_tokens, :cache_write_tokens, :output_tokens, :reasoning_tokens,
    :unknown_tokens, :total_tokens, :calls, :native_cost, :native_cost_currency, :measurement, :detail,
    :first_seen_at, :last_seen_at
)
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
"""


class Store:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=10.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode = WAL")
        con.execute("PRAGMA synchronous = NORMAL")
        con.execute("PRAGMA busy_timeout = 5000")
        return con

    def _init_schema(self) -> None:
        con = self._connect()
        try:
            con.executescript(SCHEMA)
            # 兼容已有数据库：补充后加的币种列，不重写任何历史行。
            cols = {str(r[1]) for r in con.execute("PRAGMA table_info(events)")}
            if "native_cost_currency" not in cols:
                con.execute("ALTER TABLE events ADD COLUMN native_cost_currency TEXT")
            con.commit()
        finally:
            con.close()

    def upsert_events(self, events: Iterable[UsageEvent | dict[str, Any]], now: int | None = None) -> int:
        now = int(now if now is not None else time.time())
        rows: list[dict[str, Any]] = []
        for event in events:
            if isinstance(event, UsageEvent):
                rows.append(event.to_row(now))
            elif isinstance(event, dict):
                row = dict(event)
                row.setdefault("first_seen_at", now)
                row.setdefault("last_seen_at", now)
                row.setdefault("native_cost_currency", None)
                rows.append(row)
        if not rows:
            return 0
        con = self._connect()
        try:
            with con:
                con.executemany(_UPSERT_EVENT_SQL, rows)
        finally:
            con.close()
        return len(rows)

    def replace_app_events(self, app: str, events: Iterable[UsageEvent | dict[str, Any]], now: int | None = None) -> int:
        """用一次全量扫描结果原子替换某应用的事件，清除源文件已不存在的旧键。"""
        now = int(now if now is not None else time.time())
        rows: list[dict[str, Any]] = []
        for event in events:
            if isinstance(event, UsageEvent):
                rows.append(event.to_row(now))
            elif isinstance(event, dict):
                row = dict(event)
                row.setdefault("first_seen_at", now)
                row.setdefault("last_seen_at", now)
                row.setdefault("native_cost_currency", None)
                rows.append(row)
        con = self._connect()
        try:
            with con:
                con.execute("DELETE FROM events WHERE app = ?", (app,))
                if rows:
                    con.executemany(
                        _UPSERT_EVENT_SQL.replace(
                            "WHERE excluded.total_tokens >= events.total_tokens", ""
                        ),
                        rows,
                    )
        finally:
            con.close()
        return len(rows)

    def prune_file_cache(self, app: str, keep_paths: Iterable[str]) -> int:
        """删除已不在源目录中的文件缓存行；事件由 replace_app_events 同步处理。"""
        keep = sorted({str(p) for p in keep_paths if p})
        con = self._connect()
        try:
            with con:
                if not keep:
                    cur = con.execute("DELETE FROM file_cache WHERE app = ?", (app,))
                else:
                    placeholders = ",".join("?" for _ in keep)
                    cur = con.execute(
                        f"DELETE FROM file_cache WHERE app = ? AND path NOT IN ({placeholders})",
                        (app, *keep),
                    )
                return int(cur.rowcount or 0)
        finally:
            con.close()

    def update_app_status(
        self,
        app: str,
        status: str,
        detail: str,
        source_path: str,
        extra: dict[str, Any] | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        now = int(now if now is not None else time.time())
        con = self._connect()
        try:
            with con:
                stats = con.execute(
                    "SELECT COUNT(*) AS records, COALESCE(SUM(total_tokens), 0) AS total_tokens, "
                    "COUNT(DISTINCT session_id) AS sessions, COUNT(DISTINCT model) AS models, "
                    "MIN(event_date) AS first_date, MAX(event_date) AS last_date "
                    "FROM events WHERE app = ?",
                    (app,),
                ).fetchone()
                con.execute(
                    """
                    INSERT INTO app_status (
                        app, status, detail, source_path, records, total_tokens, sessions, models,
                        first_date, last_date, extra_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(app) DO UPDATE SET
                        status = excluded.status,
                        detail = excluded.detail,
                        source_path = excluded.source_path,
                        records = excluded.records,
                        total_tokens = excluded.total_tokens,
                        sessions = excluded.sessions,
                        models = excluded.models,
                        first_date = excluded.first_date,
                        last_date = excluded.last_date,
                        extra_json = excluded.extra_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        app,
                        status,
                        detail,
                        source_path,
                        int(stats["records"] or 0),
                        int(stats["total_tokens"] or 0),
                        int(stats["sessions"] or 0),
                        int(stats["models"] or 0),
                        stats["first_date"],
                        stats["last_date"],
                        json.dumps(extra or {}, ensure_ascii=False),
                        now,
                    ),
                )
            return {
                "app": app,
                "status": status,
                "detail": detail,
                "source_path": source_path,
                "records": int(stats["records"] or 0),
                "total_tokens": int(stats["total_tokens"] or 0),
                "sessions": int(stats["sessions"] or 0),
                "models": int(stats["models"] or 0),
                "first_date": stats["first_date"],
                "last_date": stats["last_date"],
                "extra": extra or {},
                "updated_at": now,
            }
        finally:
            con.close()

    def get_app_statuses(self) -> dict[str, dict[str, Any]]:
        con = self._connect()
        try:
            rows = con.execute("SELECT * FROM app_status ORDER BY app").fetchall()
        finally:
            con.close()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            item = dict(row)
            try:
                item["extra"] = json.loads(item.pop("extra_json") or "{}")
            except (json.JSONDecodeError, TypeError):
                item["extra"] = {}
            out[item["app"]] = item
        return out

    def get_events(
        self,
        app: str | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if app:
            clauses.append("app = ?")
            params.append(app)
        if start:
            clauses.append("event_date >= ?")
            params.append(start)
        if end:
            clauses.append("event_date <= ?")
            params.append(end)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        con = self._connect()
        try:
            rows = con.execute(
                f"SELECT * FROM events{where} ORDER BY ts ASC, event_key ASC",
                params,
            ).fetchall()
        finally:
            con.close()
        return [dict(row) for row in rows]

    def event_count(self) -> int:
        con = self._connect()
        try:
            return int(con.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        finally:
            con.close()

    def totals_by_app(self) -> dict[str, dict[str, int]]:
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT app, COUNT(*) AS events, COALESCE(SUM(total_tokens), 0) AS total_tokens "
                "FROM events GROUP BY app"
            ).fetchall()
        finally:
            con.close()
        return {
            row["app"]: {"events": int(row["events"]), "total_tokens": int(row["total_tokens"])}
            for row in rows
        }

    def model_totals(self) -> list[dict[str, Any]]:
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT model, SUM(total_tokens) AS total_tokens, COUNT(*) AS events, "
                "SUM(calls) AS calls, GROUP_CONCAT(DISTINCT app) AS apps "
                "FROM events GROUP BY model ORDER BY total_tokens DESC, model ASC"
            ).fetchall()
        finally:
            con.close()
        out: list[dict[str, Any]] = []
        for row in rows:
            apps = [a for a in str(row["apps"] or "").split(",") if a]
            out.append(
                {
                    "model": row["model"],
                    "total_tokens": int(row["total_tokens"] or 0),
                    "events": int(row["events"] or 0),
                    "calls": int(row["calls"] or 0),
                    "apps": apps,
                }
            )
        return out

    def integrity(self) -> dict[str, Any]:
        """逐行核对：分项和、总量、负数。仅读取缓存库自身。"""
        component_expr = (
            "COALESCE(input_tokens,0) + COALESCE(cache_read_tokens,0) + COALESCE(cache_write_tokens,0)"
            " + COALESCE(output_tokens,0) + COALESCE(unknown_tokens,0)"
        )
        negative_expr = (
            "(COALESCE(input_tokens,0) < 0 OR COALESCE(cache_read_tokens,0) < 0"
            " OR COALESCE(cache_write_tokens,0) < 0 OR COALESCE(output_tokens,0) < 0"
            " OR COALESCE(reasoning_tokens,0) < 0 OR COALESCE(unknown_tokens,0) < 0"
            " OR COALESCE(total_tokens,0) < 0)"
        )
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT app, COUNT(*) AS events, "
                "COALESCE(SUM(total_tokens),0) AS total_tokens, "
                f"COALESCE(SUM({component_expr}),0) AS component_tokens, "
                f"SUM(CASE WHEN COALESCE(total_tokens,0) != {component_expr} THEN 1 ELSE 0 END) AS mismatch_rows, "
                f"SUM(CASE WHEN {negative_expr} THEN 1 ELSE 0 END) AS negative_rows, "
                "SUM(CASE WHEN COALESCE(reasoning_tokens,0) > COALESCE(output_tokens,0) THEN 1 ELSE 0 END) AS reasoning_gt_output_rows "
                "FROM events GROUP BY app ORDER BY app"
            ).fetchall()
        finally:
            con.close()
        apps: dict[str, dict[str, int]] = {}
        for row in rows:
            apps[row["app"]] = {
                "events": int(row["events"] or 0),
                "total_tokens": int(row["total_tokens"] or 0),
                "component_tokens": int(row["component_tokens"] or 0),
                "mismatch_rows": int(row["mismatch_rows"] or 0),
                "negative_rows": int(row["negative_rows"] or 0),
                "reasoning_gt_output_rows": int(row["reasoning_gt_output_rows"] or 0),
            }
        return {
            "events": sum(a["events"] for a in apps.values()),
            "total_tokens": sum(a["total_tokens"] for a in apps.values()),
            "component_tokens": sum(a["component_tokens"] for a in apps.values()),
            "mismatch_rows": sum(a["mismatch_rows"] for a in apps.values()),
            "negative_rows": sum(a["negative_rows"] for a in apps.values()),
            "reasoning_gt_output_rows": sum(a["reasoning_gt_output_rows"] for a in apps.values()),
            "apps": apps,
        }

    def date_bounds(self) -> tuple[str | None, str | None]:
        con = self._connect()
        try:
            row = con.execute("SELECT MIN(event_date) AS min_date, MAX(event_date) AS max_date FROM events").fetchone()
        finally:
            con.close()
        return row["min_date"], row["max_date"]

    def get_file_cache(self, app: str) -> dict[str, list[int]]:
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT path, mtime_ns, size FROM file_cache WHERE app = ?",
                (app,),
            ).fetchall()
        finally:
            con.close()
        return {row["path"]: [int(row["mtime_ns"]), int(row["size"])] for row in rows}

    def mark_files(self, app: str, files: list[dict[str, Any]], now: int | None = None) -> None:
        if not files:
            return
        now = int(now if now is not None else time.time())
        con = self._connect()
        try:
            with con:
                con.executemany(
                    """
                    INSERT INTO file_cache (app, path, mtime_ns, size, event_count, scanned_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(app, path) DO UPDATE SET
                        mtime_ns = excluded.mtime_ns,
                        size = excluded.size,
                        event_count = excluded.event_count,
                        scanned_at = excluded.scanned_at
                    """,
                    [
                        (
                            app,
                            f["path"],
                            int(f["mtime_ns"]),
                            int(f["size"]),
                            int(f.get("event_count") or 0),
                            now,
                        )
                        for f in files
                    ],
                )
        finally:
            con.close()

    def set_meta(self, key: str, value: str) -> None:
        con = self._connect()
        try:
            with con:
                con.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, str(value)),
                )
        finally:
            con.close()

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        con = self._connect()
        try:
            row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        finally:
            con.close()
        return row["value"] if row else default