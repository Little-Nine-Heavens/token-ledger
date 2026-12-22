"""Rust 单进程 HTTP 服务 ↔ Python 服务基线 · 真实缓存数据全接口对账。

脚本只读取本机 data/usage.db 与 data/config.json，复制到临时目录后分别交给：
  - Python TokenService（不刷新，直接读取同一份缓存快照）
  - Rust ledger-core serve --no-scan（读取另一份完全相同的缓存副本）
逐项比较 meta、overview（全部时间范围与 5 个应用筛选）、sessions、CSV 导出字节与
JSON 快照（忽略时间戳字段）。不修改生产 data/ 目录，不读取任何应用凭据。

用法：python tests/reconcile_server.py
退出码 0 表示全部一致。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR / "server"))

from service import TokenService  # noqa: E402

RUST_EXE = PROJECT_DIR / "core-rust" / "target" / "release" / "ledger-core.exe"
IGNORE_KEYS = {"generated_at", "verified_at", "last_scan", "last_scan_duration_ms", "updated_at", "exported_at"}


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def norm(value):
    if isinstance(value, dict):
        return {k: norm(v) for k, v in value.items() if k not in IGNORE_KEYS}
    if isinstance(value, list):
        return [norm(v) for v in value]
    if isinstance(value, float):
        return round(value, 9)
    return value


def diff(a, b, path: str = "", out=None):
    if out is None:
        out = []
    if len(out) >= 15:
        return out
    if type(a) is not type(b) and not (isinstance(a, (int, float)) and isinstance(b, (int, float))):
        out.append(f"{path}: type {type(a).__name__} vs {type(b).__name__} ({a!r} vs {b!r})")
        return out
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a:
                out.append(f"{path}.{k}: 仅 Rust 有")
            elif k not in b:
                out.append(f"{path}.{k}: 仅 Python 有")
            else:
                diff(a[k], b[k], f"{path}.{k}", out)
    elif isinstance(a, list):
        if len(a) != len(b):
            out.append(f"{path}: 长度 {len(a)} vs {len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            diff(x, y, f"{path}[{i}]", out)
    elif isinstance(a, float):
        if abs(a - b) > max(1e-9, abs(a) * 1e-12):
            out.append(f"{path}: {a!r} vs {b!r}")
    elif a != b:
        out.append(f"{path}: {a!r} vs {b!r}")
    return out


def main() -> int:
    if not RUST_EXE.exists():
        print("未找到 Rust 服务二进制，请先运行 scripts\\build_rust.ps1")
        return 2
    base = Path(tempfile.mkdtemp(prefix="token-ledger-server-reconcile-"))
    failures: list[str] = []
    sections_ok = 0
    proc = None
    started = time.time()
    try:
        py_dir = base / "py"
        rs_dir = base / "rs"
        py_dir.mkdir()
        rs_dir.mkdir()
        for d in (py_dir, rs_dir):
            shutil.copy2(PROJECT_DIR / "data" / "usage.db", d / "usage.db")
            cfg = PROJECT_DIR / "data" / "config.json"
            if cfg.exists():
                shutil.copy2(cfg, d / "config.json")

        py_service = TokenService(py_dir)
        port = free_port()
        proc = subprocess.Popen(
            [str(RUST_EXE), "serve", "--port", str(port), "--data-dir", str(rs_dir), "--no-browser", "--no-scan"],
            cwd=str(PROJECT_DIR), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        for _ in range(80):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                if proc.poll() is not None:
                    raise RuntimeError("Rust 服务提前退出：" + proc.stderr.read().decode("utf-8", "replace"))
                time.sleep(0.1)
        else:
            raise RuntimeError("Rust 服务启动超时")

        def get(path: str) -> bytes:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=30) as r:
                return r.read()

        def check(label: str, py_value, rs_value) -> None:
            nonlocal sections_ok
            diffs = diff(norm(py_value), norm(rs_value), label)
            if diffs:
                failures.append(f"{label}: " + "; ".join(diffs[:5]))
                print(f"  [不一致] {label}：{diffs[0]}")
            else:
                sections_ok += 1

        health = json.loads(get("/api/health"))
        if health.get("version") != py_service.get_meta()["version"]:
            failures.append(f"version: {health.get('version')} vs {py_service.get_meta()['version']}")
        check("meta", py_service.get_meta(), json.loads(get("/api/meta"))["meta"])

        overview_cases = [("all", "all"), ("today", "all"), ("7d", "all"), ("30d", "all"), ("90d", "all")]
        for app in ("opencode", "codex", "workbuddy", "cherrystudio", "traework"):
            for rng in ("all", "7d", "30d"):
                overview_cases.append((rng, app))
        for rng, app in overview_cases:
            rs = json.loads(get(f"/api/overview?range={rng}&app={app}"))["overview"]
            check(f"overview({rng},{app})", py_service.get_overview(rng, app), rs)

        for app in ("all", "opencode", "codex", "workbuddy", "cherrystudio", "traework"):
            rs = json.loads(get(f"/api/sessions?range=all&app={app}&limit=20&offset=0"))["sessions"]
            check(f"sessions({app})", py_service.get_sessions("all", app, 20, 0), rs)

        for kind in ("events", "daily", "models", "sessions"):
            for rng, app in (("all", "all"), ("30d", "cherrystudio"), ("all", "codex")):
                py_text = py_service.export_data("csv", kind, rng, app)[1]
                rs_text = get(f"/api/export?format=csv&kind={kind}&range={rng}&app={app}").decode("utf-8")
                if py_text != rs_text:
                    py_lines = py_text.splitlines()
                    rs_lines = rs_text.splitlines()
                    detail = f"行数 {len(py_lines)} vs {len(rs_lines)}"
                    for i, (x, y) in enumerate(zip(py_lines, rs_lines)):
                        if x != y:
                            detail = f"第 {i + 1} 行不同：{x[:120]!r} vs {y[:120]!r}"
                            break
                    failures.append(f"csv({kind},{rng},{app}): {detail}")
                    print(f"  [不一致] csv({kind},{rng},{app})：{detail}")
                else:
                    sections_ok += 1

        py_json = json.loads(py_service.export_data("json", "events", "all", "all")[1])
        rs_json = json.loads(get("/api/export?format=json&range=all&app=all"))
        check("json_snapshot", py_json, rs_json)

        summary = py_service.get_overview("all", "all")["summary"]
        print(f"真实快照：总 Token {summary['total_tokens']:,} · {summary['events']:,} 条事件 · {summary['models']} 个模型")
        print(f"已比较 {sections_ok + len(failures)} 个接口/导出分组，{sections_ok} 个一致，{len(failures)} 个不一致")
        if failures:
            print("对账失败：")
            for f in failures[:15]:
                print("  -", f)
            return 1
        print(f"对账结果：全部一致（总耗时 {time.time() - started:.1f}s）")
        return 0
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    try:
                        stream.close()
                    except Exception:
                        pass
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())