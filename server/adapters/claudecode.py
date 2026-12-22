from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .base import (
    AppScanResult,
    UsageEvent,
    normalize_epoch,
    path_basename,
    reconcile_total,
    safe_int,
)


class ClaudeCodeAdapter:
    app = "claudecode"

    def __init__(
        self,
        home_dir: str | Path | None = None,
        config_dir: str | Path | None = None,
        projects_dir: str | Path | None = None,
    ) -> None:
        env_home = os.environ.get("CLAUDE_CONFIG_DIR")
        base = (
            Path(config_dir).expanduser()
            if config_dir
            else (Path(env_home).expanduser() if env_home else Path(home_dir or Path.home()).expanduser() / ".claude")
        )
        self.config_dir = Path(base)
        self.projects_dir = Path(projects_dir).expanduser() if projects_dir else self.config_dir / "projects"

    def scan(self, context: dict[str, Any] | None = None) -> AppScanResult:
        source = str(self.projects_dir)
        if not self.projects_dir.exists() or not self.projects_dir.is_dir():
            return AppScanResult(
                app=self.app,
                status="not_found",
                detail="未找到 Claude Code 项目日志目录",
                source_path=source,
            )

        files = sorted(p for p in self.projects_dir.rglob("*.jsonl") if p.is_file())
        if not files:
            return AppScanResult(
                app=self.app,
                status="not_found",
                detail="Claude Code 项目目录中没有 JSONL 会话记录",
                source_path=source,
            )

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
                detail="未找到可读取的 Claude Code JSONL 会话记录",
                source_path=source,
            )

        cached_files: dict[str, Any] = {}
        if context and isinstance(context.get("files"), dict):
            cached_files = context["files"]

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
                    "skipped_records": 0,
                    "error_lines": 0,
                },
            )

        # 同一流式消息会多次写入最终 usage：按 (sessionId, requestId || message.id) 归并，
        # 只保留 total_tokens 最大的一次，避免重复计数。
        events_by_key: dict[str, UsageEvent] = {}
        changed_files: list[dict[str, Any]] = []
        duplicates_merged = 0
        skipped_records = 0
        error_lines = 0

        for path, stat, path_key in current:
            file_events = 0
            fallback_ts = int(stat.st_mtime)
            file_session_fallback = path.stem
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
                        rec_type = obj.get("type")
                        role = msg.get("role")
                        if not (rec_type == "assistant" or role == "assistant"):
                            continue

                        input_tokens = safe_int(usage.get("input_tokens"))
                        cache_read = safe_int(usage.get("cache_read_input_tokens"))
                        cache_write = safe_int(usage.get("cache_creation_input_tokens"))
                        output_tokens = safe_int(usage.get("output_tokens"))
                        # Anthropic/Claude 的 input_tokens 本身就是未缓存输入，不做减法。
                        components = input_tokens + cache_read + cache_write + output_tokens
                        source_total = safe_int(usage.get("total_tokens"))
                        total_tokens, unknown_tokens = reconcile_total(components, source_total)
                        if total_tokens <= 0:
                            skipped_records += 1
                            continue

                        session_id = str(obj.get("sessionId") or file_session_fallback).strip() or file_session_fallback
                        request_id = str(obj.get("requestId") or msg.get("id") or "").strip()
                        if not request_id:
                            request_id = hashlib.sha1(line.encode("utf-8", errors="replace")).hexdigest()[:20]
                        dedupe_material = f"{session_id}:{request_id}"
                        dedupe_hash = hashlib.sha1(dedupe_material.encode("utf-8", errors="replace")).hexdigest()[:20]
                        event_key = f"claudecode:{hashlib.sha1(session_id.encode('utf-8', errors='replace')).hexdigest()[:12]}:{dedupe_hash}"

                        raw_model = str(msg.get("model") or "").strip()
                        model = raw_model or "未知模型"
                        ts = normalize_epoch(obj.get("timestamp")) or normalize_epoch(obj.get("ts")) or fallback_ts
                        project = path_basename(obj.get("cwd"))
                        sidechain = bool(obj.get("isSidechain"))
                        detail = "subagent" if sidechain else "assistant_message"

                        event = UsageEvent(
                            event_key=event_key,
                            app=self.app,
                            source="projects_jsonl",
                            ts=ts,
                            session_id=session_id,
                            project=project,
                            model=model,
                            provider="anthropic",
                            input_tokens=input_tokens,
                            cache_read_tokens=cache_read,
                            cache_write_tokens=cache_write,
                            output_tokens=output_tokens,
                            reasoning_tokens=0,
                            unknown_tokens=unknown_tokens,
                            total_tokens=total_tokens,
                            calls=1,
                            native_cost=None,
                            native_cost_currency="USD",
                            measurement="exact",
                            detail=detail,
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
        detail_text = f"全量重扫 {len(changed_files)} 个文件，{len(events)} 条去重后用量"
        if cached_files:
            detail_text += "（日志有变化，已按当前文件重新汇总）"
        if duplicates_merged:
            detail_text += f"；合并流式更新 {duplicates_merged} 条"
        removed = len(set(cached_files.keys()) - current_paths) if cached_files else 0
        if removed:
            detail_text += f"；清理 {removed} 个已不存在的日志"

        return AppScanResult(
            app=self.app,
            status="ok",
            detail=detail_text,
            source_path=source,
            events=events,
            skipped=skipped_records,
            changed_files=changed_files,
            extra={
                "files_total": len(current),
                "files_changed": len(changed_files),
                "files_cached": 0,
                "full_scan": True,
                "duplicates_merged": duplicates_merged,
                "skipped_records": skipped_records,
                "error_lines": error_lines,
            },
        )