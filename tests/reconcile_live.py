"""对账本机真实日志：把服务缓存库里的统计，与独立读取源文件得到的结果逐应用核对。

特点：
- 全程只读打开 OpenCode / Codex / Cherry Studio 数据库，WorkBuddy 只流式读取 JSONL；
- TraeWork CN 仅探测文件头，不读取加密内容、不读进程内存、不联网；
- 不调用任何外网接口，不写回任何应用目录；
- WorkBuddy 是追加式活跃日志，若对账期间恰好有新记录写入，会复扫一次并按区间判定。

运行：
    python tests/reconcile_live.py
    python tests/reconcile_live.py --data-dir "F:/AI自制软件/token计费管理器/data"
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

PROJECT_DIR = Path(__file__).resolve().parents[1]
SERVER_DIR = PROJECT_DIR / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from service import TokenService  # noqa: E402


def _home(rel: str) -> Path:
    return Path.home() / rel


def _appdata(rel: str) -> Path:
    base = os.environ.get("APPDATA")
    return (Path(base) if base else _home("AppData/Roaming")) / rel


def _ro_connect(path: Path) -> sqlite3.Connection:
    raw = quote(path.resolve().as_posix(), safe="/:")
    con = sqlite3.connect(f"file:{raw}?mode=ro", uri=True, timeout=2.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON")
    con.execute("PRAGMA busy_timeout = 2000")
    return con


def _int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _safe_json(raw: Any) -> Any:
    try:
        return json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
    except (json.JSONDecodeError, TypeError):
        return None


def _epoch(value: Any) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        v = float(value)
        if v > 1e15:
            v /= 1_000_000
        elif v > 1e11:
            v /= 1000
        return int(v)
    return 0


# ------------------------------------------------------------------ OpenCode
def scan_opencode(path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"path": str(path), "exists": path.exists()}
    if not path.exists():
        info["error"] = "opencode.db 不存在"
        return info
    con = _ro_connect(path)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        mcols = {r[1] for r in con.execute("PRAGMA table_info(message)")} if "message" in tables else set()
        smcols = (
            {r[1] for r in con.execute("PRAGMA table_info(session_message)")}
            if "session_message" in tables
            else set()
        )
        legacy_rows = (
            con.execute(
                "SELECT id, data FROM message WHERE json_extract(data, '$.role') = 'assistant'"
            ).fetchall()
            if {"id", "session_id", "time_created", "data"}.issubset(mcols)
            else []
        )
        v2_rows = (
            con.execute(
                "SELECT id, type, data FROM session_message WHERE type IN ('assistant', 'compaction')"
            ).fetchall()
            if {"id", "session_id", "type", "data"}.issubset(smcols)
            else []
        )
    except sqlite3.Error:
        try:
            legacy_rows = con.execute("SELECT id, data FROM message").fetchall()
            legacy_rows = [
                r for r in legacy_rows
                if (lambda d: isinstance(d, dict) and d.get("role") == "assistant")(_safe_json(r["data"]))
            ]
        except sqlite3.Error:
            legacy_rows = []
        v2_rows = []
    finally:
        con.close()

    records = 0
    total = 0
    zero_records = 0
    mismatch = 0
    sql_total = 0
    legacy_records = 0
    v2_records = 0
    compaction_records = 0
    emitted: set[str] = set()
    legacy_zero: set[str] = set()

    def consume(row_id: str, data: Any, kind: str, is_v2: bool) -> None:
        nonlocal records, total, zero_records, mismatch, sql_total, legacy_records, v2_records, compaction_records
        if not isinstance(data, dict):
            return
        tokens = data.get("tokens")
        if not isinstance(tokens, dict):
            if kind == "assistant":
                if row_id not in legacy_zero:
                    zero_records += 1
                if not is_v2:
                    legacy_zero.add(row_id)
            return
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        comp = (
            _int(tokens.get("input"))
            + _int(tokens.get("output"))
            + _int(tokens.get("reasoning"))
            + _int(cache.get("read"))
            + _int(cache.get("write"))
        )
        src = _int(tokens.get("total"))
        sql_total += src
        normalized = max(comp, src)
        if normalized <= 0:
            if kind == "assistant":
                if row_id not in legacy_zero:
                    zero_records += 1
                if not is_v2:
                    legacy_zero.add(row_id)
            return
        if src > 0 and src != comp:
            mismatch += 1
        records += 1
        total += normalized
        emitted.add(row_id)
        if is_v2:
            v2_records += 1
            if kind == "compaction":
                compaction_records += 1
        else:
            legacy_records += 1

    for row in legacy_rows:
        data = _safe_json(row["data"])
        if not isinstance(data, dict) or data.get("role") != "assistant":
            continue
        consume(str(row["id"] or ""), data, "assistant", False)

    for row in v2_rows:
        row_id = str(row["id"] or "")
        if row_id in emitted:
            continue
        consume(row_id, _safe_json(row["data"]), str(row["type"] or "assistant"), True)

    info.update(
        assistant_rows=len(legacy_rows) + len(v2_rows),
        legacy_rows=len(legacy_rows),
        v2_rows=len(v2_rows),
        legacy_records=legacy_records,
        v2_records=v2_records,
        compaction_records=compaction_records,
        records=records,
        total_tokens=total,
        zero_records=zero_records,
        mismatch_rows=mismatch,
        raw_total_field=sql_total,
    )
    return info


# --------------------------------------------------------------------- Codex
# 独立、只读的 rollout 审计：逐文件按 response_id 去重累加，无 record 的旧格式段取最后 token_count。
# 模块级文件缓存避免同一轮对账 pre/post 重复解压 8GB+ 的 zstd 文件（只存数值，不存正文）。
_ROLLOUT_NAME_RE = re.compile(
    r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-"
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})[_.]"
)
_ROLLOUT_AUDIT_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}


def _audit_rollout_file(path: Path, tid: str) -> dict[str, Any]:
    st = path.stat()
    key = str(path)
    cached = _ROLLOUT_AUDIT_CACHE.get(key)
    if cached and cached[0] == st.st_size and cached[1] == st.st_mtime_ns:
        return cached[2]
    seen: set[str] = set()
    sum_usage = 0
    nrec = 0
    last_tc = 0
    seq = 0
    fh = path.open("rb")
    try:
        if path.name.endswith(".zst"):
            import zstandard

            reader = io.TextIOWrapper(
                zstandard.ZstdDecompressor().stream_reader(fh), encoding="utf-8", errors="replace"
            )
        else:
            reader = io.TextIOWrapper(fh, encoding="utf-8", errors="replace")
        for raw in reader:
            if '"token_usage_record"' in raw:
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "token_usage_record":
                    continue
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue
                ptid = payload.get("thread_id")
                if isinstance(ptid, str) and ptid and ptid.lower() != tid.lower():
                    continue
                rid = payload.get("response_id")
                if not isinstance(rid, str) or not rid:
                    seq += 1
                    rid = f"#{seq}"
                if rid in seen:
                    continue
                seen.add(rid)
                usage = payload.get("usage")
                value = 0
                if isinstance(usage, dict):
                    raw_total = usage.get("total_tokens")
                    if raw_total is not None:
                        value = _int(raw_total)
                    else:
                        value = _int(usage.get("input_tokens")) + _int(usage.get("output_tokens"))
                if value > 0:
                    sum_usage += value
                    nrec += 1
            elif '"token_count"' in raw:
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "event_msg":
                    continue
                payload = obj.get("payload")
                if not isinstance(payload, dict) or payload.get("type") != "token_count":
                    continue
                info_obj = payload.get("info")
                total_obj = info_obj.get("total_token_usage") if isinstance(info_obj, dict) else None
                if isinstance(total_obj, dict):
                    value = _int(total_obj.get("total_tokens"))
                    if value > 0:
                        last_tc = value
    finally:
        try:
            reader.close()
        except Exception:
            pass
        fh.close()
    result = {"tid": tid, "nrec": nrec, "sum_usage": sum_usage, "no_rec_tc": last_tc if nrec == 0 else 0}
    _ROLLOUT_AUDIT_CACHE[key] = (st.st_size, st.st_mtime_ns, result)
    return result


def scan_codex(path: Path, sessions_dir: Path | None = None) -> dict[str, Any]:
    info: dict[str, Any] = {"path": str(path), "exists": path.exists()}
    if not path.exists():
        info["error"] = "state_5.sqlite 不存在"
        return info
    con = _ro_connect(path)
    try:
        db_rows = con.execute("SELECT id, tokens_used, thread_source FROM threads").fetchall()
    finally:
        con.close()
    sessions = sessions_dir or Path(
        os.environ.get("CODEX_SESSIONS_DIR") or (path.parent / "sessions")
    ).expanduser()
    info["sessions_dir"] = str(sessions)
    roots = [sessions] if sessions.is_dir() else []
    archived = sessions.parent / "archived_sessions"
    if archived.is_dir() and archived != sessions:
        roots.append(archived)
    rollout_files: list[tuple[Path, str]] = []
    for root in roots:
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in sorted(filenames):
                if ".repaired" in name or not (name.endswith(".jsonl") or name.endswith(".jsonl.zst")):
                    continue
                m = _ROLLOUT_NAME_RE.match(name)
                if m:
                    rollout_files.append((Path(dirpath) / name, m.group(1)))
    rollout_files.sort(key=lambda item: item[0].as_posix())
    by_tid: dict[str, list[dict[str, Any]]] = {}
    parse_errors = 0
    for file_path, tid in rollout_files:
        try:
            by_tid.setdefault(tid.lower(), []).append(_audit_rollout_file(file_path, tid))
        except Exception:
            parse_errors += 1

    all_rows = used_rows = auto_rows = 0
    total = db_total = rollout_threads = rollout_calls = no_record_files = 0
    threads_recalibrated = tokens_added = tokens_removed = 0
    for row in db_rows:
        all_rows += 1
        rid = str(row["id"] or "")
        db_val = _int(row["tokens_used"])
        db_total += db_val
        entries = by_tid.get(rid.lower(), [])
        roll_val = sum(int(e["sum_usage"]) + int(e["no_rec_tc"]) for e in entries)
        used_rollout = roll_val > 0
        val = roll_val if used_rollout else db_val
        if val <= 0:
            continue
        used_rows += 1
        total += val
        if str(row["thread_source"] or "") in ("guardian_review", "subagent"):
            auto_rows += 1
        if used_rollout:
            rollout_threads += 1
            rollout_calls += sum(int(e["nrec"]) for e in entries)
            no_record_files += sum(1 for e in entries if int(e["nrec"]) == 0 and int(e["no_rec_tc"]) > 0)
            if roll_val != db_val:
                threads_recalibrated += 1
                if roll_val > db_val:
                    tokens_added += roll_val - db_val
                else:
                    tokens_removed += db_val - roll_val
    info.update(
        all_rows=all_rows,
        records=used_rows,
        total_tokens=total,
        db_total_tokens=db_total,
        auto_rows=auto_rows,
        zero_rows=all_rows - used_rows,
        rollout_files=len(rollout_files),
        rollout_threads=rollout_threads,
        rollout_calls=rollout_calls,
        rollout_no_record_files=no_record_files,
        rollout_parse_errors=parse_errors,
        threads_recalibrated=threads_recalibrated,
        tokens_added=tokens_added,
        tokens_removed=tokens_removed,
    )
    return info


# ----------------------------------------------------------------- WorkBuddy
def scan_workbuddy(home: Path) -> dict[str, Any]:
    projects = home / "projects"
    info: dict[str, Any] = {"path": str(projects), "exists": projects.is_dir()}
    if not projects.is_dir():
        info["error"] = "projects 目录不存在"
        return info
    files = sorted(projects.rglob("*.jsonl"))
    seen: dict[tuple[str, str], int] = {}
    duplicates = 0
    skip_input_gt_total = 0
    cache_gt_input = 0
    cache_write_rows = 0
    error_lines = 0
    total_lines = 0
    t0 = time.time()
    for path in files:
        file_sid = path.stem
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    if '"usage"' not in raw_line:
                        continue
                    total_lines += 1
                    try:
                        obj = json.loads(raw_line)
                    except json.JSONDecodeError:
                        error_lines += 1
                        continue
                    if not isinstance(obj, dict) or not isinstance(obj.get("message"), dict):
                        continue
                    usage = obj["message"].get("usage")
                    if not isinstance(usage, dict):
                        continue
                    pd = obj.get("providerData") if isinstance(obj.get("providerData"), dict) else {}
                    raw_usage = pd.get("rawUsage") if isinstance(pd.get("rawUsage"), dict) else {}
                    sid = str(obj.get("sessionId") or file_sid)
                    mid = pd.get("messageId") or obj.get("id")
                    if not mid:
                        mid = hashlib.sha1(raw_line.encode("utf-8", errors="replace")).hexdigest()[:20]
                    input_total = _int(usage.get("input_tokens"))
                    output = _int(usage.get("output_tokens"))
                    cache_read = _int(usage.get("cache_read_input_tokens"))
                    if cache_read > input_total:
                        cache_gt_input += 1
                    if _int(raw_usage.get("cache_creation_input_tokens")):
                        cache_write_rows += 1
                    src_total = _int(usage.get("total_tokens")) or (input_total + output)
                    # WorkBuddy 的读取/写入缓存都包含在 input_tokens 内：拆成三块后相加仍等于 input+output。
                    comp = input_total + output
                    total = max(comp, src_total) if src_total > 0 else comp
                    if total <= 0:
                        skip_input_gt_total += 1
                        continue
                    key = (sid, str(mid))
                    if key in seen:
                        duplicates += 1
                        if total > seen[key]:
                            seen[key] = total
                    else:
                        seen[key] = total
        except OSError:
            continue
    info.update(
        files=len(files),
        lines_with_usage=total_lines,
        records=len(seen),
        total_tokens=sum(seen.values()),
        duplicates_merged=duplicates,
        cache_gt_input=cache_gt_input,
        cache_write_rows=cache_write_rows,
        error_lines=error_lines,
        skipped_records=skip_input_gt_total,
        elapsed_s=round(time.time() - t0, 2),
    )
    return info


# ------------------------------------------------------------ Cherry Studio
def scan_cherrystudio(path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"path": str(path), "exists": path.exists()}
    if not path.exists():
        info["error"] = "cherrystudio.sqlite 不存在"
        return info
    con = _ro_connect(path)
    try:
        row = con.execute(
            "SELECT COUNT(*) AS total_rows, "
            "COALESCE(SUM(CASE WHEN total_tokens > 0 THEN 1 ELSE 0 END), 0) AS records, "
            "COALESCE(SUM(CASE WHEN total_tokens IS NULL OR total_tokens <= 0 THEN 1 ELSE 0 END), 0) AS zero_rows, "
            "COALESCE(SUM(CASE WHEN total_tokens > 0 THEN total_tokens ELSE 0 END), 0) AS total_tokens, "
            "COALESCE(SUM(CASE WHEN total_tokens > 0 AND COALESCE(input_tokens,0) + COALESCE(output_tokens,0) != total_tokens THEN 1 ELSE 0 END), 0) AS total_mismatch, "
            "COALESCE(SUM(CASE WHEN COALESCE(cache_read_tokens,0) + COALESCE(cache_write_tokens,0) > COALESCE(input_tokens,0) THEN 1 ELSE 0 END), 0) AS cache_overflow, "
            "COALESCE(SUM(CASE WHEN COALESCE(input_tokens,0) < 0 OR COALESCE(output_tokens,0) < 0 OR COALESCE(total_tokens,0) < 0 THEN 1 ELSE 0 END), 0) AS negative_rows, "
            "COALESCE(SUM(CASE WHEN total_tokens > 0 AND cost IS NOT NULL THEN 1 ELSE 0 END), 0) AS recorded_rows, "
            "COALESCE(SUM(CASE WHEN total_tokens > 0 AND cost IS NULL THEN 1 ELSE 0 END), 0) AS unpriced_rows, "
            "COALESCE(SUM(CASE WHEN total_tokens > 0 AND cost IS NOT NULL AND upper(COALESCE(cost_currency,'')) = 'USD' THEN cost ELSE 0 END), 0) AS cost_usd, "
            "COALESCE(SUM(CASE WHEN total_tokens > 0 AND cost IS NOT NULL AND upper(COALESCE(cost_currency,'')) = 'CNY' THEN cost ELSE 0 END), 0) AS cost_cny, "
            "COUNT(DISTINCT CASE WHEN total_tokens > 0 THEN COALESCE(NULLIF(source_id,''), NULLIF(message_id,''), 'unlinked') END) AS sessions, "
            "COUNT(DISTINCT CASE WHEN total_tokens > 0 AND record_kind = 'legacy-aggregate' THEN id END) AS legacy_rows "
            "FROM ai_usage_record"
        ).fetchone()
    finally:
        con.close()
    info.update(
        total_rows=int(row["total_rows"] or 0),
        records=int(row["records"] or 0),
        zero_rows=int(row["zero_rows"] or 0),
        total_tokens=int(row["total_tokens"] or 0),
        total_mismatch=int(row["total_mismatch"] or 0),
        cache_overflow=int(row["cache_overflow"] or 0),
        negative_rows=int(row["negative_rows"] or 0),
        recorded_rows=int(row["recorded_rows"] or 0),
        unpriced_rows=int(row["unpriced_rows"] or 0),
        cost_usd=float(row["cost_usd"] or 0),
        cost_cny=float(row["cost_cny"] or 0),
        sessions=int(row["sessions"] or 0),
        legacy_rows=int(row["legacy_rows"] or 0),
    )
    return info


# --------------------------------------------------------------- TraeWork CN
def scan_traework(path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"path": str(path), "exists": path.exists()}
    if not path.exists():
        return info
    with path.open("rb") as fh:
        header = fh.read(16)
    info.update(
        size=path.stat().st_size,
        header_hex=header[:8].hex(),
        is_plain_sqlite=header.startswith(b"SQLite format 3\x00"),
        skipped_safely=True,
    )
    return info


# ------------------------------------------------------------------ compare
def service_counts(service: TokenService) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for app in ("opencode", "codex", "workbuddy", "cherrystudio", "traework"):
        events = service.store.get_events(app=app)
        out[app] = {
            "records": len(events),
            "total_tokens": sum(int(e["total_tokens"] or 0) for e in events),
        }
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读对账本机真实用量")
    parser.add_argument("--data-dir", default=os.environ.get("TOKEN_LEDGER_DATA") or str(PROJECT_DIR / "data"))
    args = parser.parse_args(argv)

    oc_path = Path(os.environ.get("OPENCODE_DB") or _home(".local/share/opencode/opencode.db")).expanduser()
    cx_path = Path(os.environ.get("CODEX_STATE_DB") or _home(".codex/state_5.sqlite")).expanduser()
    wb_home = Path(os.environ.get("WORKBUDDY_HOME") or _home(".workbuddy")).expanduser()
    cherry_path = Path(
        os.environ.get("CHERRYSTUDIO_DB") or _appdata("CherryStudio/Data/cherrystudio.sqlite")
    ).expanduser()
    trae_path = Path(
        os.environ.get("TRAEWORK_DB") or _appdata("TRAE SOLO CN/ModularData/ai-agent/database.db")
    ).expanduser()

    print("只读对账：OpenCode / Codex / WorkBuddy / Cherry Studio / TraeWork CN（不联网、不写入任何应用目录）")
    print("数据目录：", args.data_dir)

    # Codex 可能正有云端/桌面线程活跃写入：刷新前先取一次基线，配合刷新后的复核判断是否只是活跃增长。
    cx_pre = scan_codex(cx_path)
    service = TokenService(args.data_dir)
    t0 = time.time()
    refresh = service.refresh()
    print(f"服务刷新完成：{refresh['elapsed_ms']} ms")
    stored = service_counts(service)

    # WorkBuddy 是当前会话正在追加写入的活跃日志：先立刻独立扫描它，尽量缩短与 refresh 的时间窗。
    wb1 = scan_workbuddy(wb_home)
    oc = scan_opencode(oc_path)
    cx = scan_codex(cx_path)
    cherry = scan_cherrystudio(cherry_path)
    trae = scan_traework(trae_path)

    results: list[dict[str, Any]] = []

    def finish(app: str, name: str, source: dict[str, Any], note: str) -> None:
        svc = stored[app]
        src_rec, src_tok = source.get("records", 0), source.get("total_tokens", 0)
        rec_diff = svc["records"] - src_rec
        tok_diff = svc["total_tokens"] - src_tok
        results.append({
            "app": app, "name": name, "stored": svc, "source": source,
            "rec_diff": rec_diff, "tok_diff": tok_diff, "note": note,
            "ok": rec_diff == 0 and tok_diff == 0,
        })

    # OpenCode：若不一致，复扫一次以排除刚有新消息写入。
    oc_note = (
        f"旧版 message 助手行 {oc.get('legacy_rows', 0):,} 条，新版 session_message（assistant/compaction）"
        f"{oc.get('v2_rows', 0):,} 条；去重后入账 {oc.get('records', 0):,} 条"
        f"（旧表 {oc.get('legacy_records', 0):,} + 新表新增 {oc.get('v2_records', 0):,}，"
        f"其中压缩摘要 {oc.get('compaction_records', 0):,}）；零用量跳过 {oc.get('zero_records', 0):,} 条；"
        f"带 total 的旧记录与组件之和不一致 {oc.get('mismatch_rows', 0)} 条。"
    )
    finish("opencode", "OpenCode", oc, oc_note)
    if not results[-1]["ok"] and oc.get("exists"):
        oc2 = scan_opencode(oc_path)
        r = results[-1]
        if (oc.get("records", 0) <= r["stored"]["records"] <= oc2.get("records", 0)
                and oc.get("total_tokens", 0) <= r["stored"]["total_tokens"] <= oc2.get("total_tokens", 0)):
            r.update(source=oc2, ok=True, rec_diff=0, tok_diff=0, note=r["note"] + " 对账期间检测到新写入，按区间判定一致。")

    cx_note = (
        f"threads 共 {cx.get('all_rows', 0):,} 个（线程表原始 SUM={cx.get('db_total_tokens', 0):,}）；"
        f"优先按本地 rollout 逐次调用去重校准 {cx.get('rollout_threads', 0):,} 个线程、"
        f"{cx.get('rollout_files', 0):,} 个文件、{cx.get('rollout_calls', 0):,} 次调用"
        f"（无逐次记录旧段 {cx.get('rollout_no_record_files', 0):,} 个，按最后 token_count 兜底；"
        f"解析失败 {cx.get('rollout_parse_errors', 0)} 个），修正 {cx.get('threads_recalibrated', 0):,} 个线程"
        f"（较线程表撤回 {cx.get('tokens_removed', 0):,}、补回 {cx.get('tokens_added', 0):,}）；"
        f"入账 {cx.get('records', 0):,} 个线程；零用量 {cx.get('zero_rows', 0):,} 个；"
        f"guardian_review/subagent 自动线程 {cx.get('auto_rows', 0):,} 个。"
    )
    finish("codex", "Codex", cx, cx_note)
    if not results[-1]["ok"] and cx.get("exists"):
        cx2 = scan_codex(cx_path)
        r = results[-1]
        pre_rec, pre_tok = cx_pre.get("records", 0), cx_pre.get("total_tokens", 0)
        post_rec, post_tok = cx2.get("records", 0), cx2.get("total_tokens", 0)
        stored_rec, stored_tok = r["stored"]["records"], r["stored"]["total_tokens"]
        # 活跃增长：刷新前基线 ≤ 本工具缓存值 ≤ 刷新后复核值；记录数同样位于区间内。
        # 若缓存值低于刷新前基线（漏计）或高于复核值（多计），仍判不一致。
        if (cx_pre.get("exists") and pre_rec <= stored_rec <= post_rec
                and pre_tok <= stored_tok <= post_tok
                and (post_rec > pre_rec or post_tok > pre_tok)):
            r.update(
                source=cx2, ok=True, rec_diff=0, tok_diff=0,
                note=cx_note + (
                    f" 对账期间检测到 Codex 活跃线程写入：刷新前 {pre_tok:,} → 缓存 {stored_tok:,} → "
                    f"复核 {post_tok:,} Token；缓存值位于前后区间，判定为活跃增长而非漏计。"
                ),
            )

    wb_note = (
        f"JSONL {wb1.get('files', 0):,} 个；含 usage 行 {wb1.get('lines_with_usage', 0):,} 行；"
        f"按 sessionId+messageId 去重后 {wb1.get('records', 0):,} 条；合并重复 {wb1.get('duplicates_merged', 0):,} 条；"
        f"cache_read>input 异常 {wb1.get('cache_gt_input', 0)} 条；解析失败行 {wb1.get('error_lines', 0)} 条。"
    )
    finish("workbuddy", "WorkBuddy", wb1, wb_note)
    if not results[-1]["ok"] and wb1.get("exists"):
        # 首次对账若恰好夹着活跃会话写入：立即再做一轮 refresh + 独立扫描，收敛则判定一致。
        service.refresh()
        stored2 = service_counts(service)
        wb2 = scan_workbuddy(wb_home)
        r = results[-1]
        if stored2["workbuddy"] == {"records": wb2.get("records", 0), "total_tokens": wb2.get("total_tokens", 0)}:
            delta = wb2.get("records", 0) - wb1.get("records", 0)
            r.update(
                stored=stored2["workbuddy"], source=wb2, ok=True, rec_diff=0, tok_diff=0,
                note=wb_note + f" 首次刷新后检测到活跃会话新增 {delta} 条，二次增量刷新后对账一致。",
            )
        elif (wb1.get("records", 0) <= r["stored"]["records"] <= wb2.get("records", 0)
                and wb1.get("total_tokens", 0) <= r["stored"]["total_tokens"] <= wb2.get("total_tokens", 0)):
            r.update(
                source=wb2, ok=True, rec_diff=0, tok_diff=0,
                note=wb_note + f" 对账期间 WorkBuddy 新增 {wb2.get('records', 0) - wb1.get('records', 0)} 条，按前后区间判定一致。",
            )

    # Cherry Studio：独立 SQL 对账行数、Token、费用原币种汇总。
    cherry_note = (
        f"ai_usage_record 共 {cherry.get('total_rows', 0):,} 行；有效 {cherry.get('records', 0):,} 行；"
        f"零用量跳过 {cherry.get('zero_rows', 0):,} 行；total!=input+output {cherry.get('total_mismatch', 0)} 行；"
        f"缓存超 input {cherry.get('cache_overflow', 0)} 行；带费用 {cherry.get('recorded_rows', 0):,} 行、"
        f"未定价 {cherry.get('unpriced_rows', 0):,} 行；历史汇总 {cherry.get('legacy_rows', 0)} 行。"
    )
    finish("cherrystudio", "Cherry Studio", cherry, cherry_note)
    if results[-1]["ok"] and cherry.get("exists"):
        cevents = service.store.get_events(app="cherrystudio")
        native_usd = sum(
            float(e["native_cost"]) for e in cevents
            if e.get("native_cost") is not None and str(e.get("native_cost_currency") or "USD").upper() == "USD"
        )
        native_cny = sum(
            float(e["native_cost"]) for e in cevents
            if e.get("native_cost") is not None and str(e.get("native_cost_currency") or "USD").upper() == "CNY"
        )
        cost_ok = (
            abs(native_usd - float(cherry.get("cost_usd", 0))) < 1e-6
            and abs(native_cny - float(cherry.get("cost_cny", 0))) < 1e-6
        )
        if not cost_ok:
            results[-1]["ok"] = False
            results[-1]["note"] += f" 费用不一致：缓存 USD {native_usd:.8f}/CNY {native_cny:.8f}，源 USD {cherry.get('cost_usd',0):.8f}/CNY {cherry.get('cost_cny',0):.8f}。"
        else:
            results[-1]["note"] += f" 原币种费用一致（USD ${native_usd:.8f} + CNY ¥{native_cny:.8f}）。"
    if not results[-1]["ok"] and cherry.get("exists"):
        cherry2 = scan_cherrystudio(cherry_path)
        r = results[-1]
        if (cherry.get("records", 0) <= r["stored"]["records"] <= cherry2.get("records", 0)
                and cherry.get("total_tokens", 0) <= r["stored"]["total_tokens"] <= cherry2.get("total_tokens", 0)):
            r.update(source=cherry2, ok=True, rec_diff=0, tok_diff=0, note=r["note"] + " 对账期间检测到新写入，按区间判定记录与 Token 一致。")

    # TraeWork CN：加密数据库安全跳过，核对服务未产生虚假用量且状态为 locked/not_found/unsupported。
    trae_status = next((a for a in refresh["apps"] if a["app"] == "traework"), {})
    trae_stored = stored["traework"]
    trae_ok = (
        trae_stored == {"records": 0, "total_tokens": 0}
        and trae_status.get("status") in ("locked", "not_found", "unsupported", "error")
    )
    if not trae.get("exists"):
        trae_note = "未找到本地加密数据库；服务未统计任何用量（安全跳过）。"
    elif trae.get("is_plain_sqlite"):
        trae_note = "检测到明文 SQLite，但结构未知；服务 0 次查询、0 用量（安全跳过）。"
    else:
        trae_note = (
            f"检测到加密数据库 {trae.get('size', 0):,} 字节（头部 {trae.get('header_hex', '')}）；"
            f"仅做文件头探测，0 次数据库查询、0 次联网、不读进程内存；服务状态 {trae_status.get('status', '?')}、0 用量。"
        )
    results.append({
        "app": "traework", "name": "TraeWork CN", "stored": trae_stored,
        "source": {"exists": trae.get("exists"), "records": 0, "total_tokens": 0, "skipped": True},
        "rec_diff": 0, "tok_diff": 0, "note": trae_note, "ok": trae_ok, "skipped": True,
    })

    print("")
    header = f"{'应用':<12} {'缓存记录':>10} {'源记录':>10} {'缓存 Token':>18} {'源 Token':>18} {'Token 差异':>14} {'结论':>8}"
    print(header)
    print("-" * len(header.encode("gbk", errors="replace")))
    for r in results:
        verdict = "安全跳过" if r.get("skipped") and r["ok"] else ("一致" if r["ok"] else "不一致")
        print(
            f"{r['name']:<12} {r['stored']['records']:>10,} {r['source'].get('records', 0):>10,} "
            f"{r['stored']['total_tokens']:>18,} {r['source'].get('total_tokens', 0):>18,} "
            f"{r['tok_diff']:>+14,} {verdict:>8}"
        )
    print("")
    for r in results:
        print(f"[{r['name']}] {r['note']}")
        if not r["ok"]:
            print(f"  !! 记录差异 {r['rec_diff']:+,}，Token 差异 {r['tok_diff']:+,}")
        if r["source"].get("error"):
            print(f"  !! {r['source']['error']}")

    # 计算与读取链路自检：逐条分项和、应用/模型/趋势汇总、费用覆盖。
    overview = service.get_overview("all", "all")
    integrity = overview["integrity"]
    print("")
    print("计算与读取链路自检：")
    for check in integrity["checks"]:
        print(f"  [{'通过' if check['ok'] else '异常'}] {check['label']}：{check['detail']}")
    for src in integrity["sources"]:
        state = {"ok": "正常", "locked": "加密未读取（安全跳过）", "not_found": "未找到", "unsupported": "结构不支持", "error": "读取失败"}.get(src["status"], src["status"])
        print(f"  数据源 {src['name']}：{state} · 只读 · 存在={src['exists']} · 状态 {src['status']}")

    all_pass = all(r["ok"] for r in results) and bool(integrity["ok"])
    print("")
    print(f"对账结果：{'全部一致' if all_pass else '存在差异'}（总耗时 {time.time() - t0:.1f}s）")
    return 0 if all_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())