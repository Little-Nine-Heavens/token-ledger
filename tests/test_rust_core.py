"""Rust 扫描核心与 Python 基线在合成边界夹具上的逐事件回归测试。

依赖已编译的 core-rust/target/release/ledger-core.exe；若不存在则跳过。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_DIR = Path(__file__).resolve().parents[1]
TESTS_DIR = PROJECT_DIR / "tests"
SERVER_DIR = PROJECT_DIR / "server"
for p in (str(TESTS_DIR), str(SERVER_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from adapters import (  # noqa: E402
    CherryStudioAdapter,
    ClaudeCodeAdapter,
    ClineAdapter,
    CodexAdapter,
    OpenCodeAdapter,
    TraeWorkAdapter,
    WorkBuddyAdapter,
)
from reconcile_rust import compare_db  # noqa: E402
from service import TokenService  # noqa: E402
from test_core import Fixtures, epoch, make_codex_precision_fixture, make_codex_rollout_fixture  # noqa: E402

RUST_EXE = PROJECT_DIR / "core-rust" / "target" / "release" / "ledger-core.exe"


@unittest.skipUnless(RUST_EXE.exists(), "Rust 核心尚未编译（core-rust/target/release/ledger-core.exe）")
class RustCoreFixtureParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="token-ledger-rust-fixture-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.fixtures = Fixtures(self.root / "fixtures")
        self.empty_sessions = self.root / "no-codex-sessions"
        self.no_claude = self.root / "no-claude"
        self.no_cline = self.root / "no-cline"
        self.env = {
            "OPENCODE_DB": str(self.fixtures.opencode_path),
            "CODEX_STATE_DB": str(self.fixtures.codex_path),
            "CODEX_SESSIONS_DIR": str(self.empty_sessions),
            "WORKBUDDY_HOME": str(self.fixtures.wb_home),
            "CHERRYSTUDIO_DB": str(self.fixtures.cherry_path),
            "TRAEWORK_DB": str(self.fixtures.trae_home),
            "CLAUDE_CONFIG_DIR": str(self.no_claude),
            "CLINE_STORAGE_DIR": str(self.no_cline),
        }
        self.py_data = self.root / "py-data"
        self.rs_data = self.root / "rs-data"

    def _adapters(self):
        return [
            OpenCodeAdapter(self.fixtures.opencode_path),
            CodexAdapter(self.fixtures.codex_path, sessions_dir=self.empty_sessions),
            WorkBuddyAdapter(self.fixtures.wb_home),
            CherryStudioAdapter(self.fixtures.cherry_path),
            TraeWorkAdapter(self.fixtures.trae_home),
            ClaudeCodeAdapter(config_dir=self.no_claude),
            ClineAdapter(storage_dir=self.no_cline),
        ]

    def _run_rust(self) -> dict:
        with mock.patch.dict(os.environ, self.env, clear=False):
            proc = subprocess.run(
                [str(RUST_EXE), "scan", "--data-dir", str(self.rs_data), "--home", str(self.root / "home")],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(payload["ok"])
        return payload

    def test_opencode_v2_fixture_parity(self) -> None:
        """新版 OpenCode（session_v2 + session_message）与旧表重叠、去重后，Rust 与 Python 逐事件一致。"""
        root = self.root / "opencode-v2"
        fixtures = Fixtures(root / "fixtures", include_opencode_v2=True)
        empty_sessions = root / "no-codex-sessions"
        env = {
            "OPENCODE_DB": str(fixtures.opencode_path),
            "CODEX_STATE_DB": str(fixtures.codex_path),
            "CODEX_SESSIONS_DIR": str(empty_sessions),
            "WORKBUDDY_HOME": str(fixtures.wb_home),
            "CHERRYSTUDIO_DB": str(fixtures.cherry_path),
            "TRAEWORK_DB": str(fixtures.trae_home),
            "CLAUDE_CONFIG_DIR": str(root / "no-claude"),
            "CLINE_STORAGE_DIR": str(root / "no-cline"),
        }
        py_data = root / "py-data"
        rs_data = root / "rs-data"
        with mock.patch.dict(os.environ, env, clear=False):
            service = TokenService(
                py_data,
                adapters=[
                    OpenCodeAdapter(fixtures.opencode_path),
                    CodexAdapter(fixtures.codex_path, sessions_dir=empty_sessions),
                    WorkBuddyAdapter(fixtures.wb_home),
                    CherryStudioAdapter(fixtures.cherry_path),
                    TraeWorkAdapter(fixtures.trae_home),
                    ClaudeCodeAdapter(config_dir=root / "no-claude"),
                    ClineAdapter(storage_dir=root / "no-cline"),
                ],
            )
            refresh = service.refresh()
        with mock.patch.dict(os.environ, env, clear=False):
            proc = subprocess.run(
                [str(RUST_EXE), "scan", "--data-dir", str(rs_data), "--home", str(root / "home")],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(payload["ok"])
        by_app = {row["app"]: row for row in payload["apps"]}
        self.assertEqual(by_app["opencode"]["records"], 8)
        self.assertEqual(by_app["opencode"]["total_tokens"], 608_084)
        py_oc = next(row for row in refresh["apps"] if row["app"] == "opencode")
        self.assertEqual((py_oc["records"], py_oc["total_tokens"]), (8, 608_084))
        ok, problems = compare_db(py_data / "usage.db", rs_data / "usage.db")
        self.assertTrue(ok, "\n".join(problems))

    def test_fixture_parity_and_incremental_workbuddy(self) -> None:
        service = TokenService(self.py_data, adapters=self._adapters())
        service.refresh()
        first = self._run_rust()
        by_app = {row["app"]: row for row in first["apps"]}
        self.assertEqual(by_app["workbuddy"]["changed_files"], 2)
        self.assertEqual(by_app["traework"]["status"], "locked")
        self.assertEqual(by_app["codex"]["events_scanned"], 3)

        ok, problems = compare_db(self.py_data / "usage.db", self.rs_data / "usage.db")
        self.assertTrue(ok, "\n".join(problems))

        # 第二次：WorkBuddy 无变化 → Rust 走缓存，不重扫，统计不变
        second = self._run_rust()
        by_app2 = {row["app"]: row for row in second["apps"]}
        self.assertEqual(by_app2["workbuddy"]["changed_files"], 0)
        self.assertEqual(by_app2["workbuddy"]["events_scanned"], 0)
        self.assertEqual(by_app2["workbuddy"]["records"], by_app["workbuddy"]["records"])
        service.refresh()
        ok2, problems2 = compare_db(self.py_data / "usage.db", self.rs_data / "usage.db")
        self.assertTrue(ok2, "\n".join(problems2))

        # 第三次：改写 WorkBuddy 日志（追加一条新消息）→ 触发全量重扫并替换旧事件
        extra_line = json.dumps({
            "type": "assistant", "sessionId": "s1", "timestamp": epoch(0), "cwd": "/work/buddy-demo",
            "providerData": {"messageId": "m_new", "model": "deepseek-v4.1-flash", "rawUsage": {}},
            "message": {"role": "assistant", "usage": {
                "input_tokens": 300, "output_tokens": 40, "total_tokens": 340, "cache_read_input_tokens": 100,
            }},
        })
        with self.fixtures.wb_file_a.open("a", encoding="utf-8") as fh:
            fh.write(extra_line + "\n")
        service.refresh()
        third = self._run_rust()
        by_app3 = {row["app"]: row for row in third["apps"]}
        self.assertGreaterEqual(by_app3["workbuddy"]["changed_files"], 1)
        self.assertEqual(by_app3["workbuddy"]["records"], by_app["workbuddy"]["records"] + 1)
        ok3, problems3 = compare_db(self.py_data / "usage.db", self.rs_data / "usage.db")
        self.assertTrue(ok3, "\n".join(problems3))

    def test_service_prefers_rust_core_when_env_set(self) -> None:
        baseline = TokenService(self.py_data, adapters=self._adapters())
        baseline.refresh()
        rust_py_data = self.root / "py-data-via-rust"
        env = dict(self.env)
        env["TOKEN_LEDGER_RUST_CORE"] = str(RUST_EXE)
        with mock.patch.dict(os.environ, env, clear=False):
            service = TokenService(rust_py_data, adapters=None)
            result = service.refresh()
        self.assertEqual(result.get("core"), "rust")
        self.assertEqual(result["version"], "1.8.0")
        self.assertEqual(len(result["apps"]), 7)
        ok, problems = compare_db(self.py_data / "usage.db", rust_py_data / "usage.db")
        self.assertTrue(ok, "\n".join(problems))

    def test_codex_plan_type_parity(self) -> None:
        sessions = self.root / "codex-sessions" / "2026" / "12" / "10"
        sessions.mkdir(parents=True)
        (sessions / "rollout-test.jsonl").write_text(
            '{"payload":{"type":"token_count","rate_limits":{"plan_type":"plus"}}}\n',
            encoding="utf-8",
        )
        self.env["CODEX_SESSIONS_DIR"] = str(sessions.parents[2])
        service = TokenService(self.py_data, adapters=[
            OpenCodeAdapter(self.fixtures.opencode_path),
            CodexAdapter(self.fixtures.codex_path, sessions_dir=sessions.parents[2]),
            WorkBuddyAdapter(self.fixtures.wb_home),
            CherryStudioAdapter(self.fixtures.cherry_path),
            TraeWorkAdapter(self.fixtures.trae_home),
            ClaudeCodeAdapter(config_dir=self.no_claude),
            ClineAdapter(storage_dir=self.no_cline),
        ])
        service.refresh()
        self._run_rust()
        ok, problems = compare_db(self.py_data / "usage.db", self.rs_data / "usage.db")
        self.assertTrue(ok, "\n".join(problems))
        import sqlite3
        con = sqlite3.connect(f"file:{(self.rs_data / 'usage.db').as_posix()}?mode=ro", uri=True)
        try:
            extra = json.loads(con.execute("SELECT extra_json FROM app_status WHERE app='codex'").fetchone()[0])
        finally:
            con.close()
        self.assertEqual(extra["plan_type"], "plus")
        self.assertEqual(extra["plan_label"], "ChatGPT Plus")
        self.assertEqual(extra["billing_mode"], "subscription")

    def test_codex_rollout_parity_and_cache(self) -> None:
        root = self.root / "codex-rollout"
        rollout_db, rollout_sessions = make_codex_rollout_fixture(root / "fixture")
        fixtures = Fixtures(root / "others")
        py_data = root / "py-data"
        rs_data = root / "rs-data"
        env = {
            "OPENCODE_DB": str(fixtures.opencode_path),
            "CODEX_STATE_DB": str(rollout_db),
            "CODEX_SESSIONS_DIR": str(rollout_sessions),
            "WORKBUDDY_HOME": str(fixtures.wb_home),
            "CHERRYSTUDIO_DB": str(fixtures.cherry_path),
            "TRAEWORK_DB": str(fixtures.trae_home),
            "CLAUDE_CONFIG_DIR": str(root / "no-claude"),
            "CLINE_STORAGE_DIR": str(root / "no-cline"),
        }
        adapters = [
            OpenCodeAdapter(fixtures.opencode_path),
            CodexAdapter(rollout_db, sessions_dir=rollout_sessions),
            WorkBuddyAdapter(fixtures.wb_home),
            CherryStudioAdapter(fixtures.cherry_path),
            TraeWorkAdapter(fixtures.trae_home),
            ClaudeCodeAdapter(config_dir=root / "no-claude"),
            ClineAdapter(storage_dir=root / "no-cline"),
        ]
        with mock.patch.dict(os.environ, env, clear=False):
            service = TokenService(py_data, adapters=adapters)
            first_py = service.refresh()
        py_codex = next(a for a in first_py["apps"] if a["app"] == "codex")
        self.assertEqual((py_codex["records"], py_codex["total_tokens"]), (4, 1_570))
        self.assertTrue((py_data / "codex_rollout_index.json").exists())

        def run_rust() -> dict:
            with mock.patch.dict(os.environ, env, clear=False):
                proc = subprocess.run(
                    [str(RUST_EXE), "scan", "--data-dir", str(rs_data), "--home", str(root / "home")],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertTrue(payload["ok"])
            return payload

        first_rs = run_rust()
        rs_codex = next(a for a in first_rs["apps"] if a["app"] == "codex")
        self.assertEqual((rs_codex["records"], rs_codex["total_tokens"]), (4, 1_570))
        ok, problems = compare_db(py_data / "usage.db", rs_data / "usage.db")
        self.assertTrue(ok, "\n".join(problems))
        cache_path = rs_data / "codex_rollout_index.json"
        self.assertTrue(cache_path.exists())

        def rust_codex_extra() -> dict:
            import sqlite3
            con = sqlite3.connect(f"file:{(rs_data / 'usage.db').as_posix()}?mode=ro", uri=True)
            try:
                return json.loads(con.execute("SELECT extra_json FROM app_status WHERE app='codex'").fetchone()[0])
            finally:
                con.close()

        extra_first = rust_codex_extra()
        self.assertEqual(extra_first["rollout_files_parsed"], 4)
        self.assertEqual(extra_first["rollout_files_cached"], 0)

        with mock.patch.dict(os.environ, env, clear=False):
            service.refresh()
        second_rs = run_rust()
        rs_codex2 = next(a for a in second_rs["apps"] if a["app"] == "codex")
        self.assertEqual((rs_codex2["records"], rs_codex2["total_tokens"]), (4, 1_570))
        extra = rust_codex_extra()
        self.assertEqual(extra["rollout_files_parsed"], 0)
        self.assertEqual(extra["rollout_files_cached"], 4)
        self.assertEqual(extra["rollout_calls"], 5)
        ok2, problems2 = compare_db(py_data / "usage.db", rs_data / "usage.db")
        self.assertTrue(ok2, "\n".join(problems2))

        # 模拟旧版遗留的 fork 线程汇总行放大到 5,000,000；Rust 重扫必须原子清除并只保留真实 1,000。
        import sqlite3
        stale_key = "codex:11111111-1111-7111-8111-111111111111"
        con = sqlite3.connect(rs_data / "usage.db")
        con.execute(
            "INSERT INTO events (event_key, app, source, ts, event_date, session_id, project, model, provider, "
            "input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens, unknown_tokens, "
            "total_tokens, calls, native_cost, native_cost_currency, measurement, detail, first_seen_at, last_seen_at) "
            "VALUES (?, 'codex', 'state_5.sqlite', 1, '2026-12-01', '11111111-1111-7111-8111-111111111111', "
            "'fork-app', 'gpt-fork', 'openai', 0,0,0,0,0,5000000,5000000,0,NULL,NULL,'aggregate','thread',1,1)",
            (stale_key,),
        )
        con.commit()
        con.close()
        third_rs = run_rust()
        rs_codex3 = next(a for a in third_rs["apps"] if a["app"] == "codex")
        self.assertEqual((rs_codex3["records"], rs_codex3["total_tokens"]), (4, 1_570))
        con = sqlite3.connect(rs_data / "usage.db")
        try:
            keys = {row[0] for row in con.execute("SELECT event_key FROM events WHERE app='codex'")}
            fork_total = con.execute(
                "SELECT COALESCE(SUM(total_tokens),0) FROM events WHERE app='codex' AND session_id=?",
                ("11111111-1111-7111-8111-111111111111",),
            ).fetchone()[0]
        finally:
            con.close()
        self.assertNotIn(stale_key, keys)
        self.assertEqual(fork_total, 1_000)
        ok3, problems3 = compare_db(py_data / "usage.db", rs_data / "usage.db")
        self.assertTrue(ok3, "\n".join(problems3))

    def test_codex_precision_parity(self) -> None:
        root = self.root / "codex-precision"
        rollout_db, rollout_sessions = make_codex_precision_fixture(root / "fixture")
        fixtures = Fixtures(root / "others")
        py_data = root / "py-data"
        rs_data = root / "rs-data"
        env = {
            "OPENCODE_DB": str(fixtures.opencode_path),
            "CODEX_STATE_DB": str(rollout_db),
            "CODEX_SESSIONS_DIR": str(rollout_sessions),
            "WORKBUDDY_HOME": str(fixtures.wb_home),
            "CHERRYSTUDIO_DB": str(fixtures.cherry_path),
            "TRAEWORK_DB": str(fixtures.trae_home),
            "CLAUDE_CONFIG_DIR": str(root / "no-claude"),
            "CLINE_STORAGE_DIR": str(root / "no-cline"),
        }
        adapters = [
            OpenCodeAdapter(fixtures.opencode_path),
            CodexAdapter(rollout_db, sessions_dir=rollout_sessions),
            WorkBuddyAdapter(fixtures.wb_home),
            CherryStudioAdapter(fixtures.cherry_path),
            TraeWorkAdapter(fixtures.trae_home),
            ClaudeCodeAdapter(config_dir=root / "no-claude"),
            ClineAdapter(storage_dir=root / "no-cline"),
        ]
        with mock.patch.dict(os.environ, env, clear=False):
            first_py = TokenService(py_data, adapters=adapters).refresh()
        with mock.patch.dict(os.environ, env, clear=False):
            proc = subprocess.run(
                [str(RUST_EXE), "scan", "--data-dir", str(rs_data), "--home", str(root / "home")],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        first_rs = json.loads(proc.stdout.strip().splitlines()[-1])
        py_codex = next(a for a in first_py["apps"] if a["app"] == "codex")
        rs_codex = next(a for a in first_rs["apps"] if a["app"] == "codex")
        self.assertEqual(
            (py_codex["records"], py_codex["total_tokens"]),
            (rs_codex["records"], rs_codex["total_tokens"]),
        )
        self.assertEqual((rs_codex["records"], rs_codex["total_tokens"]), (6, 52_820))
        ok, problems = compare_db(py_data / "usage.db", rs_data / "usage.db")
        self.assertTrue(ok, "\n".join(problems))

        def extra_of(data_dir: Path) -> dict:
            con = sqlite3.connect(f"file:{(data_dir / 'usage.db').as_posix()}?mode=ro", uri=True)
            try:
                return json.loads(con.execute("SELECT extra_json FROM app_status WHERE app='codex'").fetchone()[0])
            finally:
                con.close()

        py_extra, rs_extra = extra_of(py_data), extra_of(rs_data)
        for key in (
            "rollout_files", "rollout_calls", "rollout_duplicate_records", "exact_events", "legacy_events",
            "orphan_rollout_threads", "orphan_rollout_tokens", "rollout_tokens_sum", "db_tokens_sum",
            "tokens_removed_vs_db", "threads_recalibrated",
        ):
            self.assertEqual(py_extra[key], rs_extra[key], key)
        cache_path = rs_data / "codex_rollout_index.json"
        cache_text = cache_path.read_text(encoding="utf-8")
        self.assertNotIn("resp_aaa", cache_text)
        self.assertNotIn("SECRET_PROMPT_BAIT", cache_text)
        self.assertEqual(json.loads(cache_text)["version"], 2)
        with mock.patch.dict(os.environ, env, clear=False):
            proc2 = subprocess.run(
                [str(RUST_EXE), "scan", "--data-dir", str(rs_data), "--home", str(root / "home")],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            )
        self.assertEqual(proc2.returncode, 0, proc2.stderr + proc2.stdout)
        self.assertEqual(extra_of(rs_data)["rollout_files_cached"], 4)
        with mock.patch.dict(os.environ, env, clear=False):
            second_py = TokenService(py_data, adapters=adapters).refresh()
        self.assertEqual(next(a for a in second_py["apps"] if a["app"] == "codex")["records"], 6)
        ok2, problems2 = compare_db(py_data / "usage.db", rs_data / "usage.db")
        self.assertTrue(ok2, "\n".join(problems2))


    def test_claude_and_cline_parity(self) -> None:
        root = self.root / "v18-adapters"
        fixtures = Fixtures(root / "others")
        claude_dir = root / "claude-config"
        proj = claude_dir / "projects" / "-work-myproj"
        proj.mkdir(parents=True)
        (proj / "session-a.jsonl").write_text(
            "\n".join([
                json.dumps({"type": "assistant", "sessionId": "sess-a", "requestId": "req-1",
                            "timestamp": "2026-12-20T10:00:01Z", "cwd": "C:\\work\\myproj", "isSidechain": False,
                            "message": {"id": "msg_1", "role": "assistant", "model": "claude-sonnet-4-5-20250929",
                                        "content": "SECRET_REPLY_BETA",
                                        "usage": {"input_tokens": 100, "cache_read_input_tokens": 50,
                                                  "cache_creation_input_tokens": 20, "output_tokens": 30}}}),
                json.dumps({"type": "assistant", "sessionId": "sess-a", "requestId": "req-1",
                            "timestamp": "2026-12-20T10:00:02Z", "cwd": "C:\\work\\myproj", "isSidechain": False,
                            "message": {"id": "msg_1", "role": "assistant", "model": "claude-sonnet-4-5-20250929",
                                        "usage": {"input_tokens": 100, "cache_read_input_tokens": 50,
                                                  "cache_creation_input_tokens": 20, "output_tokens": 40}}}),
                json.dumps({"type": "assistant", "sessionId": "sess-a", "requestId": "req-2",
                            "timestamp": "2026-12-20T10:00:03Z", "cwd": "C:\\work\\myproj", "isSidechain": True,
                            "message": {"id": "msg_2", "role": "assistant", "model": "claude-haiku-4-5",
                                        "usage": {"input_tokens": 10, "output_tokens": 5}}}),
            ]) + "\n",
            encoding="utf-8",
        )
        cline_root = root / "cline-storage"
        task = cline_root / "saoudrizwan.claude-dev" / "tasks" / "task-one" / "ui_messages.json"
        task.parent.mkdir(parents=True)
        task.write_text(json.dumps([
            {"say": "api_req_started", "ts": 1766200000000,
             "text": json.dumps({"tokensIn": 100, "tokensOut": 50, "cacheReads": 20, "cacheWrites": 5,
                                 "cost": 1.25, "prompt": "SECRET_PROMPT_ALPHA"})},
        ]), encoding="utf-8")
        roo = cline_root / "rooveterinaryinc.roo-cline" / "tasks" / "task-roo" / "ui_messages.json"
        roo.parent.mkdir(parents=True)
        roo.write_text(json.dumps([
            {"say": "api_req_started", "ts": 1766200010000,
             "text": {"tokensIn": 7, "tokensOut": 3, "cacheReads": 0, "cacheWrites": 0}},
        ]), encoding="utf-8")

        empty_sessions = root / "no-codex-sessions"
        env = {
            "OPENCODE_DB": str(fixtures.opencode_path),
            "CODEX_STATE_DB": str(fixtures.codex_path),
            "CODEX_SESSIONS_DIR": str(empty_sessions),
            "WORKBUDDY_HOME": str(fixtures.wb_home),
            "CHERRYSTUDIO_DB": str(fixtures.cherry_path),
            "TRAEWORK_DB": str(fixtures.trae_home),
            "CLAUDE_CONFIG_DIR": str(claude_dir),
            "CLINE_STORAGE_DIR": str(cline_root),
        }
        py_data = root / "py-data"
        rs_data = root / "rs-data"
        adapters = [
            OpenCodeAdapter(fixtures.opencode_path),
            CodexAdapter(fixtures.codex_path, sessions_dir=empty_sessions),
            WorkBuddyAdapter(fixtures.wb_home),
            CherryStudioAdapter(fixtures.cherry_path),
            TraeWorkAdapter(fixtures.trae_home),
            ClaudeCodeAdapter(config_dir=claude_dir),
            ClineAdapter(storage_dir=cline_root),
        ]
        with mock.patch.dict(os.environ, env, clear=False):
            py_result = TokenService(py_data, adapters=adapters).refresh()
        with mock.patch.dict(os.environ, env, clear=False):
            proc = subprocess.run(
                [str(RUST_EXE), "scan", "--data-dir", str(rs_data), "--home", str(root / "home")],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        rs_result = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(rs_result["ok"])
        py_by_app = {row["app"]: row for row in py_result["apps"]}
        rs_by_app = {row["app"]: row for row in rs_result["apps"]}
        for app in ("claudecode", "cline"):
            self.assertEqual(py_by_app[app]["records"], rs_by_app[app]["records"], app)
            self.assertEqual(py_by_app[app]["total_tokens"], rs_by_app[app]["total_tokens"], app)
        self.assertEqual((rs_by_app["claudecode"]["records"], rs_by_app["claudecode"]["total_tokens"]), (2, 225))
        self.assertEqual((rs_by_app["cline"]["records"], rs_by_app["cline"]["total_tokens"]), (2, 185))
        ok, problems = compare_db(py_data / "usage.db", rs_data / "usage.db")
        self.assertTrue(ok, "\n".join(problems))
        # 二次扫描：无变化，不走全量替换、不重扫
        with mock.patch.dict(os.environ, env, clear=False):
            proc2 = subprocess.run(
                [str(RUST_EXE), "scan", "--data-dir", str(rs_data), "--home", str(root / "home")],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            )
        self.assertEqual(proc2.returncode, 0, proc2.stderr + proc2.stdout)
        rs2 = json.loads(proc2.stdout.strip().splitlines()[-1])
        rs2_by_app = {row["app"]: row for row in rs2["apps"]}
        self.assertEqual(rs2_by_app["claudecode"]["changed_files"], 0)
        self.assertEqual(rs2_by_app["claudecode"]["events_scanned"], 0)
        self.assertEqual(rs2_by_app["cline"]["changed_files"], 0)
        self.assertEqual(rs2_by_app["cline"]["events_scanned"], 0)
        with mock.patch.dict(os.environ, env, clear=False):
            TokenService(py_data, adapters=adapters).refresh()
        ok2, problems2 = compare_db(py_data / "usage.db", rs_data / "usage.db")
        self.assertTrue(ok2, "\n".join(problems2))


if __name__ == "__main__":
    unittest.main()
