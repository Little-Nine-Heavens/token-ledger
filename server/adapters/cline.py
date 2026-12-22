from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any

from .base import AppScanResult, UsageEvent, normalize_epoch, safe_int

EXTENSIONS = (
    ("saoudrizwan.claude-dev", "cline"),
    ("rooveterinaryinc.roo-cline", "roo-code"),
    ("kilocode.kilo-code", "kilo-code"),
)
EXT_LABELS = {ext: label for ext, label in EXTENSIONS}


class ClineAdapter:
    app = "cline"

    def __init__(self, home_dir: str | Path | None = None, storage_dir: str | Path | None = None) -> None:
        self.home_dir = Path(home_dir or Path.home()).expanduser()
        self._env_storage = os.environ.get("CLINE_STORAGE_DIR", "").strip()
        if storage_dir:
            self._roots = [Path(storage_dir).expanduser()]
        elif self._env_storage:
            self._roots = [Path(self._env_storage).expanduser()]
        else:
            roots: list[Path] = []
            appdata = os.environ.get("APPDATA")
            if appdata:
                roots.append(Path(appdata) / "Code" / "User" / "globalStorage")
            roots.extend(
                [
                    self.home_dir / "AppData" / "Roaming" / "Code" / "User" / "globalStorage",
                    self.home_dir / "Library" / "Application Support" / "Code" / "User" / "globalStorage",
                    self.home_dir / ".config" / "Code" / "User" / "globalStorage",
                ]
            )
            seen: set[str] = set()
            self._roots = []
            for r in roots:
                key = str(r).lower()
                if key not in seen:
                    seen.add(key)
                    self._roots.append(r)

    def _discover(self) -> tuple[list[tuple[Path, str, Path]], str]:
        found: list[tuple[Path, str, Path]] = []
        seen_files: set[str] = set()
        for root in self._roots:
            root_ext_label = EXT_LABELS.get(root.name)
            candidate_dirs: list[tuple[Path, str]] = []
            if root_ext_label and (root / "tasks").is_dir():
                # 允许环境变量直接指向某个扩展目录。
                candidate_dirs.append((root / "tasks", root_ext_label))
            else:
                for ext_id, label in EXTENSIONS:
                    tasks_dir = root / ext_id / "tasks"
                    if tasks_dir.is_dir():
                        candidate_dirs.append((tasks_dir, label))
                # 环境变量若指向某个 tasks 目录本身（非标准但便于测试），也按 cline 处理。
                if root.name == "tasks" and root.is_dir():
                    candidate_dirs.append((root, root_ext_label or "cline"))
            for tasks_dir, label in candidate_dirs:
                try:
                    ui_files = sorted(
                        p for p in tasks_dir.glob("*/ui_messages.json") if p.is_file()
                    )
                except OSError:
                    continue
                for path in ui_files:
                    try:
                        key = str(path.resolve())
                    except OSError:
                        key = str(path)
                    if key in seen_files:
                        continue
                    seen_files.add(key)
                    found.append((path, label, root))
        if self._env_storage:
            source = str(self._roots[0])
        else:
            # 优先展示实际命中的第一个根目录，否则回退默认路径。
            source = str(found[0][2]) if found else str(self._roots[0] if self._roots else self.home_dir)
        found.sort(key=lambda item: (item[1], item[0].as_posix()))
        return found, source

    def scan(self, context: dict[str, Any] | None = None) -> AppScanResult:
        discovered, source = self._discover()
        if not discovered:
            return AppScanResult(
                app=self.app,
                status="not_found",
                detail="未找到 Cline / Roo Code / Kilo Code 的本地任务记录",
                source_path=source,
            )

        current: list[tuple[Path, Any, str, str]] = []
        for path, label, _root in discovered:
            try:
                stat = path.stat()
            except OSError:
                continue
            current.append((path, stat, str(path.resolve()), label))
        if not current:
            return AppScanResult(
                app=self.app,
                status="not_found",
                detail="未找到可读取的 Cline 系任务记录",
                source_path=source,
            )

        sources = sorted({label for _, _, _, label in current})
        cached_files: dict[str, Any] = {}
        if context and isinstance(context.get("files"), dict):
            cached_files = context["files"]
        current_paths = {path_key for _, _, path_key, _ in current}
        unchanged = (
            bool(cached_files)
            and set(cached_files.keys()) == current_paths
            and all(
                int(cached_files[path_key][0]) == int(stat.st_mtime_ns)
                and int(cached_files[path_key][1]) == int(stat.st_size)
                for _, stat, path_key, _ in current
            )
        )
        if unchanged:
            return AppScanResult(
                app=self.app,
                status="ok",
                detail=f"{len(current)} 个任务文件未变化，使用本地缓存",
                source_path=source,
                extra={
                    "files_total": len(current),
                    "files_changed": 0,
                    "files_cached": len(current),
                    "full_scan": False,
                    "duplicates_merged": 0,
                    "skipped_records": 0,
                    "error_files": 0,
                    "sources": sources,
                },
            )

        events_by_key: dict[str, UsageEvent] = {}
        changed_files: list[dict[str, Any]] = []
        duplicates_merged = 0
        skipped_records = 0
        error_files = 0

        for path, stat, path_key, label in current:
            file_events = 0
            fallback_ts = int(stat.st_mtime)
            task_id = path.parent.name or "unknown-task"
            task_hash = hashlib.sha1(task_id.encode("utf-8", errors="replace")).hexdigest()[:12]
            try:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    data = json.load(fh)
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                error_files += 1
                continue
            if not isinstance(data, list):
                error_files += 1
                continue

            for idx, entry in enumerate(data):
                if not isinstance(entry, dict) or entry.get("say") != "api_req_started":
                    continue
                raw_text = entry.get("text")
                if isinstance(raw_text, dict):
                    payload = raw_text
                elif isinstance(raw_text, str):
                    try:
                        payload = json.loads(raw_text)
                    except json.JSONDecodeError:
                        skipped_records += 1
                        continue
                else:
                    continue
                if not isinstance(payload, dict):
                    continue

                input_tokens = safe_int(payload.get("tokensIn"))
                output_tokens = safe_int(payload.get("tokensOut"))
                cache_read = safe_int(payload.get("cacheReads"))
                cache_write = safe_int(payload.get("cacheWrites"))
                total_tokens = input_tokens + cache_read + cache_write + output_tokens
                if total_tokens <= 0:
                    skipped_records += 1
                    continue

                native_cost: float | None = None
                raw_cost = payload.get("cost")
                if raw_cost is not None and not isinstance(raw_cost, bool):
                    try:
                        cost_val = float(raw_cost)
                        if math.isfinite(cost_val) and cost_val >= 0:
                            native_cost = cost_val
                    except (TypeError, ValueError):
                        native_cost = None

                ts = (
                    normalize_epoch(entry.get("ts"))
                    or normalize_epoch(payload.get("ts"))
                    or fallback_ts
                )
                event_key = f"cline:{label}:{task_hash}:{idx}"
                event = UsageEvent(
                    event_key=event_key,
                    app=self.app,
                    source="tasks_ui_messages",
                    ts=ts,
                    session_id=task_id,
                    project=None,
                    model="未知模型",
                    provider=label,
                    input_tokens=input_tokens,
                    cache_read_tokens=cache_read,
                    cache_write_tokens=cache_write,
                    output_tokens=output_tokens,
                    reasoning_tokens=0,
                    unknown_tokens=0,
                    total_tokens=total_tokens,
                    calls=1,
                    native_cost=native_cost,
                    native_cost_currency="USD",
                    measurement="exact",
                    detail=label,
                )
                file_events += 1
                previous = events_by_key.get(event_key)
                if previous is not None:
                    duplicates_merged += 1
                    if event.total_tokens >= previous.total_tokens:
                        events_by_key[event_key] = event
                else:
                    events_by_key[event_key] = event

            changed_files.append(
                {
                    "path": path_key,
                    "mtime_ns": int(stat.st_mtime_ns),
                    "size": int(stat.st_size),
                    "event_count": file_events,
                }
            )

        events = list(events_by_key.values())
        detail_text = f"全量重扫 {len(changed_files)} 个任务文件，{len(events)} 条 API 请求记录"
        if cached_files:
            detail_text += "（任务记录有变化，已按当前文件重新汇总）"
        if duplicates_merged:
            detail_text += f"；合并重复 {duplicates_merged} 条"
        removed = len(set(cached_files.keys()) - current_paths) if cached_files else 0
        if removed:
            detail_text += f"；清理 {removed} 个已不存在的任务文件"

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
                "error_files": error_files,
                "sources": sources,
            },
        )