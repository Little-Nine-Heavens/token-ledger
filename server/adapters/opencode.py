from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from .base import (
    AppScanResult,
    UsageEvent,
    normalize_epoch,
    path_basename,
    reconcile_total,
    safe_int,
    sqlite_ro,
    table_columns,
)


def _decode_json(raw: Any) -> Any:
    if isinstance(raw, (str, bytes, bytearray)):
        return json.loads(raw)
    return raw


def _scalar_text(value: Any) -> str | None:
    if value is None or isinstance(value, (bool, dict, list)):
        return None
    text = str(value).strip()
    return text or None


def _extract_session_model_provider(raw_model: Any) -> tuple[str | None, str | None]:
    """从 session/session_v2 的 model 字段提取模型与提供商（兼容 JSON 对象和旧纯字符串）。"""
    model_name: Any = None
    provider_name: Any = None
    if isinstance(raw_model, str) and raw_model:
        try:
            parsed = json.loads(raw_model)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            model_name = parsed.get("id") or parsed.get("modelID") or parsed.get("model")
            provider_name = parsed.get("providerID") or parsed.get("provider")
        elif not parsed:
            model_name = raw_model
    elif isinstance(raw_model, dict):
        model_name = raw_model.get("id") or raw_model.get("modelID") or raw_model.get("model")
        provider_name = raw_model.get("providerID") or raw_model.get("provider")
    return _scalar_text(model_name), _scalar_text(provider_name)


def _message_model_provider(data: dict[str, Any], sess: dict[str, Any]) -> tuple[str, str]:
    nested = data.get("model") if isinstance(data.get("model"), dict) else {}
    model_candidates = [
        _scalar_text(data.get("modelID")),
        _scalar_text(nested.get("id")),
        _scalar_text(nested.get("modelID")),
        _scalar_text(nested.get("model")),
    ]
    if data.get("model") is not None and not isinstance(data.get("model"), dict):
        model_candidates.append(_scalar_text(data.get("model")))
    model = next((c for c in model_candidates if c), None) or _scalar_text(sess.get("model")) or "未知模型"

    provider_candidates = [
        _scalar_text(data.get("providerID")),
        _scalar_text(nested.get("providerID")),
        _scalar_text(nested.get("provider")),
        _scalar_text(data.get("provider")),
    ]
    provider = next((c for c in provider_candidates if c), None) or _scalar_text(sess.get("provider")) or "opencode"
    return model, provider


def _load_session_map(
    con: sqlite3.Connection, table: str, project_map: dict[str, str]
) -> dict[str, dict[str, Any]]:
    session_map: dict[str, dict[str, Any]] = {}
    scols = table_columns(con, table)
    if "id" not in scols:
        return session_map
    select_cols = [c for c in ("id", "project_id", "directory", "model") if c in scols]
    for row in con.execute(f"SELECT {', '.join(select_cols)} FROM {table}"):
        sid = str(row["id"] or "")
        if not sid:
            continue
        model_name: str | None = None
        provider_name: str | None = None
        if "model" in select_cols and row["model"]:
            model_name, provider_name = _extract_session_model_provider(row["model"])
        project_id = str(row["project_id"] or "") if "project_id" in select_cols else ""
        directory = row["directory"] if "directory" in select_cols else None
        project = project_map.get(project_id) or path_basename(directory)
        session_map[sid] = {
            "project": project,
            "model": model_name,
            "provider": provider_name,
        }
    return session_map


def _usage_event(
    event_id: str,
    session_id: str,
    time_created: Any,
    data: dict[str, Any],
    detail: str,
    session_map: dict[str, dict[str, Any]],
) -> UsageEvent | None:
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        return None
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    input_tokens = safe_int(tokens.get("input"))
    raw_output = safe_int(tokens.get("output"))
    reasoning_tokens = safe_int(tokens.get("reasoning"))
    cache_read = safe_int(cache.get("read"))
    cache_write = safe_int(cache.get("write"))
    output_total = raw_output + reasoning_tokens
    components = input_tokens + cache_read + cache_write + output_total
    total_tokens, unknown_tokens = reconcile_total(components, safe_int(tokens.get("total")))
    if total_tokens <= 0:
        return None

    sess = session_map.get(session_id, {})
    model, provider = _message_model_provider(data, sess)
    ts = normalize_epoch(time_created)
    if ts <= 0 and isinstance(data.get("time"), dict):
        ts = normalize_epoch(data["time"].get("created"))

    native_cost: float | None = None
    raw_cost = data.get("cost")
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
        native_cost = float(raw_cost)
    elif isinstance(raw_cost, str):
        try:
            native_cost = float(raw_cost)
        except ValueError:
            native_cost = None

    return UsageEvent(
        event_key=f"opencode:{event_id}",
        app="opencode",
        source="opencode.db",
        ts=ts,
        session_id=session_id,
        project=sess.get("project"),
        model=model,
        provider=provider,
        input_tokens=input_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        output_tokens=output_total,
        reasoning_tokens=reasoning_tokens,
        unknown_tokens=unknown_tokens,
        total_tokens=total_tokens,
        calls=1,
        native_cost=native_cost,
        measurement="exact",
        detail=detail,
    )


class OpenCodeAdapter:
    app = "opencode"

    def __init__(self, db_path: str | Path | None = None) -> None:
        env_path = os.environ.get("OPENCODE_DB")
        default = Path(env_path).expanduser() if env_path else Path.home() / ".local/share/opencode/opencode.db"
        self.db_path = Path(db_path).expanduser() if db_path else default

    def scan(self, context: dict[str, Any] | None = None) -> AppScanResult:
        source = str(self.db_path)
        if not self.db_path.exists():
            return AppScanResult(
                app=self.app,
                status="not_found",
                detail="未找到 OpenCode 本地数据库",
                source_path=source,
            )

        con: sqlite3.Connection | None = None
        try:
            con = sqlite_ro(self.db_path)
            legacy_cols = table_columns(con, "message")
            v2_cols = table_columns(con, "session_message")
            legacy_ready = {"id", "session_id", "time_created", "data"}.issubset(legacy_cols)
            v2_ready = {"id", "session_id", "type", "data"}.issubset(v2_cols)
            if not legacy_ready and not v2_ready:
                return AppScanResult(
                    app=self.app,
                    status="error",
                    detail="OpenCode 数据库结构不匹配：缺少 message / session_message 表字段",
                    source_path=source,
                )

            project_map: dict[str, str] = {}
            if table_columns(con, "project"):
                pcols = table_columns(con, "project")
                fields = [c for c in ("id", "worktree", "name") if c in pcols]
                if "id" in fields:
                    for row in con.execute(f"SELECT {', '.join(fields)} FROM project"):
                        rid = str(row["id"])
                        name = row["name"] if "name" in fields and row["name"] else None
                        worktree = row["worktree"] if "worktree" in fields and row["worktree"] else None
                        value = str(name or path_basename(worktree) or "").strip()
                        if value:
                            project_map[rid] = value

            # 旧版 OpenCode 把会话写在 session，新版（约 1.18+）写在 session_v2；
            # 同时读取并以 v2 覆盖同 ID 记录，兼容升级后继续追加消息的会话。
            session_map = _load_session_map(con, "session", project_map)
            session_map.update(_load_session_map(con, "session_v2", project_map))

            events: list[UsageEvent] = []
            skipped = 0
            emitted_ids: set[str] = set()
            legacy_zero_ids: set[str] = set()
            compaction_count = 0

            # 1) 旧版 message 表（assistant 消息，包含旧会话的压缩摘要调用响应）。
            if legacy_ready:
                try:
                    rows = con.execute(
                        "SELECT id, session_id, time_created, data FROM message "
                        "WHERE json_extract(data, '$.role') = 'assistant'"
                    ).fetchall()
                except sqlite3.Error:
                    rows = con.execute("SELECT id, session_id, time_created, data FROM message").fetchall()

                for row in rows:
                    mid = str(row["id"] or "")
                    try:
                        data = _decode_json(row["data"])
                    except (json.JSONDecodeError, TypeError):
                        skipped += 1
                        continue
                    if not isinstance(data, dict) or data.get("role") != "assistant":
                        continue
                    session_id = str(row["session_id"] or "")
                    ev = _usage_event(
                        mid, session_id, row["time_created"], data, "assistant_message", session_map
                    )
                    if ev is None:
                        skipped += 1
                        if isinstance(data.get("tokens"), dict):
                            legacy_zero_ids.add(mid)
                        continue
                    events.append(ev)
                    emitted_ids.add(mid)

            # 2) 新版 session_message 表（assistant + compaction 均可能带 tokens，默认无 total 字段）。
            # 同一消息 ID 已由旧表入账则跳过，避免迁移期双表重叠时重复计数。
            if v2_ready:
                has_time = "time_created" in v2_cols
                select_cols = "id, session_id, time_created, type, data" if has_time else "id, session_id, type, data"
                for row in con.execute(
                    f"SELECT {select_cols} FROM session_message WHERE type IN ('assistant', 'compaction')"
                ):
                    mid = str(row["id"] or "")
                    if mid in emitted_ids:
                        continue
                    kind = str(row["type"] or "")
                    time_created = row["time_created"] if has_time else None
                    try:
                        data = _decode_json(row["data"])
                    except (json.JSONDecodeError, TypeError):
                        if kind == "assistant" and mid not in legacy_zero_ids:
                            skipped += 1
                        continue
                    if not isinstance(data, dict):
                        continue
                    session_id = str(row["session_id"] or "")
                    detail = "compaction_message" if kind == "compaction" else "assistant_message"
                    ev = _usage_event(mid, session_id, time_created, data, detail, session_map)
                    if ev is None:
                        # compaction 摘要记录本身可能只是状态文本，不带 tokens；仅统计 assistant 的零用量。
                        if kind == "assistant" and mid not in legacy_zero_ids:
                            skipped += 1
                        continue
                    events.append(ev)
                    emitted_ids.add(mid)
                    if kind == "compaction":
                        compaction_count += 1

            detail = f"已读取 {len(events)} 条助手消息"
            if compaction_count:
                detail += f"（含 {compaction_count} 条压缩摘要调用）"
            if skipped:
                detail += f"，跳过 {skipped} 条无用量记录"
            return AppScanResult(
                app=self.app,
                status="ok",
                detail=detail,
                source_path=source,
                events=events,
                skipped=skipped,
                extra={"skipped_records": skipped},
            )
        except (sqlite3.Error, OSError) as exc:
            return AppScanResult(
                app=self.app,
                status="error",
                detail=f"读取 OpenCode 数据失败：{type(exc).__name__}: {exc}",
                source_path=source,
            )
        finally:
            if con is not None:
                con.close()