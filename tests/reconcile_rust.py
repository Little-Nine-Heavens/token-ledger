"""Rust 扫描核心与 Python 基线逐事件对账（全部使用临时缓存目录，只读源日志）。

用法：
    python tests/reconcile_rust.py
    python tests/reconcile_rust.py --rust-exe core-rust/target/release/ledger-core.exe --attempts 2
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest import mock

PROJECT_DIR = Path(__file__).resolve().parents[1]
SERVER_DIR = PROJECT_DIR / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from service import TokenService, discover_adapters  # noqa: E402

APPS = ["opencode", "codex", "workbuddy", "cherrystudio", "traework", "claudecode", "cline"]
EVENT_COLS = [
    "event_key", "app", "source", "ts", "event_date", "session_id", "project", "model", "provider",
    "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens",
    "unknown_tokens", "total_tokens", "calls", "native_cost", "native_cost_currency",
    "measurement", "detail",
]


def read_events(db_path: Path) -> dict[str, dict[str, dict[str, Any]]]:
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            f"SELECT {', '.join(EVENT_COLS)} FROM events ORDER BY event_key"
        ).fetchall()
    finally:
        con.close()
    out: dict[str, dict[str, dict[str, Any]]] = {a: {} for a in APPS}
    for row in rows:
        item = dict(row)
        out.setdefault(item["app"], {})[item["event_key"]] = item
    return out


def read_statuses(db_path: Path) -> dict[str, dict[str, Any]]:
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT * FROM app_status ORDER BY app").fetchall()
    finally:
        con.close()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = dict(row)
        raw_extra = item.pop("extra_json") or "{}"
        try:
            item["extra"] = json.loads(raw_extra)
        except json.JSONDecodeError:
            item["extra"] = {"_invalid_json": raw_extra}
        out[item["app"]] = item
    return out


def values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, (int, float)) and not isinstance(left, bool) and isinstance(right, (int, float)) and not isinstance(right, bool):
        return abs(float(left) - float(right)) <= 1e-6
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(values_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(values_equal(a, b) for a, b in zip(left, right))
    return left == right


def compare_db(py_db: Path, rs_db: Path, verbose: bool = True) -> tuple[bool, list[str]]:
    problems: list[str] = []
    py_events = read_events(py_db)
    rs_events = read_events(rs_db)
    py_status = read_statuses(py_db)
    rs_status = read_statuses(rs_db)

    print("\n应用             Python 记录 / Token                 Rust 记录 / Token                  逐事件")
    print("-" * 96)
    for app in APPS:
        pe = py_events.get(app, {})
        re_ = rs_events.get(app, {})
        p_tok = sum(int(e["total_tokens"]) for e in pe.values())
        r_tok = sum(int(e["total_tokens"]) for e in re_.values())
        app_problems: list[str] = []
        if set(pe.keys()) != set(re_.keys()):
            only_py = sorted(set(pe) - set(re_))[:3]
            only_rs = sorted(set(re_) - set(pe))[:3]
            app_problems.append(
                f"event_key 集合不同：仅 Python {len(set(pe) - set(re_))} 条 {only_py}；"
                f"仅 Rust {len(set(re_) - set(pe))} 条 {only_rs}"
            )
        diff_count = 0
        for key in sorted(set(pe) & set(re_)):
            a, b = pe[key], re_[key]
            for col in EVENT_COLS:
                if not values_equal(a.get(col), b.get(col)):
                    diff_count += 1
                    if verbose and diff_count <= 8:
                        app_problems.append(
                            f"{key} 字段 {col}: Python={a.get(col)!r} Rust={b.get(col)!r}"
                        )
        if diff_count > 8:
            app_problems.append(f"…另有 {diff_count - 8} 处字段差异")
        elif diff_count:
            app_problems.append(f"字段差异合计 {diff_count} 处")
        ps, rs = py_status.get(app, {}), rs_status.get(app, {})
        for field in ("status", "records", "total_tokens", "sessions", "models", "first_date", "last_date"):
            if not values_equal(ps.get(field), rs.get(field)):
                app_problems.append(f"app_status.{field}: Python={ps.get(field)!r} Rust={rs.get(field)!r}")
        if not values_equal(ps.get("extra"), rs.get("extra")):
            app_problems.append(f"app_status.extra 不同：Python={ps.get('extra')!r} Rust={rs.get('extra')!r}")
        ok_text = "一致" if not app_problems else "不一致"
        print(
            f"{app:<15} {len(pe):>7,} / {p_tok:>16,}        {len(re_):>7,} / {r_tok:>16,}       {ok_text}"
        )
        if app_problems:
            for msg in app_problems:
                problems.append(f"[{app}] {msg}")

    # 独立自检 Rust 缓存库：逐行分项和 = total_tokens
    con = sqlite3.connect(f"file:{rs_db.as_posix()}?mode=ro", uri=True)
    try:
        bad = con.execute(
            "SELECT COUNT(*) FROM events WHERE total_tokens != "
            "(input_tokens + cache_read_tokens + cache_write_tokens + output_tokens + unknown_tokens)"
        ).fetchone()[0]
        negatives = con.execute(
            "SELECT COUNT(*) FROM events WHERE input_tokens < 0 OR cache_read_tokens < 0 OR "
            "cache_write_tokens < 0 OR output_tokens < 0 OR reasoning_tokens < 0 OR "
            "unknown_tokens < 0 OR total_tokens < 0"
        ).fetchone()[0]
        reasoning_bad = con.execute(
            "SELECT COUNT(*) FROM events WHERE reasoning_tokens > output_tokens"
        ).fetchone()[0]
    finally:
        con.close()
    if bad or negatives or reasoning_bad:
        problems.append(f"Rust 缓存库自检失败：分项不一致 {bad}、负数 {negatives}、推理超输出 {reasoning_bad}")
    else:
        print("\nRust 缓存库自检：逐条分项和、非负、推理≤输出 全部通过")
    return not problems, problems


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rust-exe", default=str(PROJECT_DIR / "core-rust" / "target" / "release" / "ledger-core.exe"))
    parser.add_argument("--attempts", type=int, default=2)
    args = parser.parse_args()
    rust_exe = Path(args.rust_exe)
    if not rust_exe.exists():
        print(f"未找到 Rust 核心：{rust_exe}")
        return 2

    print("Rust ↔ Python 逐事件对账（只读源日志；两边各写独立临时缓存库）")
    all_problems: list[str] = []
    for attempt in range(1, max(1, args.attempts) + 1):
        with tempfile.TemporaryDirectory(prefix="token-ledger-rust-parity-") as tmp:
            tmp_path = Path(tmp)
            py_data = tmp_path / "py-data"
            rs_data = tmp_path / "rs-data"
            # Codex 可能有活跃线程在刷新期间持续增长：用 SQLite 在线备份固定一份一致快照，
            # 让 Python 与 Rust 读取完全相同的线程表，避免把“源正在变化”误判为对账差异。
            codex_src = Path(
                os.environ.get("CODEX_STATE_DB") or (Path.home() / ".codex" / "state_5.sqlite")
            ).expanduser()
            scan_env = dict(os.environ)
            if codex_src.exists():
                snap = tmp_path / "state_5.sqlite"
                src_con = sqlite3.connect(f"file:{codex_src.as_posix()}?mode=ro", uri=True)
                dst_con = sqlite3.connect(snap)
                try:
                    src_con.backup(dst_con)
                finally:
                    dst_con.close()
                    src_con.close()
                scan_env["CODEX_STATE_DB"] = str(snap)
                if not scan_env.get("CODEX_SESSIONS_DIR"):
                    scan_env["CODEX_SESSIONS_DIR"] = str(codex_src.parent / "sessions")
                print("Codex 快照：已固定线程表快照用于 Python/Rust 逐事件比对（只读备份）")
            print(f"\n尝试 {attempt}：Python 扫描 + Rust 扫描…")
            t0 = time.perf_counter()
            py_env_patch: dict[str, str] = {}
            if scan_env.get("CODEX_STATE_DB"):
                py_env_patch["CODEX_STATE_DB"] = scan_env["CODEX_STATE_DB"]
            if codex_src.exists() and scan_env.get("CODEX_SESSIONS_DIR"):
                py_env_patch["CODEX_SESSIONS_DIR"] = scan_env["CODEX_SESSIONS_DIR"]
            with mock.patch.dict(os.environ, py_env_patch, clear=False):
                service = TokenService(py_data, adapters=discover_adapters())
                py_refresh = service.refresh()
            py_wall_ms = int((time.perf_counter() - t0) * 1000)

            t1 = time.perf_counter()
            proc = subprocess.run(
                [str(rust_exe), "scan", "--data-dir", str(rs_data)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                env=scan_env,
            )
            rs_wall_ms = int((time.perf_counter() - t1) * 1000)
            if proc.returncode != 0:
                print("Rust 扫描失败：", proc.stdout, proc.stderr)
                return 1
            try:
                rs_json = json.loads(proc.stdout.strip().splitlines()[-1])
            except (json.JSONDecodeError, IndexError):
                print("Rust 输出不是有效 JSON：", proc.stdout[:500], proc.stderr[:500])
                return 1
            if not rs_json.get("ok"):
                print("Rust 扫描返回失败：", rs_json)
                return 1

            print(
                f"扫描耗时：Python {py_wall_ms} ms（输出 {py_refresh.get('elapsed_ms')} ms）"
                f" · Rust {rs_wall_ms} ms（输出 {rs_json.get('elapsed_ms')} ms）"
            )
            ok, problems = compare_db(py_data / "usage.db", rs_data / "usage.db")
            if ok:
                print(f"\n对账结果：全部一致（第 {attempt} 次尝试）")
                py_size = (py_data / "usage.db").stat().st_size
                rs_size = (rs_data / "usage.db").stat().st_size
                print(f"缓存库体积：Python {py_size/1048576:.1f} MiB · Rust {rs_size/1048576:.1f} MiB")

                # 第二次扫描：验证无变化的缓存路径（Python 也再刷新一次，比较状态元数据）
                t_py2 = time.perf_counter()
                py_refresh2 = service.refresh()
                py2_wall_ms = int((time.perf_counter() - t_py2) * 1000)
                proc2 = subprocess.run(
                    [str(rust_exe), "scan", "--data-dir", str(rs_data)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
                    env=scan_env,
                )
                rs2_wall_ms = int((time.perf_counter() - t_py2) * 1000) - py2_wall_ms
                rs2 = json.loads(proc2.stdout.strip().splitlines()[-1])
                print(
                    f"二次扫描（无变化缓存路径）：Python {py2_wall_ms} ms（输出 {py_refresh2.get('elapsed_ms')} ms）"
                    f" · Rust {rs2_wall_ms} ms（输出 {rs2.get('elapsed_ms')} ms）"
                )
                ok2, problems2 = compare_db(py_data / "usage.db", rs_data / "usage.db", verbose=False)
                if not ok2:
                    all_problems.extend(problems2)
                    print("\n二次扫描检测到差异（可能是 WorkBuddy 正在写入），将按完整流程重试…")
                    if attempt < args.attempts:
                        continue
                    break
                print("二次扫描后 Rust 缓存库、状态元数据仍与 Python 完全一致")
                return 0
            all_problems = problems
            if attempt < args.attempts:
                print("\n检测到差异（可能是 WorkBuddy 正在写入导致两次扫描快照不同），重试一次…")
        time.sleep(1.0)

    print("\n对账失败：")
    for p in all_problems[:30]:
        print(" -", p)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())