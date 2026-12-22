from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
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

try:  # Python 回退模式解析 .jsonl.zst 压缩 rollout；Rust 核心始终内置 zstd。
    import zstandard as _zstd
except Exception:  # pragma: no cover - 缺少依赖时优雅降级
    _zstd = None


_PLAN_TYPE_RE = re.compile(r'"plan_type"\s*:\s*"([A-Za-z0-9_-]{1,32})"')
_ROLLOUT_NAME_RE = re.compile(
    r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-"
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
    r"(?:[_.]|$)"
)
_PLAN_NAMES = {
    "plus": "ChatGPT Plus",
    "pro": "ChatGPT Pro",
    "team": "ChatGPT Team",
    "business": "ChatGPT Business",
    "enterprise": "ChatGPT Enterprise",
    "edu": "ChatGPT Edu",
    "free": "ChatGPT Free",
}

# 派生缓存只保存用量数值与 response_id 的 SHA1 去重指纹（无正文、无凭据、无路径以外内容）。
# v2：逐次记录四项拆分 + 真实时间戳 + 模型 + 旧格式 token_count 兜底 + session_meta 最小元数据。
ROLLOUT_CACHE_VERSION = 2
_CACHE_LOCK = threading.Lock()


def detect_codex_plan_type(sessions_dir: Path, *, tail_bytes: int = 512 * 1024, max_files: int = 5) -> str | None:
    """只读 rollout 文件尾部，提取本地限流事件里的 plan_type。

    不解析正文、不读取凭据、不联网；只用于提示“订阅套餐参考价≠官方账单”。
    找不到时返回 None，不影响线程汇总统计。
    """
    if not sessions_dir.exists() or not sessions_dir.is_dir():
        return None
    try:
        candidates: list[tuple[int, Path]] = []
        for path in sessions_dir.rglob("*.jsonl"):
            try:
                st = path.stat()
            except OSError:
                continue
            candidates.append((st.st_mtime_ns, path))
    except OSError:
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    for _, path in candidates[:max_files]:
        try:
            size = path.stat().st_size
            with path.open("rb") as fh:
                if size > tail_bytes:
                    fh.seek(size - tail_bytes)
                tail = fh.read(tail_bytes).decode("utf-8", errors="replace")
        except OSError:
            continue
        matches = _PLAN_TYPE_RE.findall(tail)
        if matches:
            value = matches[-1].strip().lower()
            if value:
                return value
    return None


def plan_type_label(plan_type: str | None) -> str | None:
    if not plan_type:
        return None
    return _PLAN_NAMES.get(plan_type, plan_type)


def rollout_thread_id(path: Path) -> str | None:
    """从 Codex rollout 文件名解析线程 UUID；非标准文件名返回 None。"""
    match = _ROLLOUT_NAME_RE.match(path.name)
    if not match:
        return None
    return match.group(1).lower()


def _is_rollout_file(path: Path) -> bool:
    name = path.name
    if ".repaired" in name:
        # 本地修复副本（*.repaired-*.jsonl）是旧快照的完整复制，且规范 .jsonl.zst 通常
        # 比它更新；纳入会按 response_id 重复计数，因此明确排除。
        return False
    return name.endswith(".jsonl") or name.endswith(".jsonl.zst")


def collect_rollout_files(sessions_dir: Path) -> list[Path]:
    """列出 sessions/ 与同级 archived_sessions/ 下所有规范 rollout（含压缩段）。"""
    if not sessions_dir.exists():
        return []
    roots: list[Path] = []
    candidates = [sessions_dir, sessions_dir.parent / "archived_sessions"]
    seen_roots: set[str] = set()
    for root in candidates:
        key = str(root)
        if key in seen_roots:
            continue
        seen_roots.add(key)
        try:
            if root.is_dir():
                roots.append(root)
        except OSError:
            continue
    found: dict[str, Path] = {}
    for root in roots:
        try:
            for path in root.rglob("*"):
                try:
                    if path.is_file() and _is_rollout_file(path) and rollout_thread_id(path):
                        found[str(path)] = path
                except OSError:
                    continue
        except OSError:
            continue
    return [found[k] for k in sorted(found)]


def _sha1_hex(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8", errors="replace")).hexdigest()


def _first_int(obj: dict[str, Any], keys: tuple[str, ...]) -> int:
    for key in keys:
        if key in obj and obj[key] is not None:
            return safe_int(obj[key])
    return 0


def _usage_breakdown(usage: Any) -> tuple[int, int, int, int, int, int] | None:
    """把 Codex usage 折算为 (未缓存输入, 缓存读, 缓存写, 输出, 推理, 总量)。

    - input_tokens 已包含 cached_input_tokens，必须扣除避免双算。
    - reasoning_output_tokens 是 output_tokens 的子集，不重复计入总量。
    - 源 total_tokens 大于拆分和时，差额进入总量（调用方据此记 unknown）。
    """
    if not isinstance(usage, dict):
        return None
    input_total = _first_int(usage, ("input_tokens", "input"))
    cache_read = _first_int(
        usage, ("cached_input_tokens", "cache_read_input_tokens", "cache_read_tokens")
    )
    cache_write = _first_int(
        usage, ("cache_write_input_tokens", "cache_write_tokens")
    )
    output = _first_int(usage, ("output_tokens", "output"))
    reasoning = _first_int(usage, ("reasoning_output_tokens", "reasoning_tokens"))
    uncached_input = max(0, input_total - cache_read)
    components = uncached_input + cache_read + cache_write + output
    raw_total = usage.get("total_tokens")
    source_total = safe_int(raw_total) if raw_total is not None else 0
    total, _unknown = reconcile_total(components, source_total)
    if total <= 0:
        return None
    return (uncached_input, cache_read, cache_write, output, reasoning, total)


def _usage_from_totals(usage: Any) -> tuple[int, int, int, int, int, int] | None:
    parsed = _usage_breakdown(usage)
    if parsed is not None:
        return parsed
    if isinstance(usage, dict):
        total = safe_int(usage.get("total_tokens"))
        if total > 0:
            return (0, 0, 0, 0, 0, total)
    return None


def _read_rollout_summary(path: Path, tid: str) -> dict[str, Any] | None:
    """流式解析单个 rollout，返回逐次记录摘要（仅数值 + response 哈希）。

    记录结构（cache v2）：
      records: [[rid_hash, ts, model, uncached_input, cache_read, cache_write, output, reasoning, total], ...]
      legacy:  [ts, model, uncached_input, cache_read, cache_write, output, reasoning, total] | None
      meta:    {"project", "model", "model_provider", "thread_source", "ts"}
    """
    is_zst = path.name.endswith(".jsonl.zst")
    if is_zst and _zstd is None:
        return None
    st = path.stat()
    mtime_s = int(st.st_mtime)
    summary: dict[str, Any] = {
        "tid": tid,
        "size": int(st.st_size),
        "mtime_ns": int(st.st_mtime_ns),
        "records": [],
        "legacy": None,
        "meta": {
            "project": None,
            "model": "",
            "model_provider": "openai",
            "thread_source": "",
            "ts": mtime_s,
        },
    }
    fh = None
    buf = None
    try:
        fh = path.open("rb")
        if is_zst:
            reader = _zstd.ZstdDecompressor().stream_reader(fh, closefd=True)
            buf = io.BufferedReader(reader, buffer_size=4 * 1024 * 1024)
        else:
            buf = fh

        current_model = ""
        meta: dict[str, Any] = summary["meta"]
        meta_ts = 0
        last_ts = 0
        seen: dict[str, list[Any]] = {}
        fallback_seq = 0
        last_tc_usage: tuple[int, int, int, int, int, int] | None = None
        last_tc_ts = 0
        last_tc_model = ""

        for line in buf:
            if not (
                b'"token_usage_record"' in line
                or b'"token_count"' in line
                or b'"session_meta"' in line
                or b'"turn_context"' in line
                or b'"thread_settings"' in line
            ):
                continue
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(obj, dict):
                continue
            line_type = obj.get("type")
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                continue
            line_ts = normalize_epoch(obj.get("timestamp"))
            if line_ts > 0:
                last_ts = line_ts

            if line_type == "session_meta":
                cwd = payload.get("cwd")
                project = path_basename(cwd)
                if project and not meta.get("project"):
                    meta["project"] = project
                m = payload.get("model")
                if isinstance(m, str) and m.strip() and not meta.get("model"):
                    meta["model"] = m.strip()
                    if not current_model:
                        current_model = m.strip()
                prov = payload.get("model_provider")
                if isinstance(prov, str) and prov.strip():
                    meta["model_provider"] = prov.strip()
                ts_source = payload.get("thread_source")
                if isinstance(ts_source, str) and ts_source.strip():
                    meta["thread_source"] = ts_source.strip()
                elif isinstance(payload.get("source"), str) and str(payload.get("source")).strip():
                    meta["thread_source"] = str(payload.get("source")).strip()
                ts_meta = normalize_epoch(payload.get("timestamp")) or line_ts
                if ts_meta > 0 and (meta_ts == 0 or ts_meta < meta_ts):
                    meta_ts = ts_meta
            elif line_type == "turn_context":
                m = payload.get("model")
                if isinstance(m, str) and m.strip():
                    current_model = m.strip()
                    if not meta.get("model"):
                        meta["model"] = current_model
                cwd = payload.get("cwd")
                project = path_basename(cwd)
                if project and not meta.get("project"):
                    meta["project"] = project
            elif line_type == "token_usage_record":
                tid2 = str(payload.get("thread_id") or "")
                if tid2 and tid2.lower() != tid:
                    continue
                rid = str(payload.get("response_id") or "")
                if rid:
                    rid_hash = _sha1_hex(f"{tid}|{rid}")
                else:
                    fallback_seq += 1
                    rid_hash = _sha1_hex(f"{tid}|#{fallback_seq}|{path.name}")
                parsed = _usage_breakdown(payload.get("usage"))
                if parsed is None:
                    continue
                uncached, cache_read, cache_write, output, reasoning, total = parsed
                rec_model = payload.get("model")
                if not isinstance(rec_model, str) or not rec_model.strip():
                    rec_model = current_model
                else:
                    rec_model = rec_model.strip()
                rec_ts = line_ts or last_ts or mtime_s
                if rec_ts <= 0:
                    rec_ts = mtime_s
                record = [
                    rid_hash,
                    int(rec_ts),
                    str(rec_model or ""),
                    int(uncached),
                    int(cache_read),
                    int(cache_write),
                    int(output),
                    int(reasoning),
                    int(total),
                ]
                prev = seen.get(rid_hash)
                if prev is None or int(record[8]) > int(prev[8]):
                    seen[rid_hash] = record
            elif line_type == "event_msg":
                ptype = payload.get("type")
                if ptype == "token_count":
                    info = payload.get("info")
                    if isinstance(info, dict):
                        total_usage = info.get("total_token_usage")
                        if isinstance(total_usage, dict):
                            parsed = _usage_from_totals(total_usage)
                            if parsed is not None:
                                last_tc_usage = parsed
                                last_tc_ts = line_ts or last_ts or mtime_s
                                last_tc_model = current_model
                elif ptype == "thread_settings":
                    settings = payload.get("thread_settings")
                    if isinstance(settings, dict):
                        m = settings.get("model")
                        if isinstance(m, str) and m.strip():
                            current_model = m.strip()
                            if not meta.get("model"):
                                meta["model"] = current_model

        summary["records"] = list(seen.values())
        if not summary["records"] and last_tc_usage is not None:
            uncached, cache_read, cache_write, output, reasoning, total = last_tc_usage
            summary["legacy"] = [
                int(last_tc_ts or last_ts or mtime_s),
                str(last_tc_model or current_model or ""),
                int(uncached),
                int(cache_read),
                int(cache_write),
                int(output),
                int(reasoning),
                int(total),
            ]
        meta["ts"] = int(meta_ts or last_ts or mtime_s)
    except (OSError, ValueError):
        return None
    finally:
        try:
            if buf is not None:
                buf.close()
            elif fh is not None:
                fh.close()
        except OSError:
            pass
    return summary


def _valid_record(value: Any) -> list[Any] | None:
    if not isinstance(value, list) or len(value) != 9:
        return None
    try:
        return [
            str(value[0]),
            int(value[1]),
            str(value[2] or ""),
            max(0, int(value[3])),
            max(0, int(value[4])),
            max(0, int(value[5])),
            max(0, int(value[6])),
            max(0, int(value[7])),
            max(0, int(value[8])),
        ]
    except (TypeError, ValueError):
        return None


def _valid_legacy(value: Any) -> list[Any] | None:
    if not isinstance(value, list) or len(value) != 8:
        return None
    try:
        return [
            int(value[0]),
            str(value[1] or ""),
            max(0, int(value[2])),
            max(0, int(value[3])),
            max(0, int(value[4])),
            max(0, int(value[5])),
            max(0, int(value[6])),
            max(0, int(value[7])),
        ]
    except (TypeError, ValueError):
        return None


def _valid_entry(entry: Any, tid: str) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    try:
        if str(entry.get("tid") or "").lower() != tid:
            return None
        size = int(entry.get("size", -1))
        mtime_ns = int(entry.get("mtime_ns", -1))
    except (TypeError, ValueError):
        return None
    raw_records = entry.get("records")
    if not isinstance(raw_records, list):
        return None
    records = [r for r in (_valid_record(x) for x in raw_records) if r is not None]
    legacy = _valid_legacy(entry.get("legacy")) if entry.get("legacy") else None
    meta_in = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
    meta = {
        "project": meta_in.get("project") if isinstance(meta_in.get("project"), str) else None,
        "model": str(meta_in.get("model") or ""),
        "model_provider": str(meta_in.get("model_provider") or "openai"),
        "thread_source": str(meta_in.get("thread_source") or ""),
        "ts": safe_int(meta_in.get("ts")),
    }
    return {
        "tid": tid,
        "size": size,
        "mtime_ns": mtime_ns,
        "records": records,
        "legacy": legacy,
        "meta": meta,
    }


def _load_rollout_cache(cache_path: Path | None) -> dict[str, dict[str, Any]]:
    if cache_path is None:
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    if not isinstance(data, dict) or data.get("version") != ROLLOUT_CACHE_VERSION:
        return {}
    files = data.get("files")
    if not isinstance(files, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, raw in files.items():
        path = Path(str(key))
        tid = rollout_thread_id(path)
        if not tid:
            continue
        entry = _valid_entry(raw, tid)
        if entry is not None:
            out[str(key)] = entry
    return out


def _save_rollout_cache(cache_path: Path | None, files: dict[str, dict[str, Any]]) -> None:
    if cache_path is None:
        return
    with _CACHE_LOCK:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_name(cache_path.name + ".tmp")
            payload = {"version": ROLLOUT_CACHE_VERSION, "files": files}
            tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, cache_path)
        except OSError:
            pass


def _cache_entry_matches(entry: dict[str, Any] | None, st: os.stat_result, tid: str) -> bool:
    if not isinstance(entry, dict):
        return False
    try:
        return (
            str(entry.get("tid") or "").lower() == tid
            and int(entry.get("size", -1)) == int(st.st_size)
            and int(entry.get("mtime_ns", -1)) == int(st.st_mtime_ns)
        )
    except (TypeError, ValueError):
        return False


def scan_codex_rollouts(
    sessions_dir: Path,
    *,
    cache_path: Path | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
    """扫描 Codex rollout 并按线程分组返回逐文件摘要与统计。"""
    stats = {
        "rollout_files": 0,
        "rollout_files_parsed": 0,
        "rollout_files_cached": 0,
        "rollout_parse_errors": 0,
        "rollout_compressed_files": 0,
        "rollout_no_record_files": 0,
    }
    paths = collect_rollout_files(sessions_dir)
    cached = _load_rollout_cache(cache_path)
    by_tid: dict[str, list[dict[str, Any]]] = {}
    new_cache: dict[str, dict[str, Any]] = {}
    pending: list[tuple[str, Path, str, os.stat_result]] = []
    for path in paths:
        tid = rollout_thread_id(path)
        if not tid:
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        key = str(path)
        stats["rollout_files"] += 1
        if path.name.endswith(".jsonl.zst"):
            stats["rollout_compressed_files"] += 1
        entry = cached.get(key)
        if _cache_entry_matches(entry, st, tid):
            new_cache[key] = entry
            by_tid.setdefault(tid, []).append(entry)
            stats["rollout_files_cached"] += 1
        else:
            pending.append((key, path, tid, st))

    if pending:
        parsed_rows: list[tuple[str, dict[str, Any] | None]] = []

        def work(item: tuple[str, Path, str, os.stat_result]) -> tuple[str, dict[str, Any] | None]:
            key, path, tid, _st = item
            try:
                return key, _read_rollout_summary(path, tid)
            except Exception:
                return key, None

        if len(pending) > 1:
            workers = max(1, min(8, os.cpu_count() or 4))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                parsed_rows = list(pool.map(work, pending))
        else:
            parsed_rows = [work(pending[0])]
        for key, entry in parsed_rows:
            if entry is None:
                stats["rollout_parse_errors"] += 1
                continue
            stats["rollout_files_parsed"] += 1
            new_cache[key] = entry
            by_tid.setdefault(str(entry["tid"]), []).append(entry)

    if cache_path is not None and (pending or len(new_cache) != len(cached)):
        _save_rollout_cache(cache_path, new_cache)

    for entries in by_tid.values():
        for entry in entries:
            if len(entry.get("records") or []) == 0 and entry.get("legacy"):
                stats["rollout_no_record_files"] += 1
    return by_tid, stats


def _local_date(ts: int) -> str:
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return "1970-01-01"


def merge_codex_rollouts(
    entries: list[dict[str, Any]],
    *,
    fallback_model: str = "",
) -> dict[str, Any]:
    """线程级跨文件合并：response_id 哈希去重 + 按 (event_date, model) 四项聚合。"""
    unique: dict[str, list[Any]] = {}
    duplicate_records = 0
    legacy_rows: list[list[Any]] = []
    meta = {"project": None, "model": "", "model_provider": "openai", "thread_source": "", "ts": 0}
    for entry in entries:
        emeta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        if not meta["project"] and isinstance(emeta.get("project"), str) and emeta.get("project"):
            meta["project"] = emeta.get("project")
        if not meta["model"] and isinstance(emeta.get("model"), str) and emeta.get("model"):
            meta["model"] = str(emeta.get("model"))
        if isinstance(emeta.get("model_provider"), str) and emeta.get("model_provider"):
            meta["model_provider"] = str(emeta.get("model_provider"))
        if not meta["thread_source"] and isinstance(emeta.get("thread_source"), str) and emeta.get("thread_source"):
            meta["thread_source"] = str(emeta.get("thread_source"))
        if int(emeta.get("ts") or 0) > meta["ts"]:
            meta["ts"] = int(emeta.get("ts") or 0)
        for raw in entry.get("records") or []:
            rec = _valid_record(raw)
            if rec is None:
                continue
            prev = unique.get(rec[0])
            if prev is None:
                unique[rec[0]] = rec
            else:
                duplicate_records += 1
                if int(rec[8]) > int(prev[8]):
                    unique[rec[0]] = rec
        leg = _valid_legacy(entry.get("legacy")) if entry.get("legacy") else None
        if leg is not None:
            legacy_rows.append(leg)

    def model_for(value: str) -> str:
        return value or fallback_model or meta.get("model") or "未知模型"

    exact: dict[tuple[str, str], dict[str, Any]] = {}
    for rec in unique.values():
        _h, ts, model, uncached, cr, cw, out, reasoning, total = rec
        key = (_local_date(ts), model_for(model))
        agg = exact.get(key)
        if agg is None:
            agg = {
                "ts": int(ts),
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "total_tokens": 0,
                "calls": 0,
            }
            exact[key] = agg
        agg["ts"] = max(int(agg["ts"]), int(ts))
        agg["input_tokens"] += int(uncached)
        agg["cache_read_tokens"] += int(cr)
        agg["cache_write_tokens"] += int(cw)
        agg["output_tokens"] += int(out)
        agg["reasoning_tokens"] += int(reasoning)
        agg["total_tokens"] += int(total)
        agg["calls"] += 1

    legacy: dict[tuple[str, str], dict[str, Any]] = {}
    for row in legacy_rows:
        ts, model, uncached, cr, cw, out, reasoning, total = row
        key = (_local_date(ts), model_for(model))
        agg = legacy.get(key)
        if agg is None:
            agg = {
                "ts": int(ts),
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "total_tokens": 0,
                "calls": 0,
            }
            legacy[key] = agg
        agg["ts"] = max(int(agg["ts"]), int(ts))
        agg["input_tokens"] += int(uncached)
        agg["cache_read_tokens"] += int(cr)
        agg["cache_write_tokens"] += int(cw)
        agg["output_tokens"] += int(out)
        agg["reasoning_tokens"] += int(reasoning)
        agg["total_tokens"] += int(total)

    total_tokens = sum(a["total_tokens"] for a in exact.values()) + sum(
        a["total_tokens"] for a in legacy.values()
    )
    return {
        "exact": exact,
        "legacy": legacy,
        "total": int(total_tokens),
        "calls": len(unique),
        "duplicate_records": duplicate_records,
        "meta": meta,
    }


def _event_from_bucket(
    *,
    app: str,
    source: str,
    event_key: str,
    tid: str,
    project: str | None,
    model: str,
    provider: str,
    bucket: dict[str, Any],
    measurement: str,
    detail: str,
) -> UsageEvent:
    input_tokens = int(bucket["input_tokens"])
    cache_read = int(bucket["cache_read_tokens"])
    cache_write = int(bucket["cache_write_tokens"])
    output = int(bucket["output_tokens"])
    total = int(bucket["total_tokens"])
    components = input_tokens + cache_read + cache_write + output
    total, unknown = reconcile_total(components, total)
    return UsageEvent(
        event_key=event_key,
        app=app,
        source=source,
        ts=int(bucket["ts"]),
        session_id=tid,
        project=project,
        model=model,
        provider=provider,
        input_tokens=input_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        output_tokens=output,
        reasoning_tokens=int(bucket["reasoning_tokens"]),
        unknown_tokens=unknown,
        total_tokens=total,
        calls=int(bucket.get("calls") or 0),
        native_cost=None,
        measurement=measurement,
        detail=detail,
    )


def _emit_rollout_events(
    merged: dict[str, Any],
    *,
    tid: str,
    project: str | None,
    provider: str,
    detail_exact: str,
    detail_legacy: str,
) -> list[UsageEvent]:
    events: list[UsageEvent] = []
    for (date, model), bucket in sorted(merged["exact"].items()):
        events.append(
            _event_from_bucket(
                app="codex",
                source="rollout",
                event_key=f"codex:{tid}:{date}:{model}",
                tid=tid,
                project=project,
                model=model,
                provider=provider,
                bucket=bucket,
                measurement="exact",
                detail=detail_exact,
            )
        )
    for (date, model), bucket in sorted(merged["legacy"].items()):
        events.append(
            _event_from_bucket(
                app="codex",
                source="rollout_legacy",
                event_key=f"codex:{tid}:{date}:{model}:legacy",
                tid=tid,
                project=project,
                model=model,
                provider=provider,
                bucket=bucket,
                measurement="aggregate",
                detail=detail_legacy,
            )
        )
    return events


class CodexAdapter:
    app = "codex"

    def __init__(
        self,
        state_db_path: str | Path | None = None,
        sessions_dir: str | Path | None = None,
        cache_path: str | Path | None = None,
    ) -> None:
        env_path = os.environ.get("CODEX_STATE_DB")
        default = Path(env_path).expanduser() if env_path else Path.home() / ".codex/state_5.sqlite"
        self.db_path = Path(state_db_path).expanduser() if state_db_path else default
        env_sessions = os.environ.get("CODEX_SESSIONS_DIR")
        if sessions_dir is not None:
            self.sessions_dir = Path(sessions_dir).expanduser()
        elif env_sessions:
            self.sessions_dir = Path(env_sessions).expanduser()
        else:
            self.sessions_dir = self.db_path.parent / "sessions"
        self.cache_path = Path(cache_path).expanduser() if cache_path else None

    def scan(self, context: dict[str, Any] | None = None) -> AppScanResult:
        source = str(self.db_path)
        if not self.db_path.exists():
            return AppScanResult(
                app=self.app,
                status="not_found",
                detail="未找到 Codex 本地线程数据库",
                source_path=source,
            )

        con: sqlite3.Connection | None = None
        try:
            con = sqlite_ro(self.db_path)
            cols = table_columns(con, "threads")
            if not {"id", "tokens_used"}.issubset(cols):
                return AppScanResult(
                    app=self.app,
                    status="error",
                    detail="Codex 数据库结构不匹配：缺少 threads 表字段",
                    source_path=source,
                )

            wanted = [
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
                "rollout_path",
                "archived",
            ]
            select_cols = [c for c in wanted if c in cols]
            rows = con.execute(f"SELECT {', '.join(select_cols)} FROM threads").fetchall()

            cache_path = self.cache_path
            if isinstance(context, dict) and context.get("cache_path"):
                cache_path = Path(str(context["cache_path"])).expanduser()
            rollout_by_tid, rollout_stats = scan_codex_rollouts(self.sessions_dir, cache_path=cache_path)

            events: list[UsageEvent] = []
            skipped = 0
            auto_threads = 0
            total_rows = 0
            threads_with_usage = 0
            db_tokens_sum = 0
            rollout_tokens_sum = 0
            rollout_threads = 0
            threads_recalibrated = 0
            tokens_added_vs_db = 0
            tokens_removed_vs_db = 0
            rollout_calls = 0
            duplicate_records = 0
            exact_events = 0
            legacy_events = 0
            orphan_threads = 0
            orphan_tokens = 0
            seen_tids: set[str] = set()

            for row in rows:
                total_rows += 1
                tid = str(row["id"] or "")
                tid_key = tid.lower()
                seen_tids.add(tid_key)
                db_total = safe_int(row["tokens_used"])
                db_tokens_sum += db_total
                entries = rollout_by_tid.get(tid_key, [])

                ts = 0
                for field in ("updated_at_ms", "updated_at", "created_at_ms", "created_at"):
                    if field in select_cols and row[field]:
                        ts = normalize_epoch(row[field])
                        if ts > 0:
                            break

                thread_source = str(row["thread_source"] or "") if "thread_source" in select_cols else ""
                if thread_source in ("guardian_review", "subagent"):
                    auto_threads += 1

                model = str(row["model"] or "").strip() if "model" in select_cols else ""
                provider = str(row["model_provider"] or "").strip() if "model_provider" in select_cols else ""
                cwd = row["cwd"] if "cwd" in select_cols else None
                project = path_basename(cwd)

                merged = merge_codex_rollouts(entries, fallback_model=model) if entries else None
                roll_total = int(merged["total"]) if merged else 0
                used_rollout = roll_total > 0
                total = roll_total if used_rollout else db_total
                if total <= 0:
                    skipped += 1
                    continue
                threads_with_usage += 1

                if used_rollout and merged is not None:
                    rollout_threads += 1
                    rollout_tokens_sum += roll_total
                    rollout_calls += int(merged["calls"])
                    duplicate_records += int(merged["duplicate_records"])
                    if roll_total != db_total:
                        threads_recalibrated += 1
                        if roll_total > db_total:
                            tokens_added_vs_db += roll_total - db_total
                        else:
                            tokens_removed_vs_db += db_total - roll_total
                    emitted = _emit_rollout_events(
                        merged,
                        tid=tid,
                        project=project,
                        provider=provider or "openai",
                        detail_exact="thread+rollout",
                        detail_legacy="rollout_legacy_token_count",
                    )
                    events.extend(emitted)
                    exact_events += len(merged["exact"])
                    legacy_events += len(merged["legacy"])
                else:
                    events.append(
                        UsageEvent(
                            event_key=f"codex:{tid}",
                            app=self.app,
                            source="state_5.sqlite",
                            ts=ts,
                            session_id=tid,
                            project=project,
                            model=model or "未知模型",
                            provider=provider or "openai",
                            input_tokens=0,
                            cache_read_tokens=0,
                            cache_write_tokens=0,
                            output_tokens=0,
                            reasoning_tokens=0,
                            unknown_tokens=db_total,
                            total_tokens=db_total,
                            calls=0,
                            native_cost=None,
                            measurement="aggregate",
                            detail="thread",
                        )
                    )

            # 孤儿 rollout 补采：存在于 sessions/archived_sessions，但不在 threads 表中的线程。
            for tid_key in sorted(rollout_by_tid):
                if tid_key in seen_tids:
                    continue
                merged = merge_codex_rollouts(rollout_by_tid[tid_key])
                roll_total = int(merged["total"])
                if roll_total <= 0:
                    continue
                orphan_threads += 1
                orphan_tokens += roll_total
                rollout_calls += int(merged["calls"])
                duplicate_records += int(merged["duplicate_records"])
                meta = merged["meta"]
                emitted = _emit_rollout_events(
                    merged,
                    tid=tid_key,
                    project=meta.get("project"),
                    provider=str(meta.get("model_provider") or "openai"),
                    detail_exact="orphan_rollout",
                    detail_legacy="orphan_rollout_legacy",
                )
                events.extend(emitted)
                exact_events += len(merged["exact"])
                legacy_events += len(merged["legacy"])

            plan_type = detect_codex_plan_type(self.sessions_dir)
            detail = f"已读取 {threads_with_usage} 个有用量线程（rollout 逐次四项拆分/按日按模型归因"
            if rollout_threads:
                detail += f"；其中 {rollout_threads} 个线程已按 rollout 校准"
            detail += "）"
            if orphan_threads:
                detail += f"，另补采 {orphan_threads} 个孤儿 rollout"
            if skipped:
                detail += f"，{skipped} 个零用量线程未计入"
            if rollout_stats.get("rollout_parse_errors"):
                detail += f"，{rollout_stats['rollout_parse_errors']} 个 rollout 文件解析失败"
            if plan_type:
                detail += f"；本地限流记录显示套餐类型：{plan_type_label(plan_type)}"
            return AppScanResult(
                app=self.app,
                status="ok",
                detail=detail,
                source_path=source,
                events=events,
                skipped=skipped,
                extra={
                    "threads_total": total_rows,
                    "threads_with_usage": threads_with_usage,
                    "auto_threads": auto_threads,
                    "skipped_records": skipped,
                    "plan_type": plan_type,
                    "plan_label": plan_type_label(plan_type),
                    "billing_mode": "subscription" if plan_type else "unknown",
                    "cost_is_official_bill": False,
                    "rollout_threads": rollout_threads,
                    "rollout_files": rollout_stats["rollout_files"],
                    "rollout_files_parsed": rollout_stats["rollout_files_parsed"],
                    "rollout_files_cached": rollout_stats["rollout_files_cached"],
                    "rollout_parse_errors": rollout_stats["rollout_parse_errors"],
                    "rollout_compressed_files": rollout_stats["rollout_compressed_files"],
                    "rollout_calls": rollout_calls,
                    "rollout_duplicate_records": duplicate_records,
                    "rollout_no_record_files": rollout_stats["rollout_no_record_files"],
                    "exact_events": exact_events,
                    "legacy_events": legacy_events,
                    "orphan_rollout_threads": orphan_threads,
                    "orphan_rollout_tokens": orphan_tokens,
                    "threads_recalibrated": threads_recalibrated,
                    "db_tokens_sum": db_tokens_sum,
                    "rollout_tokens_sum": rollout_tokens_sum,
                    "tokens_added_vs_db": tokens_added_vs_db,
                    "tokens_removed_vs_db": tokens_removed_vs_db,
                },
            )
        except (sqlite3.Error, OSError) as exc:
            return AppScanResult(
                app=self.app,
                status="error",
                detail=f"读取 Codex 数据失败：{type(exc).__name__}: {exc}",
                source_path=source,
            )
        finally:
            if con is not None:
                con.close()