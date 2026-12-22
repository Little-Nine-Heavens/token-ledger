from __future__ import annotations

import hashlib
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


class WorkBuddyAdapter:
    app = "workbuddy"

    def __init__(
        self,
        home_dir: str | Path | None = None,
        projects_dir: str | Path | None = None,
        db_path: str | Path | None = None,
    ) -> None:
        env_home = os.environ.get("WORKBUDDY_HOME")
        base = Path(home_dir or env_home).expanduser() if (home_dir or env_home) else Path.home() / ".workbuddy"
        self.home_dir = Path(base)
        self.projects_dir = Path(projects_dir).expanduser() if projects_dir else self.home_dir / "projects"
        self.db_path = Path(db_path).expanduser() if db_path else self.home_dir / "workbuddy.db"

    def _load_sessions(self) -> dict[str, dict[str, Any]]:
        sessions: dict[str, dict[str, Any]] = {}
        if not self.db_path.exists():
            return sessions
        con: sqlite3.Connection | None = None
        try:
            con = sqlite_ro(self.db_path)
            cols = table_columns(con, "sessions")
            if "id" not in cols:
                return sessions
            wanted = [c for c in ("id", "model", "cwd") if c in cols]
            for row in con.execute(f"SELECT {', '.join(wanted)} FROM sessions"):
                sessions[str(row["id"])] = {
                    "model": str(row["model"]).strip() if "model" in wanted and row["model"] else None,
                    "cwd": row["cwd"] if "cwd" in wanted else None,
                }
        except (sqlite3.Error, OSError):
            # 会话表只用于补充模型/项目，读取失败不影响 JSONL 主数据。
            return sessions
        finally:
            if con is not None:
                con.close()
        return sessions

    def scan(self, context: dict[str, Any] | None = None) -> AppScanResult:
        source = str(self.projects_dir)
        if not self.projects_dir.exists() or not self.projects_dir.is_dir():
            return AppScanResult(
                app=self.app,
                status="not_found",
                detail="未找到 WorkBuddy 项目日志目录",
                source_path=source,
            )

        files = sorted(self.projects_dir.rglob("*.jsonl"))
        if not files:
            return AppScanResult(
                app=self.app,
                status="not_found",
                detail="WorkBuddy 项目目录中没有 JSONL 用量日志",
                source_path=source,
            )

        cached_files: dict[str, Any] = {}
        if context and isinstance(context.get("files"), dict):
            cached_files = context["files"]

        current: list[tuple[Path, Any, str]] = []
        for path in files:
            try:
                stat = path.stat()
            except OSError:
                continue
            current.append((path, stat, str(path.resolve())))
        if not current:
            return AppScanResult(
                app=self.app,
                status="not_found",
                detail="未找到可读取的 WorkBuddy JSONL 用量日志",
                source_path=source,
            )

        # 安全增量：只有“全部文件仍在、且 mtime_ns + size 全部未变”才直接复用缓存。
        # 只要有任何新增/改写/截断/删除，就全量重扫并由服务层原子替换 WorkBuddy 事件，
        # 避免文件被重写（例如会话 ID 变化）后旧 event_key 残留在缓存里导致重复计数。
        current_paths = {path_key for _, _, path_key in current}
        unchanged = (
            bool(cached_files)
            and set(cached_files.keys()) == current_paths
            and all(
                int(cached_files[path_key][0]) == int(stat.st_mtime_ns)
                and int(cached_files[path_key][1]) == int(stat.st_size)
                for _, stat, path_key in current
            )
        )
        if unchanged:
            return AppScanResult(
                app=self.app,
                status="ok",
                detail=f"{len(current)} 个文件未变化，使用本地缓存",
                source_path=source,
                extra={
                    "files_total": len(current),
                    "files_changed": 0,
                    "files_cached": len(current),
                    "full_scan": False,
                    "duplicates_merged": 0,
                    "error_lines": 0,
                    "skipped_records": 0,
                },
            )

        sessions = self._load_sessions()
        events_by_key: dict[str, UsageEvent] = {}
        changed_files: list[dict[str, Any]] = []
        duplicates_merged = 0
        skipped_records = 0
        error_lines = 0

        for path, stat, path_key in current:
            file_events = 0
            fallback_ts = int(stat.st_mtime)
            file_session_id = path.stem
            try:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if '"usage"' not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            error_lines += 1
                            continue
                        if not isinstance(obj, dict):
                            continue
                        msg = obj.get("message")
                        if not isinstance(msg, dict):
                            continue
                        usage = msg.get("usage")
                        if not isinstance(usage, dict):
                            continue

                        pd = obj.get("providerData") if isinstance(obj.get("providerData"), dict) else {}
                        raw_usage = pd.get("rawUsage") if isinstance(pd.get("rawUsage"), dict) else {}
                        session_id = str(obj.get("sessionId") or file_session_id)
                        sess = sessions.get(session_id, {})

                        message_id = pd.get("messageId") or obj.get("id")
                        if not message_id:
                            message_id = hashlib.sha1(line.encode("utf-8", errors="replace")).hexdigest()[:20]
                        event_key = f"workbuddy:{session_id}:{message_id}"

                        input_total = safe_int(usage.get("input_tokens"))
                        output_tokens = safe_int(usage.get("output_tokens"))
                        cache_read = min(safe_int(usage.get("cache_read_input_tokens")), input_total)
                        raw_cache_write = safe_int(raw_usage.get("cache_creation_input_tokens"))
                        cache_write = min(raw_cache_write, max(0, input_total - cache_read))
                        uncached_input = max(0, input_total - cache_read - cache_write)
                        reasoning_tokens = min(safe_int(raw_usage.get("completion_thinking_tokens")), output_tokens)

                        components = uncached_input + cache_read + cache_write + output_tokens
                        source_total = safe_int(usage.get("total_tokens")) or (input_total + output_tokens)
                        total_tokens, unknown_tokens = reconcile_total(components, source_total)
                        if total_tokens <= 0:
                            skipped_records += 1
                            continue

                        model = pd.get("model") or pd.get("requestModelId") or sess.get("model") or "未知模型"
                        model = str(model).strip() or "未知模型"
                        ts = normalize_epoch(obj.get("timestamp")) or fallback_ts
                        project = path_basename(obj.get("cwd")) or path_basename(sess.get("cwd"))

                        event = UsageEvent(
                            event_key=event_key,
                            app=self.app,
                            source="projects_jsonl",
                            ts=ts,
                            session_id=session_id,
                            project=project,
                            model=model,
                            provider="workbuddy",
                            input_tokens=uncached_input,
                            cache_read_tokens=cache_read,
                            cache_write_tokens=cache_write,
                            output_tokens=output_tokens,
                            reasoning_tokens=reasoning_tokens,
                            unknown_tokens=unknown_tokens,
                            total_tokens=total_tokens,
                            calls=1,
                            native_cost=None,
                            measurement="exact",
                            detail="response",
                        )
                        file_events += 1
                        previous = events_by_key.get(event_key)
                        if previous is not None:
                            duplicates_merged += 1
                            if event.total_tokens >= previous.total_tokens:
                                events_by_key[event_key] = event
                        else:
                            events_by_key[event_key] = event
            except OSError:
                continue

            changed_files.append(
                {
                    "path": path_key,
                    "mtime_ns": int(stat.st_mtime_ns),
                    "size": int(stat.st_size),
                    "event_count": file_events,
                }
            )

        events = list(events_by_key.values())
        detail = f"全量重扫 {len(changed_files)} 个文件，{len(events)} 条去重后用量"
        if cached_files:
            detail += "（日志有变化，已按当前文件重新汇总）"
        if duplicates_merged:
            detail += f"；合并重复 {duplicates_merged} 条"
        removed = len(set(cached_files.keys()) - current_paths) if cached_files else 0
        if removed:
            detail += f"；清理 {removed} 个已不存在的日志"

        return AppScanResult(
            app=self.app,
            status="ok",
            detail=detail,
            source_path=source,
            events=events,
            skipped=skipped_records,
            changed_files=changed_files,
            extra={
                "files_total": len(files),
                "files_changed": len(changed_files),
                "files_cached": 0,
                "full_scan": True,
                "duplicates_merged": duplicates_merged,
                "error_lines": error_lines,
                "skipped_records": skipped_records,
            },
        )