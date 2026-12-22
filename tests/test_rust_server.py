"""Rust 单进程服务（ledger-core serve）与 Python 基线的接口/导出对账测试。

使用合成夹具：先以 Rust scan 生成缓存库，再启动 Rust HTTP 服务；同时用同一份夹具
经 Python TokenService 生成对照数据，逐项比较 API JSON 与 CSV 字节。
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR / "server") not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR / "server"))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from adapters import (  # noqa: E402
    CherryStudioAdapter,
    ClaudeCodeAdapter,
    ClineAdapter,
    CodexAdapter,
    OpenCodeAdapter,
    TraeWorkAdapter,
    WorkBuddyAdapter,
)
from service import TokenService  # noqa: E402
from test_core import Fixtures  # noqa: E402

RUST_EXE = PROJECT_DIR / "core-rust" / "target" / "release" / "ledger-core.exe"
DYNAMIC_KEYS = {"generated_at", "verified_at", "last_scan", "last_scan_duration_ms", "updated_at", "exported_at"}


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def normalize(value):
    if isinstance(value, dict):
        return {k: normalize(v) for k, v in value.items() if k not in DYNAMIC_KEYS}
    if isinstance(value, list):
        return [normalize(v) for v in value]
    if isinstance(value, float):
        return round(value, 9)
    return value


def json_diff(a, b, path: str = "", out=None):
    if out is None:
        out = []
    if len(out) >= 20:
        return out
    if type(a) is not type(b) and not (isinstance(a, (int, float)) and isinstance(b, (int, float))):
        out.append(f"{path}: type {type(a).__name__} vs {type(b).__name__} ({a!r} vs {b!r})")
        return out
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a:
                out.append(f"{path}.{k}: missing python")
            elif k not in b:
                out.append(f"{path}.{k}: missing rust")
            else:
                json_diff(a[k], b[k], f"{path}.{k}", out)
    elif isinstance(a, list):
        if len(a) != len(b):
            out.append(f"{path}: len {len(a)} vs {len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            json_diff(x, y, f"{path}[{i}]", out)
    elif isinstance(a, float):
        if abs(a - b) > max(1e-9, abs(a) * 1e-12):
            out.append(f"{path}: {a!r} vs {b!r}")
    elif a != b:
        out.append(f"{path}: {a!r} vs {b!r}")
    return out


class RustServerBase(unittest.TestCase):
    def setUp(self) -> None:
        if not RUST_EXE.exists():
            self.skipTest("Rust ledger-core.exe 尚未构建，请先运行 scripts/build_rust.ps1")
        self.tmp = tempfile.TemporaryDirectory(prefix="token-ledger-rust-server-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.procs = []
        self.addCleanup(self._stop_procs)

    def _stop_procs(self) -> None:
        for proc in self.procs:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except Exception:
                    pass
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass

    def start_server(self, data_dir: Path, extra_env=None, scan: bool = False) -> int:
        port = free_port()
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        args = [str(RUST_EXE), "serve", "--port", str(port), "--data-dir", str(data_dir),
                "--no-browser", "--home", str(Path.home())]
        if not scan:
            args.append("--no-scan")
        proc = subprocess.Popen(
            args, cwd=str(PROJECT_DIR), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.procs.append(proc)
        for _ in range(80):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as resp:
                    if resp.status == 200:
                        return port
            except Exception:
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=2)
                    raise RuntimeError(f"Rust 服务提前退出: {out!r} {err!r}")
                time.sleep(0.1)
        raise RuntimeError("Rust 服务启动超时")

    def http(self, port: int, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        hdrs = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8") if not isinstance(body, (bytes, str)) else body
            hdrs.setdefault("Content-Type", "application/json")
        try:
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
        finally:
            conn.close()

    def http_json(self, port: int, path: str):
        status, headers, raw = self.http(port, "GET", path)
        return status, json.loads(raw.decode("utf-8"))


class RustServerParityTests(RustServerBase):
    def setUp(self) -> None:
        super().setUp()
        self.fixtures = Fixtures(self.root / "fixtures")
        self.no_claude = self.root / "no-claude"
        self.no_cline = self.root / "no-cline"
        self.env = {
            "OPENCODE_DB": str(self.fixtures.opencode_path),
            "CODEX_STATE_DB": str(self.fixtures.codex_path),
            "WORKBUDDY_HOME": str(self.fixtures.wb_home),
            "CHERRYSTUDIO_DB": str(self.fixtures.cherry_path),
            "TRAEWORK_DB": str(self.fixtures.trae_home),
            "CLAUDE_CONFIG_DIR": str(self.no_claude),
            "CLINE_STORAGE_DIR": str(self.no_cline),
        }
        self.py_data = self.root / "py_data"
        self.rs_data = self.root / "rs_data"
        self.py_service = TokenService(
            self.py_data,
            adapters=[
                OpenCodeAdapter(self.fixtures.opencode_path),
                CodexAdapter(self.fixtures.codex_path),
                WorkBuddyAdapter(home_dir=self.fixtures.wb_home),
                CherryStudioAdapter(self.fixtures.cherry_path),
                TraeWorkAdapter(self.fixtures.trae_home),
                ClaudeCodeAdapter(config_dir=self.no_claude),
                ClineAdapter(storage_dir=self.no_cline),
            ],
        )
        self.py_refresh = self.py_service.refresh()
        env = os.environ.copy()
        env.update(self.env)
        proc = subprocess.run(
            [str(RUST_EXE), "scan", "--data-dir", str(self.rs_data), "--home", str(Path.home())],
            cwd=str(PROJECT_DIR), env=env, capture_output=True, text=True, timeout=60, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        scan_payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(scan_payload["ok"])
        self.assertEqual([a["total_tokens"] for a in scan_payload["apps"]],
                         [a["total_tokens"] for a in self.py_refresh["apps"]])
        self.port = self.start_server(self.rs_data, extra_env=self.env)

    def assert_parity(self, py_value, rs_value, label: str) -> None:
        diffs = json_diff(normalize(py_value), normalize(rs_value), label)
        self.assertFalse(diffs, f"{label} 与 Python 响应不一致：\n" + "\n".join(diffs[:10]))

    def test_meta_and_overview_parity_all_filters_and_ranges(self) -> None:
        status, meta = self.http_json(self.port, "/api/meta")
        self.assertEqual(status, 200)
        self.assertTrue(meta["ok"])
        self.assert_parity(self.py_service.get_meta(), meta["meta"], "meta")

        cases = [("all", "all"), ("today", "all"), ("7d", "all"), ("30d", "all"), ("90d", "all")]
        for app in ("opencode", "codex", "workbuddy", "cherrystudio", "traework"):
            cases.append(("all", app))
            cases.append(("30d", app))
        for range_key, app in cases:
            status, payload = self.http_json(self.port, f"/api/overview?range={range_key}&app={app}")
            self.assertEqual(status, 200, payload)
            self.assert_parity(
                self.py_service.get_overview(range_key, app),
                payload["overview"],
                f"overview[{range_key},{app}]",
            )

    def test_sessions_parity_and_pagination(self) -> None:
        for app in ("all", "opencode", "codex", "workbuddy", "cherrystudio"):
            status, payload = self.http_json(self.port, f"/api/sessions?range=all&app={app}&limit=3&offset=1")
            self.assertEqual(status, 200, payload)
            self.assert_parity(
                self.py_service.get_sessions("all", app, 3, 1),
                payload["sessions"],
                f"sessions[{app}]",
            )
        status, payload = self.http_json(self.port, "/api/sessions?range=all&app=all&limit=0&offset=-5")
        self.assertEqual(status, 200)
        self.assertEqual(payload["sessions"]["limit"], 1)
        self.assertEqual(payload["sessions"]["offset"], 0)

    def test_export_csv_identical_and_json_parity(self) -> None:
        for kind in ("events", "daily", "models", "sessions"):
            for range_key, app in (("all", "all"), ("30d", "cherrystudio"), ("all", "codex")):
                py_meta, py_content = self.py_service.export_data("csv", kind, range_key, app)[:2]
                status, headers, raw = self.http(
                    self.port, "GET", f"/api/export?format=csv&kind={kind}&range={range_key}&app={app}"
                )
                self.assertEqual(status, 200)
                self.assertIn("text/csv", headers.get("content-type", ""))
                self.assertIn("attachment; filename=", headers.get("content-disposition", ""))
                self.assertEqual(raw.decode("utf-8"), py_content, f"CSV 不一致: {kind}/{range_key}/{app}")
                self.assertTrue(raw.decode("utf-8").startswith("\ufeff"))
                self.assertEqual(py_meta, "text/csv; charset=utf-8")

        status, headers, raw = self.http(self.port, "GET", "/api/export?format=json&range=all&app=all")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers.get("content-type", ""))
        rs_json = json.loads(raw.decode("utf-8"))
        py_json = json.loads(self.py_service.export_data("json", "events", "all", "all")[1])
        self.assert_parity(py_json, rs_json, "export_json")

    def test_settings_parity_validation_and_persistence(self) -> None:
        payload = {
            "currency": "USD",
            "usd_to_cny": 7.34567,
            "codex_official_tokens": "15,440,000,000",
            "include_free_models": False,
            "prices": {
                "custom-model": {"input": "1.25", "cache_read": 0, "cache_write": None, "output": 4, "blended": None},
                "gpt-6.2-sol": {"input": 3, "cache_read": 0.2, "cache_write": 3, "output": 12, "blended": 0.2},
                "empty-model": {"input": "", "output": None},
            },
        }
        py_cfg = self.py_service.save_settings(payload)
        status, headers, raw = self.http(self.port, "POST", "/api/settings", body=payload)
        self.assertEqual(status, 200, raw)
        rs_cfg = json.loads(raw.decode("utf-8"))["config"]
        self.assert_parity(py_cfg, rs_cfg, "settings_config")
        self.assertEqual(rs_cfg["usd_to_cny"], 7.3457)
        self.assertEqual(rs_cfg["codex_official_tokens"], 15_440_000_000)
        self.assertFalse(rs_cfg["include_free_models"])
        self.assertNotIn("empty-model", rs_cfg["prices"])

        # 保存后两边 meta 与 overview 仍一致
        status, meta = self.http_json(self.port, "/api/meta")
        self.assertEqual(status, 200)
        self.assert_parity(self.py_service.get_meta(), meta["meta"], "meta_after_settings")
        status, payload_ov = self.http_json(self.port, "/api/overview?range=all&app=all")
        self.assert_parity(self.py_service.get_overview("all", "all"), payload_ov["overview"], "overview_after_settings")

        # 持久化：新进程读取同一 data 目录也应看到配置（由 save_config 写入 config.json）
        cfg = json.loads((self.rs_data / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["currency"], "USD")
        self.assertEqual(cfg["usd_to_cny"], 7.3457)
        self.assertEqual(cfg["codex_official_tokens"], 15_440_000_000)

        for bad in (
            {"currency": "EUR"},
            {"usd_to_cny": True},
            {"usd_to_cny": "abc"},
            {"usd_to_cny": 0.01},
            {"prices": []},
            {"prices": {"x": {"input": True}}},
            {"prices": {"x": {"input": -1}}},
            {"codex_official_tokens": True},
            {"codex_official_tokens": "abc"},
            {"codex_official_tokens": 0},
            {"codex_official_tokens": 1.5},
            {"codex_official_tokens": -5},
            {"include_free_models": "yes"},
            {"include_free_models": 1},
            {"include_free_models": None},
        ):
            status, _, raw = self.http(self.port, "POST", "/api/settings", body=bad)
            self.assertEqual(status, 400, f"应拒绝非法设置 {bad}: {raw!r}")
            self.assertFalse(json.loads(raw.decode("utf-8"))["ok"])
        status, _, raw = self.http(self.port, "POST", "/api/settings", body=b"[]")
        self.assertEqual(status, 400)
        status, _, raw = self.http(self.port, "POST", "/api/settings", body=b"not-json")
        self.assertEqual(status, 400)

    def test_overview_cache_hit_and_invalidation(self) -> None:
        path = "/api/overview?range=all&app=all"
        status, headers, raw = self.http(self.port, "GET", path)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("x-ledger-cache"), "miss")
        before = json.loads(raw.decode("utf-8"))["overview"]["summary"]["cost_total_usd"]
        status, headers, _ = self.http(self.port, "GET", path)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("x-ledger-cache"), "hit")
        # 不同筛选条件独立缓存
        status, headers, _ = self.http(self.port, "GET", "/api/overview?range=30d&app=codex")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("x-ledger-cache"), "miss")
        status, headers, _ = self.http(self.port, "GET", "/api/overview?range=30d&app=codex")
        self.assertEqual(headers.get("x-ledger-cache"), "hit")

        # 保存设置后立即失效，且改价确实反映到费用汇总
        settings = {
            "currency": "USD",
            "prices": {
                "deepseek-v4-flash": {"input": 100, "cache_read": 0, "cache_write": 0, "output": 100},
            },
        }
        status, _, raw = self.http(self.port, "POST", "/api/settings", body=settings)
        self.assertEqual(status, 200, raw)
        status, headers, raw = self.http(self.port, "GET", path)
        self.assertEqual(headers.get("x-ledger-cache"), "miss")
        after = json.loads(raw.decode("utf-8"))["overview"]["summary"]["cost_total_usd"]
        self.assertNotEqual(after, before, "改价后总览费用应变化")
        status, meta = self.http_json(self.port, "/api/meta")
        self.assertEqual(meta["meta"]["config"]["currency"], "USD")
        status, headers, _ = self.http(self.port, "GET", path)
        self.assertEqual(headers.get("x-ledger-cache"), "hit")

        # 刷新（即使源数据没变，仍写入新的 last_scan）后立即失效
        status, _, _ = self.http(self.port, "POST", "/api/refresh", body={})
        self.assertEqual(status, 200)
        status, headers, _ = self.http(self.port, "GET", path)
        self.assertEqual(headers.get("x-ledger-cache"), "miss")
        status, headers, _ = self.http(self.port, "GET", path)
        self.assertEqual(headers.get("x-ledger-cache"), "hit")

    def test_refresh_endpoint_updates_from_fixtures(self) -> None:
        before = self.py_service.get_overview("all", "all")["summary"]["total_tokens"]
        status, headers, raw = self.http(self.port, "POST", "/api/refresh", body={})
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual([a["app"] for a in payload["refresh"]["apps"]],
                         ["opencode", "codex", "workbuddy", "cherrystudio", "traework", "claudecode", "cline"])
        self.assertEqual([a["status"] for a in payload["refresh"]["apps"]],
                         ["ok", "ok", "ok", "ok", "locked", "not_found", "not_found"])
        self.assertEqual(sum(a["total_tokens"] for a in payload["refresh"]["apps"]), before)
        status, ov = self.http_json(self.port, "/api/overview?range=all&app=all")
        self.assertEqual(status, 200)
        self.assertEqual(ov["overview"]["summary"]["total_tokens"], before)

    def test_static_security_host_and_error_routes(self) -> None:
        status, headers, raw = self.http(self.port, "GET", "/")
        self.assertEqual(status, 200)
        html = raw.decode("utf-8")
        self.assertIn("Token 计费管理器", html)
        self.assertIn("text/html", headers.get("content-type", ""))
        self.assertIn("default-src 'self'", headers.get("content-security-policy", ""))
        self.assertEqual(headers.get("x-frame-options"), "DENY")
        self.assertTrue(headers.get("server", "").startswith("TokenLedger/1.8.0"))

        status, headers, raw = self.http(self.port, "GET", "/favicon.ico")
        self.assertEqual(status, 204)
        self.assertEqual(raw, b"")

        status, headers, raw = self.http(self.port, "GET", "/api/health", headers={"Host": "evil.example:80"})
        self.assertEqual(status, 403)
        self.assertFalse(json.loads(raw.decode("utf-8"))["ok"])

        for path, expected in (
            ("/api/overview?range=bogus", 400),
            ("/api/overview?app=bogus", 400),
            ("/api/sessions?limit=x", 400),
            ("/api/sessions?offset=x", 400),
            ("/api/export?format=xml", 400),
            ("/api/export?format=csv&kind=bogus", 400),
            ("/api/export?format=csv&kind=events&range=bogus", 400),
            ("/api/does-not-exist", 404),
            ("/nope", 404),
        ):
            status, headers, raw = self.http(self.port, "GET", path)
            self.assertEqual(status, expected, f"{path}: {raw!r}")
            self.assertFalse(json.loads(raw.decode("utf-8"))["ok"])
        status, _, raw = self.http(self.port, "POST", "/api/nope", body={})
        self.assertEqual(status, 404)
        status, _, raw = self.http(self.port, "POST", "/api/refresh", body=b"x" * 2_100_000)
        self.assertEqual(status, 400)


class RustServerV18FreeTests(RustServerBase):
    def setUp(self) -> None:
        super().setUp()
        self.fixtures = Fixtures(self.root / "fixtures")
        self.claude_dir = self.root / "claude-config"
        proj = self.claude_dir / "projects" / "-work-free"
        proj.mkdir(parents=True)
        today = str(__import__("datetime").date.today()) + "T12:00:00Z"
        lines = [
            {"type": "assistant", "sessionId": "s-paid", "requestId": "r-paid", "timestamp": today,
             "cwd": "C:\\work\\paid", "isSidechain": False,
             "message": {"id": "m1", "role": "assistant", "model": "gpt-6.2-sol",
                         "usage": {"input_tokens": 1_000_000, "output_tokens": 0}}},
            {"type": "assistant", "sessionId": "s-free", "requestId": "r-free", "timestamp": today,
             "cwd": "C:\\work\\free", "isSidechain": False,
             "message": {"id": "m2", "role": "assistant", "model": "x-preview-f-free",
                         "usage": {"input_tokens": 2_000_000, "output_tokens": 0}}},
            {"type": "assistant", "sessionId": "s-free-2", "requestId": "r-free-2", "timestamp": today,
             "cwd": "C:\\work\\free", "isSidechain": True,
             "message": {"id": "m3", "role": "assistant", "model": "deepseek-v4.1-flash-free",
                         "usage": {"input_tokens": 500_000, "output_tokens": 0}}},
        ]
        (proj / "session-free.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8"
        )
        self.no_cline = self.root / "no-cline"
        self.env = {
            "OPENCODE_DB": str(self.fixtures.opencode_path),
            "CODEX_STATE_DB": str(self.fixtures.codex_path),
            "WORKBUDDY_HOME": str(self.fixtures.wb_home),
            "CHERRYSTUDIO_DB": str(self.fixtures.cherry_path),
            "TRAEWORK_DB": str(self.fixtures.trae_home),
            "CLAUDE_CONFIG_DIR": str(self.claude_dir),
            "CLINE_STORAGE_DIR": str(self.no_cline),
        }
        adapters = [
            OpenCodeAdapter(self.fixtures.opencode_path),
            CodexAdapter(self.fixtures.codex_path),
            WorkBuddyAdapter(home_dir=self.fixtures.wb_home),
            CherryStudioAdapter(self.fixtures.cherry_path),
            TraeWorkAdapter(self.fixtures.trae_home),
            ClaudeCodeAdapter(config_dir=self.claude_dir),
            ClineAdapter(storage_dir=self.no_cline),
        ]
        self.py_data = self.root / "py_data"
        self.rs_data = self.root / "rs_data"
        self.py_service = TokenService(self.py_data, adapters=adapters)
        self.py_service.refresh()
        env = os.environ.copy()
        env.update(self.env)
        proc = subprocess.run(
            [str(RUST_EXE), "scan", "--data-dir", str(self.rs_data), "--home", str(self.root / "home")],
            cwd=str(PROJECT_DIR), env=env, capture_output=True, text=True, timeout=60, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.port = self.start_server(self.rs_data, extra_env=self.env)

    def assert_parity(self, py_value, rs_value, label: str) -> None:
        diffs = json_diff(normalize(py_value), normalize(rs_value), label)
        self.assertFalse(diffs, f"{label} 与 Python 响应不一致：\n" + "\n".join(diffs[:10]))

    def test_free_toggle_api_parity_and_declaration(self) -> None:
        status, payload = self.http_json(self.port, "/api/overview?range=all&app=all")
        self.assertEqual(status, 200)
        ov = payload["overview"]
        self.assert_parity(self.py_service.get_overview("all", "all"), ov, "free_on_overview")
        self.assertEqual(ov["summary"]["free_tokens"], 2_500_000)
        self.assertEqual(ov["summary"]["free_events"], 2)
        self.assertEqual(ov["summary"]["free_models"], 2)
        self.assertTrue(ov["summary"]["free_included"])
        self.assertEqual(ov["summary"]["free_cost_usd"], 0.0)
        self.assertTrue(ov["free_policy"]["included"])
        self.assertIn("Free", ov["free_policy"]["notice"])
        claude_app = next(a for a in ov["apps"] if a["app"] == "claudecode")
        self.assertEqual(claude_app["free_tokens"], 2_500_000)
        self.assertEqual(claude_app["free_models"], 2)
        # 关闭 Free 计入：API 与 Python 一致，免费 token 被排除但声明仍显示被排除数量
        self.py_service.save_settings({"include_free_models": False})
        status, _, raw = self.http(self.port, "POST", "/api/settings", body={"include_free_models": False})
        self.assertEqual(status, 200, raw)
        self.assertFalse(json.loads(raw.decode("utf-8"))["config"]["include_free_models"])
        status, payload_off = self.http_json(self.port, "/api/overview?range=all&app=all")
        ov_off = payload_off["overview"]
        self.assert_parity(self.py_service.get_overview("all", "all"), ov_off, "free_off_overview")
        self.assertFalse(ov_off["summary"]["free_included"])
        self.assertEqual(ov_off["summary"]["free_tokens"], 2_500_000)
        self.assertEqual(ov_off["summary"]["free_events"], 2)
        self.assertTrue(all(not m.get("is_free") for m in ov_off["models"]))
        status, payload_sessions = self.http_json(self.port, "/api/sessions?range=all&app=all&limit=100")
        self.assertEqual(status, 200)
        self.assert_parity(self.py_service.get_sessions("all", "all", 100, 0), payload_sessions["sessions"], "free_off_sessions")
        self.assertNotIn("s-free", [x["session_id"] for x in payload_sessions["sessions"]["items"]])
        py_meta, py_csv = self.py_service.export_data("csv", "events", "all", "all")[:2]
        status, headers, raw = self.http(
            self.port, "GET", "/api/export?format=csv&kind=events&range=all&app=all"
        )
        self.assertEqual(status, 200)
        self.assertEqual(raw.decode("utf-8"), py_csv)
        self.assertNotIn("x-preview-f-free", raw.decode("utf-8"))
        # 重新开启立即恢复
        self.py_service.save_settings({"include_free_models": True})
        status, _, raw = self.http(self.port, "POST", "/api/settings", body={"include_free_models": True})
        self.assertEqual(status, 200, raw)
        status, payload_on = self.http_json(self.port, "/api/overview?range=all&app=all")
        self.assert_parity(self.py_service.get_overview("all", "all"), payload_on["overview"], "free_restored_overview")
        self.assertEqual(payload_on["overview"]["summary"]["free_tokens"], 2_500_000)
        self.assertTrue(payload_on["overview"]["summary"]["free_included"])


class RustServerEmptyTests(RustServerBase):
    def test_empty_data_dir_health_meta_overview(self) -> None:
        data_dir = self.root / "empty_data"
        port = self.start_server(data_dir, scan=False)
        status, health = self.http_json(port, "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["version"], "1.8.0")
        self.assertEqual(health["app"], "token-ledger")

        py_service = TokenService(self.root / "py_empty")
        status, meta = self.http_json(port, "/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(json_diff(normalize(py_service.get_meta()), normalize(meta["meta"]), "empty_meta"), [])
        status, ov = self.http_json(port, "/api/overview?range=all&app=all")
        self.assertEqual(status, 200)
        self.assertEqual(json_diff(normalize(py_service.get_overview("all", "all")), normalize(ov["overview"]), "empty_overview"), [])
        self.assertEqual(ov["overview"]["summary"]["total_tokens"], 0)
        self.assertEqual(len(ov["overview"]["apps"]), 7)
        self.assertTrue(ov["overview"]["integrity"]["ok"])
        status, sessions = self.http_json(port, "/api/sessions?range=all&app=all")
        self.assertEqual(status, 200)
        self.assertEqual(sessions["sessions"]["total"], 0)
        self.assertEqual(sessions["sessions"]["items"], [])


if __name__ == "__main__":
    unittest.main()