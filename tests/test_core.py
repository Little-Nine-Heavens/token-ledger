"""Token 计费管理器 · 核心单元测试（全部使用临时目录中的合成数据）。

运行方式：
    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
SERVER_DIR = PROJECT_DIR / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from adapters import (  # noqa: E402
    AppScanResult,
    CherryStudioAdapter,
    ClaudeCodeAdapter,
    ClineAdapter,
    CodexAdapter,
    OpenCodeAdapter,
    TraeWorkAdapter,
    UsageEvent,
    WorkBuddyAdapter,
)
from app import create_server  # noqa: E402
from pricing import (  # noqa: E402
    DEFAULT_PRICE_PRESETS,
    FREE_MODEL_POLICY_NOTICE,
    build_price_lookup,
    builtin_litellm_prices,
    builtin_price_meta,
    cache_savings_for_event,
    cost_for_event,
    effective_model_entry,
    is_free_model,
    load_config,
    normalize_prices,
    resolve_model_entry,
    save_config,
)
from service import TokenService  # noqa: E402
from store import Store  # noqa: E402

TODAY = date.today()


def epoch(days_ago: int, hour: int = 12, *, millis: bool = False) -> int:
    day = TODAY - timedelta(days=days_ago)
    ts = int(datetime.combine(day, dtime(hour, 0)).timestamp())
    return ts * 1000 if millis else ts


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _codex_rec(
    tid: str,
    rid: str,
    usage: int,
    thread_total: int,
    *,
    timestamp: str = "2026-12-01T00:00:00Z",
    model: str | None = None,
    usage_obj: dict | None = None,
) -> dict:
    payload = {
        "thread_id": tid,
        "response_id": rid,
        "usage": usage_obj
        if usage_obj is not None
        else {"total_tokens": usage, "input_tokens": max(0, usage - 10), "output_tokens": min(10, usage)},
        "thread_token_usage": {"total_tokens": thread_total},
    }
    if model:
        payload["model"] = model
    return {"timestamp": timestamp, "type": "token_usage_record", "payload": payload}


def _codex_tc(
    total: int,
    *,
    timestamp: str = "2026-12-01T00:00:00Z",
    model: str | None = None,
    usage_obj: dict | None = None,
) -> dict:
    line = {
        "timestamp": timestamp,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {"total_token_usage": usage_obj if usage_obj is not None else {"total_tokens": total}},
        },
    }
    if model:
        line["payload"]["model"] = model
    return line


def _codex_ctx(model: str, *, timestamp: str = "2026-12-01T00:00:00Z", cwd: str | None = None) -> dict:
    payload: dict = {"model": model}
    if cwd:
        payload["cwd"] = cwd
    return {"timestamp": timestamp, "type": "turn_context", "payload": payload}


def _codex_meta(cwd: str, *, model: str | None = None, timestamp: str = "2026-12-01T00:00:00Z") -> dict:
    payload: dict = {"id": "meta", "cwd": cwd, "model_provider": "openai", "timestamp": timestamp}
    if model:
        payload["model"] = model
    return {"timestamp": timestamp, "type": "session_meta", "payload": payload}


def write_codex_rollout(path: Path, lines: list[dict], *, compress: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines).encode("utf-8")
    if compress:
        import zstandard

        path.write_bytes(zstandard.ZstdCompressor(level=3).compress(raw))
    else:
        path.write_bytes(raw)


def make_codex_rollout_fixture(root: Path) -> tuple[Path, Path]:
    """构造 Codex rollout 校准夹具：fork 继承基线、压缩/续段、旧格式 token_count、损坏修复副本。

    期望真实用量：
    - fork 线程：逐次 usage 200 + 800（重复行去重）= 1,000，而不是线程表继承的 5,000,000；
    - 分段线程：旧段 token_count 300 + 新段逐次 usage 50 + 150 = 500，而不是线程表 100；
    - 零用量线程：逐次 usage 70，线程表 tokens_used=0 也应入账；
    - *.repaired-*.jsonl 非规范副本应被排除。
    """
    folder = root / "codex"
    sessions = folder / "sessions"
    day = sessions / "2026" / "12"
    archived = folder / "archived_sessions"
    day.mkdir(parents=True, exist_ok=True)
    archived.mkdir(parents=True, exist_ok=True)
    fork_id = "11111111-1111-7111-8111-111111111111"
    seg_id = "22222222-2222-7222-8222-222222222222"
    zero_id = "33333333-3333-7333-8333-333333333333"
    seg_suffix = "44444444-4444-7444-8444-444444444444"

    fork_file = day / f"rollout-2026-12-01T00-00-00-{fork_id}.jsonl"
    write_codex_rollout(
        fork_file,
        [
            _codex_rec(fork_id, "resp_fork_1", 200, 5_000_200),
            _codex_rec(fork_id, "resp_fork_2", 800, 5_001_000),
            _codex_rec(fork_id, "resp_fork_2", 800, 5_001_000),  # 同文件重复 response_id 应去重
            _codex_tc(777),  # 有逐次记录时 token_count 不应重复计入
        ],
    )
    seg_arch = archived / f"rollout-2026-12-01T00-00-00-{seg_id}.jsonl.zst"
    write_codex_rollout(seg_arch, [_codex_tc(300)], compress=True)  # 旧格式，无 token_usage_record
    seg_zst = day / f"rollout-2026-12-02T00-00-00-{seg_id}_{seg_suffix}.jsonl.zst"
    write_codex_rollout(
        seg_zst,
        [
            _codex_rec(seg_id, "resp_seg_1", 50, 400),
            _codex_rec(seg_id, "resp_seg_1", 50, 400),
            _codex_rec(seg_id, "resp_seg_2", 150, 550),
        ],
        compress=True,
    )
    repaired = day / f"rollout-2026-12-02T00-00-00-{seg_id}_{seg_suffix}.repaired-20261203.jsonl"
    write_codex_rollout(
        repaired,
        [
            _codex_rec(seg_id, "resp_seg_1", 99_950, 99_950),
            _codex_rec(seg_id, "resp_seg_2", 99_150, 199_100),
            _codex_rec(seg_id, "resp_fake", 9_999, 209_099),
        ],
    )
    zero_file = day / f"rollout-2026-12-03T00-00-00-{zero_id}.jsonl"
    write_codex_rollout(zero_file, [_codex_rec(zero_id, "resp_zero_1", 70, 70)])

    db = folder / "state_5.sqlite"
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE threads (
            id TEXT PRIMARY KEY, created_at INTEGER, created_at_ms INTEGER,
            updated_at INTEGER, updated_at_ms INTEGER, model TEXT, model_provider TEXT,
            tokens_used INTEGER, cwd TEXT, thread_source TEXT, rollout_path TEXT, archived INTEGER
        );
        """
    )
    ts = epoch(2) * 1000
    rows = [
        (fork_id, epoch(2), ts, epoch(2), ts, "gpt-fork", "openai", 5_000_000, r"C:\work\fork-app", "user", str(fork_file), 0),
        (seg_id, epoch(2), ts, epoch(2), ts, "gpt-seg", "openai", 100, r"C:\work\seg-app", "user", str(seg_arch), 1),
        (zero_id, epoch(1), epoch(1) * 1000, epoch(1), epoch(1) * 1000, "gpt-zero", "openai", 0, r"C:\work\zero-app", "user", str(zero_file), 0),
    ]
    con.executemany("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return db, sessions


def make_codex_precision_fixture(root: Path) -> tuple[Path, Path]:
    """Phase 1 精度夹具：四项拆分、跨文件去重、跨天/换模型、孤儿、legacy、线程表回退。

    线程 aaaa（3 个聚合事件，总 2,550，4 次调用）：
      2026-12-01 gpt-alpha: input 1000 含 cached 600；uncached=400, cache_read=600,
        cache_write=50, output=200（reasoning 80 为子集不另加）, total 1300 → unknown 50。
      2026-12-02 gpt-alpha: uncached 200, cache_read 100, output 50, total 350。
      2026-12-02 gpt-beta: r3(200/100) + r4(200 uncached +300 cache_read +100 out = 600)，合计 900。
      r2 在同文件重复 1 次、archived 文件重复 1 次，应去重。
    线程 bbbb：无 rollout，回退 threads.tokens_used = 50,000（aggregate）。
    线程 dddd：仅旧格式 token_count（gpt-legacy，total 130，unknown 10），覆盖线程表 300。
    孤儿 cccc：不在 threads 表；session_meta cwd=C:\\work\\orphan，turn_context gpt-orphan；
      total 140，明细 80+20+30=130 → unknown 10。
    """
    folder = root / "codex"
    sessions = folder / "sessions"
    archived = folder / "archived_sessions"
    day1 = sessions / "2026" / "12"
    day1.mkdir(parents=True, exist_ok=True)
    archived.mkdir(parents=True, exist_ok=True)
    aaaa = "aaaaaaaa-aaaa-7aaa-8aaa-aaaaaaaaaaaa"
    bbbb = "bbbbbbbb-bbbb-7bbb-8bbb-bbbbbbbbbbbb"
    cccc = "cccccccc-cccc-7ccc-8ccc-cccccccccccc"
    dddd = "dddddddd-dddd-7ddd-8ddd-dddddddddddd"

    def usage(inp: int, cached: int, cw: int, out: int, reasoning: int, total: int) -> dict:
        return {
            "input_tokens": inp,
            "cached_input_tokens": cached,
            "cache_write_input_tokens": cw,
            "output_tokens": out,
            "reasoning_output_tokens": reasoning,
            "total_tokens": total,
        }

    secret_line = {
        "type": "response_item",
        "payload": {"type": "message", "content": "SECRET_PROMPT_BAIT_DO_NOT_STORE"},
    }
    file_a1 = day1 / f"rollout-2026-12-01T10-00-00-{aaaa}.jsonl"
    write_codex_rollout(
        file_a1,
        [
            _codex_meta(r"C:\work\precision"),
            secret_line,
            _codex_ctx("gpt-alpha", timestamp="2026-12-01T10:00:00Z"),
            _codex_rec(
                aaaa, "resp_aaa_1", 0, 0,
                timestamp="2026-12-01T10:00:00Z",
                usage_obj=usage(1000, 600, 50, 200, 80, 1300),
            ),
            _codex_rec(
                aaaa, "resp_aaa_2", 0, 0,
                timestamp="2026-12-02T01:00:00Z",
                model="gpt-alpha",
                usage_obj=usage(300, 100, 0, 50, 10, 350),
            ),
            _codex_rec(
                aaaa, "resp_aaa_2", 0, 0,
                timestamp="2026-12-02T01:00:00Z",
                model="gpt-alpha",
                usage_obj=usage(300, 100, 0, 50, 10, 350),
            ),
            _codex_ctx("gpt-beta", timestamp="2026-12-02T02:00:00Z"),
            _codex_rec(
                aaaa, "resp_aaa_3", 0, 0,
                timestamp="2026-12-02T02:05:00Z",
                usage_obj=usage(200, 0, 0, 100, 40, 300),
            ),
        ],
    )
    file_a2 = archived / f"rollout-2026-12-01T10-00-00-{aaaa}_seg2.jsonl.zst"
    write_codex_rollout(
        file_a2,
        [
            _codex_ctx("gpt-beta", timestamp="2026-12-02T02:06:00Z"),
            _codex_rec(
                aaaa, "resp_aaa_2", 0, 0,
                timestamp="2026-12-02T01:00:00Z",
                model="gpt-alpha",
                usage_obj=usage(300, 100, 0, 50, 10, 350),
            ),
            _codex_rec(
                aaaa, "resp_aaa_4", 0, 0,
                timestamp="2026-12-02T03:00:00Z",
                usage_obj=usage(500, 300, 0, 100, 0, 600),
            ),
        ],
        compress=True,
    )
    file_d = day1 / f"rollout-2026-12-01T09-00-00-{dddd}.jsonl"
    write_codex_rollout(
        file_d,
        [
            _codex_ctx("gpt-legacy", timestamp="2026-12-01T09:00:00Z"),
            _codex_tc(
                130,
                timestamp="2026-12-01T09:30:00Z",
                usage_obj=usage(100, 40, 0, 20, 0, 130),
            ),
        ],
    )
    file_c = day1 / f"rollout-2026-12-04T00-00-00-{cccc}.jsonl"
    write_codex_rollout(
        file_c,
        [
            _codex_meta(r"C:\work\orphan", timestamp="2026-12-04T00:00:00Z"),
            _codex_ctx("gpt-orphan", timestamp="2026-12-04T00:01:00Z"),
            _codex_rec(
                cccc, "resp_ccc_1", 0, 0,
                timestamp="2026-12-04T00:02:00Z",
                usage_obj=usage(100, 20, 0, 30, 0, 140),
            ),
        ],
    )

    db = folder / "state_5.sqlite"
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE threads (
            id TEXT PRIMARY KEY, created_at INTEGER, created_at_ms INTEGER,
            updated_at INTEGER, updated_at_ms INTEGER, model TEXT, model_provider TEXT,
            tokens_used INTEGER, cwd TEXT, thread_source TEXT, rollout_path TEXT, archived INTEGER
        );
        """
    )
    ts_a = epoch(3) * 1000
    ts_b = epoch(4) * 1000
    rows = [
        (aaaa, epoch(1), epoch(1) * 1000, epoch(3), ts_a, "gpt-thread-fallback", "openai", 999_999, r"C:\work\precision", "user", str(file_a1), 0),
        (bbbb, epoch(1), epoch(1) * 1000, epoch(4), ts_b, "gpt-db-only", "openai", 50_000, r"C:\work\db-only", "user", "missing", 0),
        (dddd, epoch(1), epoch(1) * 1000, epoch(2), epoch(2) * 1000, "gpt-db-legacy", "openai", 300, r"C:\work\legacy-app", "user", str(file_d), 0),
    ]
    con.executemany("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return db, sessions


class Fixtures:
    """在临时目录里构造各应用的最小真实结构。"""

    def __init__(self, root: Path, *, include_opencode_v2: bool = False) -> None:
        self.root = root
        self.opencode_path = self._make_opencode(root / "opencode", include_v2=include_opencode_v2)
        self.codex_path = self._make_codex(root / "codex")
        self.wb_home, self.wb_file_a, self.wb_file_b = self._make_workbuddy(root / "workbuddy")
        self.cherry_path = self._make_cherrystudio(root / "cherrystudio")
        self.trae_home = self._make_traework(root / "traework")

    # ------------------------------------------------------------- OpenCode
    def _make_opencode(self, folder: Path, *, include_v2: bool = False) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        db = folder / "opencode.db"
        con = sqlite3.connect(db)
        con.executescript(
            """
            CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT);
            CREATE TABLE session (
                id TEXT PRIMARY KEY, project_id TEXT, directory TEXT, title TEXT, model TEXT,
                cost REAL, tokens_input INTEGER, tokens_output INTEGER, tokens_cache_read INTEGER,
                tokens_cache_write INTEGER, time_created INTEGER, time_updated INTEGER
            );
            CREATE TABLE message (
                id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT
            );
            """
        )
        con.execute("INSERT INTO project VALUES (?, ?, ?)", ("p1", "/home/tester/demo-app", ""))
        con.executemany(
            "INSERT INTO session (id, project_id, directory, title, model, cost, tokens_input, tokens_output, "
            "tokens_cache_read, tokens_cache_write, time_created, time_updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("s1", "p1", "/home/tester/demo-app", "秘密标题不应被读取", json.dumps({"id": "fallback-model"}),
                 0.0, 0, 0, 0, 0, epoch(1) * 1000, epoch(1) * 1000),
                ("s2", None, "/home/tester/other", "另一个标题", json.dumps({"id": "fallback-model"}),
                 0.0, 0, 0, 0, 0, epoch(0) * 1000, epoch(0) * 1000),
            ],
        )
        msgs = [
            ("m1", "s1", epoch(1) * 1000, {
                "role": "assistant", "modelID": "deepseek-v4-flash", "providerID": "opencode", "cost": 0,
                "tokens": {"input": 1000, "output": 200, "reasoning": 50,
                           "cache": {"read": 4000, "write": 100}, "total": 5350},
            }),
            ("m2", "s1", epoch(1) * 1000, {
                "role": "assistant", "modelID": "custom-model", "providerID": "opencode",
                "tokens": {"input": 100000, "output": 100000, "reasoning": 0,
                           "cache": {"read": 100000, "write": 100000}, "total": 400000},
            }),
            ("m3", "s1", epoch(1) * 1000, {
                "role": "user", "modelID": "ignored-user", "tokens": {"input": 1, "output": 1, "total": 2},
            }),
            ("m4", "s1", epoch(1) * 1000, {
                "role": "assistant", "modelID": "deepseek-v4-flash",
                "tokens": {"input": 0, "output": 0, "cache": {"read": 0, "write": 0}, "total": 0},
            }),
            ("m5", "s2", epoch(0) * 1000, {
                "role": "assistant",
                "tokens": {"input": 1000, "output": 100, "reasoning": 0,
                           "cache": {"read": 0, "write": 0}, "total": 1500},
            }),
            ("m6", "s1", epoch(10) * 1000, {
                "role": "assistant", "modelID": "deepseek-v4.1-flash", "providerID": "opencode",
                "tokens": {"input": 1000, "output": 100000, "reasoning": 0,
                           "cache": {"read": 100000, "write": 0}, "total": 201000},
            }),
        ]
        con.executemany(
            "INSERT INTO message (id, session_id, time_created, time_updated, data) VALUES (?,?,?,?,?)",
            [(mid, sid, ts, ts, json.dumps(data, ensure_ascii=False)) for mid, sid, ts, data in msgs],
        )
        if include_v2:
            con.executescript(
                """
                CREATE TABLE session_v2 (
                    id TEXT PRIMARY KEY, project_id TEXT, directory TEXT, title TEXT, model TEXT,
                    cost REAL, tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER,
                    tokens_cache_read INTEGER, tokens_cache_write INTEGER, time_created INTEGER, time_updated INTEGER
                );
                CREATE TABLE session_message (
                    id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER,
                    time_created INTEGER, time_updated INTEGER, data TEXT
                );
                """
            )
            con.executemany(
                "INSERT INTO session_v2 (id, project_id, directory, title, model, cost, tokens_input, "
                "tokens_output, tokens_reasoning, tokens_cache_read, tokens_cache_write, time_created, "
                "time_updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    ("s1", "p1", "/home/tester/demo-app", "秘密标题不应被读取",
                     json.dumps({"id": "fallback-model-v2", "providerID": "v2-provider"}),
                     0.0, 0, 0, 0, 0, 0, epoch(1) * 1000, epoch(1) * 1000),
                    ("s3", "p1", "/home/tester/v2-app", "新版会话标题也不读取",
                     json.dumps({"id": "session-v2-model", "providerID": "session-prov"}),
                     0.0, 0, 0, 0, 0, 0, epoch(3) * 1000, epoch(3) * 1000),
                ],
            )
            v2_msgs = [
                # 与旧表同 ID：旧表已入账，必须忽略，避免双表重叠导致重复计数。
                ("m1", "s1", "assistant", 0, epoch(1) * 1000, {
                    "model": {"id": "should-not-win", "providerID": "ignored"},
                    "tokens": {"input": 9999, "output": 1, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                }),
                # 旧表同 ID 是零用量，但 v2 有真实用量：应由 v2 补上，且旧表跳过数保持 1。
                ("m4", "s1", "assistant", 1, epoch(1) * 1000, {
                    "model": {"id": "v2-m4-model", "providerID": "v2-m4-provider"},
                    "tokens": {"input": 2, "output": 1, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                    "cost": 0,
                }),
                # 新版表独有会话：嵌套 model/provider、无 total 字段（组件求和）。
                ("v2a1", "s3", "assistant", 2, epoch(3) * 1000, {
                    "model": {"id": "v2-model-a", "providerID": "v2-provider-a", "variant": "max"},
                    "tokens": {"input": 100, "output": 20, "reasoning": 5,
                               "cache": {"read": 30, "write": 10}},
                    "cost": 0.5,
                }),
                # 缺少 model 时回退 session_v2.model / provider。
                ("v2a2", "s3", "assistant", 3, epoch(3) * 1000, {
                    "tokens": {"input": 5, "output": 1, "reasoning": 0,
                               "cache": {"read": 0, "write": 0}},
                }),
                # 压缩摘要也可能产生真实 Token，应计入。
                ("v2c1", "s3", "compaction", 4, epoch(3) * 1000, {
                    "model": {"id": "v2-compact", "providerID": "compact-prov"},
                    "tokens": {"input": 40, "output": 10, "reasoning": 2,
                               "cache": {"read": 8, "write": 0}},
                    "cost": 0.1,
                }),
                # 零用量与无 tokens 的 assistant 计入 skipped，但不产生事件。
                ("v2a3", "s3", "assistant", 5, epoch(3) * 1000, {
                    "tokens": {"input": 0, "output": 0, "reasoning": 0,
                               "cache": {"read": 0, "write": 0}},
                }),
                ("v2a4", "s3", "assistant", 6, epoch(3) * 1000, {
                    "finish": "error", "error": {"type": "provider.free-limit"},
                }),
                # 非 assistant/compaction 或不带 tokens 的摘要不读取。
                ("v2u1", "s3", "user", 7, epoch(3) * 1000, {
                    "tokens": {"input": 777, "output": 777},
                }),
                ("v2c2", "s3", "compaction", 8, epoch(3) * 1000, {
                    "status": "completed", "summary": "summary text without usage",
                }),
            ]
            con.executemany(
                "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) "
                "VALUES (?,?,?,?,?,?,?)",
                [
                    (mid, sid, kind, seq, ts, ts, json.dumps(data, ensure_ascii=False))
                    for mid, sid, kind, seq, ts, data in v2_msgs
                ],
            )
        con.commit()
        con.close()
        return db

    # ---------------------------------------------------------------- Codex
    def _make_codex(self, folder: Path) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        db = folder / "state_5.sqlite"
        con = sqlite3.connect(db)
        con.executescript(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY, created_at INTEGER, updated_at INTEGER, model TEXT,
                model_provider TEXT, tokens_used INTEGER, cwd TEXT, thread_source TEXT,
                rollout_path TEXT, archived INTEGER
            );
            """
        )
        rows = [
            ("t1", epoch(2) - 600, epoch(2), "gpt-6.2-sol", "openai", 1_000_000, r"C:\work\demo-app", "user", "r1", 0),
            ("t2", epoch(2) - 100, epoch(2), "gpt-6.2-sol", "openai", 0, r"C:\work\demo-app", "user", "r2", 0),
            ("t3", epoch(40) - 300, epoch(40), "custom-codex", "openai", 250_000, "/home/tester/codex-app", "guardian_review", "r3", 0),
            ("t4", epoch(3) - 300, epoch(3), "gpt-6.2-sol", "openai", 50_000, r"C:\work\sub", "subagent", "r4", 0),
        ]
        con.executemany("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        con.commit()
        con.close()
        return db

    # ------------------------------------------------------- Cherry Studio
    def _make_cherrystudio(self, folder: Path) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        db = folder / "cherrystudio.sqlite"
        con = sqlite3.connect(db)
        con.executescript(
            """
            CREATE TABLE ai_usage_record (
                id TEXT PRIMARY KEY, request_id TEXT, record_kind TEXT, request_count INTEGER,
                message_kind TEXT, message_id TEXT, provider_id TEXT, provider_name TEXT,
                model_id TEXT, model_name TEXT, source_type TEXT, source_id TEXT, source_name TEXT,
                input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER,
                reasoning_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER,
                cost REAL, cost_currency TEXT, cost_source TEXT, created_at INTEGER,
                api_key_id TEXT, api_key_label TEXT, api_key_masked TEXT, pricing_snapshot TEXT
            );
            """
        )
        rows = [
            # id, request_id, kind, count, msg_kind, msg_id, prov_id, prov_name, model_id, model_name,
            # src_type, src_id, src_name, in, out, total, reasoning, cr, cw, cost, cur, cost_source, ts,
            # api_key_id, api_key_label, api_key_masked, pricing_snapshot
            ("c1", "r1", "invocation", 1, "agent-session", "m1", "p1", "Anthropic", "claude-opus-5.5", "Claude Opus",
             "agent", "sd1", "projA", 1000, 200, 1200, 50, 600, 100, 1.5, "USD", "computed", epoch(1, millis=True),
             "ak1", "sk-secret-label", "sk-***", '{"secret":"must-not-leak"}'),
            ("c2", "r2", "invocation", 1, "chat", "msg2", "p2", "Tencent", "deepseek-v4-flash", "DeepSeek",
             "chat", None, None, 50, 20, 70, 999, 999, 0, None, None, None, epoch(1, 1, millis=True),
             "ak2", "sk-other", "sk-***", '{"secret":"must-not-leak"}'),
            ("c3", "r3", "invocation", 1, None, None, "p3", "LocalCNY", "cny-model", "CNY Model",
             "agent", "sd3", "proj CNY", 100, 20, 120, 0, 0, 0, 6.0, "CNY", "computed", epoch(2, millis=True),
             "ak3", "sk-cny", "sk-***", None),
            ("c4", "r4", "legacy-aggregate", 7, None, None, "p4", "Legacy", "agg-model", "Agg",
             "agent", None, None, 100, 20, 120, 0, 0, 0, None, None, None, epoch(20, millis=True),
             None, None, None, None),
            ("c5", "r5", "invocation", 1, None, None, "p5", "Qwen", "qwen4", "Qwen4",
             "agent", None, None, None, None, None, None, None, None, None, None, None, epoch(3, millis=True),
             None, None, None, None),
        ]
        con.executemany(
            "INSERT INTO ai_usage_record VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        con.commit()
        con.close()
        return db

    # ------------------------------------------------------------ TraeWork
    def _make_traework(self, home: Path) -> Path:
        folder = home / "ModularData" / "ai-agent"
        folder.mkdir(parents=True, exist_ok=True)
        db = folder / "database.db"
        db.write_bytes(b"\x68\x86\x0b\x78\x81\x6c\xd8\x8b" + b"not-a-plain-sqlite-db" * 8)
        return db

    # ------------------------------------------------------------ WorkBuddy
    def _make_workbuddy(self, home: Path):
        proj_a = home / "projects" / "projA"
        proj_b = home / "projects" / "projB"
        proj_a.mkdir(parents=True, exist_ok=True)
        proj_b.mkdir(parents=True, exist_ok=True)
        file_a = proj_a / "s1.jsonl"
        file_b = proj_b / "session_two.jsonl"

        def line(payload):
            return json.dumps(payload, ensure_ascii=False)

        lines_a = [
            # m1 的较小重复记录先出现，稍后的较大记录应覆盖它。
            line({
                "type": "assistant", "sessionId": "s1", "timestamp": epoch(1), "cwd": "/work/buddy-demo",
                "providerData": {"messageId": "m1", "model": "deepseek-v4.1-flash",
                                 "rawUsage": {"cache_creation_input_tokens": 50}},
                "message": {"role": "assistant", "usage": {"input_tokens": 1000, "output_tokens": 200,
                                                           "total_tokens": 1200, "cache_read_input_tokens": 600}},
            }),
            line({
                "type": "assistant", "sessionId": "s1", "timestamp": epoch(1), "cwd": "/work/buddy-demo",
                "providerData": {"messageId": "m1", "model": "deepseek-v4.1-flash",
                                 "rawUsage": {"cache_creation_input_tokens": 100, "completion_thinking_tokens": 50, "credit": 123}},
                "message": {"role": "assistant", "usage": {"input_tokens": 1400, "output_tokens": 250,
                                                           "total_tokens": 1650, "cache_read_input_tokens": 800}},
            }),
            line({
                "type": "function_call", "sessionId": "s1", "timestamp": epoch(1), "cwd": "/work/buddy-demo",
                "providerData": {"messageId": "m2", "model": "deepseek-v4-flash",
                                 "rawUsage": {"completion_thinking_tokens": 20}},
                "message": {"role": "assistant", "usage": {"input_tokens": 1000, "output_tokens": 100,
                                                           "total_tokens": 1100, "cache_read_input_tokens": 1200}},
            }),
            line({"type": "system", "message": {"role": "system", "content": "没有 usage"}}),
            '{"message": {"usage": ',
        ]
        file_a.write_text("\n".join(lines_a) + "\n", encoding="utf-8")

        lines_b = [
            line({
                "type": "assistant", "sessionId": "s2", "timestamp": epoch(20),
                "providerData": {"messageId": "m1", "rawUsage": {}},
                "message": {"role": "assistant", "usage": {"input_tokens": 500, "output_tokens": 50,
                                                           "total_tokens": 550, "cache_read_input_tokens": 0}},
            }),
        ]
        file_b.write_text("\n".join(lines_b) + "\n", encoding="utf-8")

        db = home / "workbuddy.db"
        con = sqlite3.connect(db)
        con.executescript(
            """
            CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, title TEXT, created_at INTEGER, updated_at INTEGER, model TEXT);
            """
        )
        con.executemany(
            "INSERT INTO sessions VALUES (?,?,?,?,?,?)",
            [
                ("s1", "/work/other", "标题不读取", epoch(1), epoch(1), "hy4-preview"),
                ("s2", "/work/fallback-project", "另一个标题", epoch(20), epoch(20), "hy4-preview"),
            ],
        )
        con.commit()
        con.close()
        return home, file_a, file_b


class AdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="token-ledger-adapters-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_opencode_parsing_and_readonly(self) -> None:
        fixtures = Fixtures(self.root)
        before = sha256(fixtures.opencode_path)
        result = OpenCodeAdapter(fixtures.opencode_path).scan()
        self.assertEqual(result.status, "ok")
        self.assertEqual(before, sha256(fixtures.opencode_path))
        self.assertEqual(len(result.events), 4)
        self.assertEqual(result.skipped, 1)
        self.assertEqual(sum(e.total_tokens for e in result.events), 607_850)
        by_key = {e.event_key: e for e in result.events}

        m1 = by_key["opencode:m1"]
        self.assertEqual(m1.project, "demo-app")
        self.assertEqual(m1.model, "deepseek-v4-flash")
        self.assertEqual((m1.input_tokens, m1.cache_read_tokens, m1.cache_write_tokens, m1.output_tokens),
                         (1000, 4000, 100, 250))
        self.assertEqual((m1.reasoning_tokens, m1.unknown_tokens, m1.total_tokens, m1.calls),
                         (50, 0, 5350, 1))
        self.assertEqual(m1.native_cost, 0.0)
        self.assertEqual(m1.measurement, "exact")

        m5 = by_key["opencode:m5"]
        self.assertEqual(m5.model, "fallback-model")  # 来自 session.model 回退
        self.assertEqual(m5.project, "other")
        self.assertEqual(m5.ts, epoch(0))
        self.assertEqual((m5.unknown_tokens, m5.total_tokens), (400, 1500))
        self.assertEqual(m5.input_tokens + m5.cache_read_tokens + m5.cache_write_tokens + m5.output_tokens + m5.unknown_tokens, 1500)
        self.assertEqual(m5.native_cost, None)

    def test_opencode_v2_union_dedupe_and_fallback(self) -> None:
        fixtures = Fixtures(self.root, include_opencode_v2=True)
        before = sha256(fixtures.opencode_path)
        result = OpenCodeAdapter(fixtures.opencode_path).scan()
        self.assertEqual(result.status, "ok")
        self.assertEqual(before, sha256(fixtures.opencode_path))
        self.assertEqual(len(result.events), 8)
        self.assertEqual(result.skipped, 3)
        self.assertEqual(sum(e.total_tokens for e in result.events), 608_084)
        self.assertEqual(result.extra, {"skipped_records": 3})
        self.assertIn("含 1 条压缩摘要调用", result.detail)
        by_key = {e.event_key: e for e in result.events}

        # 双表同 ID：仍只保留旧表一条（5350），不能采用 v2 的 9999 或重复累加。
        self.assertEqual(by_key["opencode:m1"].total_tokens, 5350)
        # 旧表零用量同 ID 在 v2 有真实用量时由 v2 补上。
        m4 = by_key["opencode:m4"]
        self.assertEqual((m4.total_tokens, m4.model, m4.provider), (3, "v2-m4-model", "v2-m4-provider"))
        self.assertEqual(m4.detail, "assistant_message")

        v2a1 = by_key["opencode:v2a1"]
        self.assertEqual(v2a1.project, "demo-app")
        self.assertEqual((v2a1.model, v2a1.provider), ("v2-model-a", "v2-provider-a"))
        self.assertEqual(v2a1.ts, epoch(3))
        self.assertEqual(
            (v2a1.input_tokens, v2a1.cache_read_tokens, v2a1.cache_write_tokens,
             v2a1.output_tokens, v2a1.reasoning_tokens, v2a1.unknown_tokens, v2a1.total_tokens),
            (100, 30, 10, 25, 5, 0, 165),
        )
        self.assertAlmostEqual(v2a1.native_cost, 0.5)

        v2a2 = by_key["opencode:v2a2"]
        self.assertEqual((v2a2.model, v2a2.provider, v2a2.total_tokens), ("session-v2-model", "session-prov", 6))

        v2c1 = by_key["opencode:v2c1"]
        self.assertEqual(v2c1.detail, "compaction_message")
        self.assertEqual((v2c1.model, v2c1.provider, v2c1.total_tokens), ("v2-compact", "compact-prov", 60))
        self.assertNotIn("opencode:v2a3", by_key)
        self.assertNotIn("opencode:v2a4", by_key)
        self.assertNotIn("opencode:v2u1", by_key)
        self.assertNotIn("opencode:v2c2", by_key)

    def test_codex_thread_aggregate(self) -> None:
        fixtures = Fixtures(self.root)
        before = sha256(fixtures.codex_path)
        result = CodexAdapter(fixtures.codex_path).scan()
        self.assertEqual(result.status, "ok")
        self.assertEqual(before, sha256(fixtures.codex_path))
        self.assertEqual(len(result.events), 3)
        self.assertEqual(result.skipped, 1)
        self.assertEqual(result.extra["threads_total"], 4)
        self.assertEqual(result.extra["threads_with_usage"], 3)
        self.assertEqual(result.extra["auto_threads"], 2)
        self.assertEqual(sum(e.total_tokens for e in result.events), 1_300_000)
        for ev in result.events:
            self.assertEqual(ev.measurement, "aggregate")
            self.assertEqual(ev.unknown_tokens, ev.total_tokens)
            self.assertEqual(ev.calls, 0)
            self.assertEqual(ev.input_tokens, 0)
            self.assertIsNone(ev.native_cost)
        by_key = {e.event_key: e for e in result.events}
        self.assertEqual(by_key["codex:t1"].ts, epoch(2))
        self.assertEqual(by_key["codex:t1"].project, "demo-app")
        self.assertEqual(by_key["codex:t3"].project, "codex-app")
        self.assertEqual(by_key["codex:t3"].model, "custom-codex")
        self.assertIsNone(result.extra["plan_type"])
        self.assertFalse(result.extra["cost_is_official_bill"])

    def test_codex_plan_type_tail_readonly(self) -> None:
        fixtures = Fixtures(self.root)
        before = sha256(fixtures.codex_path)
        sessions = fixtures.codex_path.parent / "sessions" / "2026" / "12" / "10"
        sessions.mkdir(parents=True)
        rollout = sessions / "rollout-test.jsonl"
        rollout.write_text(
            '{"type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage":{"total_tokens":10}},'
            '"rate_limits":{"plan_type":"plus","credits":{"has_credits":false}}}}\n',
            encoding="utf-8",
        )
        rollout_before = sha256(rollout)
        result = CodexAdapter(fixtures.codex_path).scan()
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.extra["plan_type"], "plus")
        self.assertEqual(result.extra["plan_label"], "ChatGPT Plus")
        self.assertEqual(result.extra["billing_mode"], "subscription")
        self.assertFalse(result.extra["cost_is_official_bill"])
        self.assertIn("ChatGPT Plus", result.detail)
        self.assertEqual(before, sha256(fixtures.codex_path))
        self.assertEqual(rollout_before, sha256(rollout))

    def test_codex_rollout_dedupe_fork_segments_and_cache(self) -> None:
        db, sessions = make_codex_rollout_fixture(self.root / "codex-rollout")
        cache = self.root / "cache" / "codex_rollout_index.json"
        adapter = CodexAdapter(db, sessions_dir=sessions)
        fork_file = sessions / "2026" / "12" / "rollout-2026-12-01T00-00-00-11111111-1111-7111-8111-111111111111.jsonl"
        fork_hash = sha256(fork_file)

        first = adapter.scan({"cache_path": str(cache)})
        self.assertEqual(first.status, "ok")
        self.assertEqual(sha256(fork_file), fork_hash)
        self.assertEqual(len(first.events), 4)
        self.assertEqual(first.skipped, 0)
        self.assertEqual(first.extra["threads_total"], 3)
        self.assertEqual(first.extra["threads_with_usage"], 3)
        self.assertEqual(first.extra["rollout_threads"], 3)
        self.assertEqual(first.extra["rollout_files"], 4)
        self.assertEqual(first.extra["rollout_files_parsed"], 4)
        self.assertEqual(first.extra["rollout_files_cached"], 0)
        self.assertEqual(first.extra["rollout_compressed_files"], 2)
        self.assertEqual(first.extra["rollout_calls"], 5)
        self.assertEqual(first.extra["rollout_no_record_files"], 1)
        self.assertEqual(first.extra["rollout_parse_errors"], 0)
        self.assertEqual(first.extra["threads_recalibrated"], 3)
        self.assertEqual(first.extra["db_tokens_sum"], 5_000_100)
        self.assertEqual(first.extra["rollout_tokens_sum"], 1_570)
        self.assertEqual(first.extra["tokens_added_vs_db"], 470)
        self.assertEqual(first.extra["tokens_removed_vs_db"], 4_999_000)
        by_key = {e.event_key: e for e in first.events}
        self.assertEqual(by_key["codex:11111111-1111-7111-8111-111111111111:2026-12-01:gpt-fork"].total_tokens, 1_000)
        self.assertEqual(by_key["codex:22222222-2222-7222-8222-222222222222:2026-12-01:gpt-seg"].total_tokens, 200)
        self.assertEqual(by_key["codex:22222222-2222-7222-8222-222222222222:2026-12-01:gpt-seg:legacy"].total_tokens, 300)
        self.assertEqual(by_key["codex:33333333-3333-7333-8333-333333333333:2026-12-01:gpt-zero"].total_tokens, 70)
        self.assertTrue(all(e.detail in ("thread+rollout", "rollout_legacy_token_count") for e in first.events))
        self.assertEqual(sum(e.total_tokens for e in first.events), 1_570)
        self.assertEqual(first.extra["rollout_calls"], 5)
        self.assertEqual(first.extra["rollout_duplicate_records"], 0)
        self.assertEqual(first.extra["exact_events"], 3)
        self.assertEqual(first.extra["legacy_events"], 1)
        self.assertTrue(cache.exists())

        # 无文件变化：全部命中本地派生索引，不再解压 zst；结果一致。
        second = adapter.scan({"cache_path": str(cache)})
        self.assertEqual(second.extra["rollout_files_cached"], 4)
        self.assertEqual(second.extra["rollout_files_parsed"], 0)
        self.assertEqual(sum(e.total_tokens for e in second.events), 1_570)

        # 追加新调用：只重算变更的 1 个文件。
        with (sessions / "2026" / "12" / "rollout-2026-12-03T00-00-00-33333333-3333-7333-8333-333333333333.jsonl").open(
            "a", encoding="utf-8"
        ) as fh:
            fh.write(json.dumps(_codex_rec("33333333-3333-7333-8333-333333333333", "resp_zero_2", 30, 100)) + "\n")
        third = adapter.scan({"cache_path": str(cache)})
        self.assertEqual(third.extra["rollout_files_parsed"], 1)
        self.assertEqual(third.extra["rollout_files_cached"], 3)
        by_key3 = {e.event_key: e for e in third.events}
        zero_key = "codex:33333333-3333-7333-8333-333333333333:2026-12-01:gpt-zero"
        self.assertEqual(by_key3[zero_key].total_tokens, 100)
        self.assertEqual(by_key3[zero_key].calls, 2)
        self.assertEqual(sum(e.total_tokens for e in third.events), 1_600)

    def test_codex_precision_breakdown_dedupe_orphan_and_privacy(self) -> None:
        db, sessions = make_codex_precision_fixture(self.root / "codex-precision")
        cache = self.root / "cache-precision" / "codex_rollout_index.json"
        sources = sorted(sessions.rglob("*")) + sorted((sessions.parent / "archived_sessions").rglob("*")) + [db]
        source_files = [p for p in sources if p.is_file()]
        hashes_before = {str(p): sha256(p) for p in source_files}

        adapter = CodexAdapter(db, sessions_dir=sessions)
        result = adapter.scan({"cache_path": str(cache)})
        self.assertEqual(result.status, "ok")
        self.assertEqual({str(p): sha256(p) for p in source_files}, hashes_before)
        self.assertEqual(len(result.events), 6)
        self.assertEqual(result.extra["threads_total"], 3)
        self.assertEqual(result.extra["threads_with_usage"], 3)
        self.assertEqual(result.extra["rollout_threads"], 2)
        self.assertEqual(result.extra["rollout_files"], 4)
        self.assertEqual(result.extra["rollout_calls"], 5)
        self.assertEqual(result.extra["rollout_duplicate_records"], 1)
        self.assertEqual(result.extra["exact_events"], 4)
        self.assertEqual(result.extra["legacy_events"], 1)
        self.assertEqual(result.extra["orphan_rollout_threads"], 1)
        self.assertEqual(result.extra["orphan_rollout_tokens"], 140)
        self.assertEqual(result.extra["rollout_tokens_sum"], 2_680)
        self.assertEqual(result.extra["db_tokens_sum"], 1_050_299)
        self.assertEqual(result.extra["tokens_removed_vs_db"], 997_619)
        self.assertEqual(result.extra["threads_recalibrated"], 2)

        by_key = {e.event_key: e for e in result.events}
        self.assertEqual(
            set(by_key),
            {
                "codex:aaaaaaaa-aaaa-7aaa-8aaa-aaaaaaaaaaaa:2026-12-01:gpt-alpha",
                "codex:aaaaaaaa-aaaa-7aaa-8aaa-aaaaaaaaaaaa:2026-12-02:gpt-alpha",
                "codex:aaaaaaaa-aaaa-7aaa-8aaa-aaaaaaaaaaaa:2026-12-02:gpt-beta",
                "codex:bbbbbbbb-bbbb-7bbb-8bbb-bbbbbbbbbbbb",
                "codex:dddddddd-dddd-7ddd-8ddd-dddddddddddd:2026-12-01:gpt-legacy:legacy",
                "codex:cccccccc-cccc-7ccc-8ccc-cccccccccccc:2026-12-04:gpt-orphan",
            },
        )
        first = by_key["codex:aaaaaaaa-aaaa-7aaa-8aaa-aaaaaaaaaaaa:2026-12-01:gpt-alpha"]
        self.assertEqual(
            (first.input_tokens, first.cache_read_tokens, first.cache_write_tokens, first.output_tokens,
             first.reasoning_tokens, first.total_tokens, first.unknown_tokens, first.calls),
            (400, 600, 50, 200, 80, 1_300, 50, 1),
        )
        self.assertEqual(first.measurement, "exact")
        self.assertEqual(first.detail, "thread+rollout")
        self.assertEqual(first.project, "precision")
        self.assertEqual(first.model, "gpt-alpha")

        second = by_key["codex:aaaaaaaa-aaaa-7aaa-8aaa-aaaaaaaaaaaa:2026-12-02:gpt-alpha"]
        self.assertEqual(
            (second.input_tokens, second.cache_read_tokens, second.output_tokens, second.total_tokens,
             second.unknown_tokens, second.calls),
            (200, 100, 50, 350, 0, 1),
        )
        beta = by_key["codex:aaaaaaaa-aaaa-7aaa-8aaa-aaaaaaaaaaaa:2026-12-02:gpt-beta"]
        self.assertEqual(
            (beta.input_tokens, beta.cache_read_tokens, beta.output_tokens, beta.reasoning_tokens,
             beta.total_tokens, beta.unknown_tokens, beta.calls),
            (400, 300, 200, 40, 900, 0, 2),
        )
        fallback = by_key["codex:bbbbbbbb-bbbb-7bbb-8bbb-bbbbbbbbbbbb"]
        self.assertEqual((fallback.measurement, fallback.detail, fallback.total_tokens, fallback.unknown_tokens),
                         ("aggregate", "thread", 50_000, 50_000))
        legacy = by_key["codex:dddddddd-dddd-7ddd-8ddd-dddddddddddd:2026-12-01:gpt-legacy:legacy"]
        self.assertEqual(
            (legacy.measurement, legacy.detail, legacy.input_tokens, legacy.cache_read_tokens,
             legacy.output_tokens, legacy.total_tokens, legacy.unknown_tokens, legacy.calls),
            ("aggregate", "rollout_legacy_token_count", 60, 40, 20, 130, 10, 0),
        )
        orphan = by_key["codex:cccccccc-cccc-7ccc-8ccc-cccccccccccc:2026-12-04:gpt-orphan"]
        self.assertEqual(
            (orphan.measurement, orphan.detail, orphan.project, orphan.model, orphan.input_tokens,
             orphan.cache_read_tokens, orphan.output_tokens, orphan.total_tokens, orphan.unknown_tokens, orphan.calls),
            ("exact", "orphan_rollout", "orphan", "gpt-orphan", 80, 20, 30, 140, 10, 1),
        )
        self.assertEqual(sum(e.total_tokens for e in result.events), 52_820)

        # 缓存 v2 只保留 response 哈希与数值摘要，不含 response_id 原文、提示词或完整 cwd 路径。
        cache_text = cache.read_text(encoding="utf-8")
        self.assertNotIn("resp_aaa", cache_text)
        self.assertNotIn("SECRET_PROMPT_BAIT", cache_text)
        self.assertNotIn(r"C:\work\precision", cache_text)
        cache_obj = json.loads(cache_text)
        self.assertEqual(cache_obj["version"], 2)

        # 旧版缓存（version=1/未知）必须整份失效并重建。
        cache.write_text(json.dumps({"version": 1, "files": {"x": {"tid": "bad"}}}), encoding="utf-8")
        rebuilt = adapter.scan({"cache_path": str(cache)})
        self.assertEqual(rebuilt.extra["rollout_files_parsed"], 4)
        self.assertEqual(rebuilt.extra["rollout_files_cached"], 0)
        self.assertEqual(sum(e.total_tokens for e in rebuilt.events), 52_820)
        self.assertEqual(json.loads(cache.read_text(encoding="utf-8"))["version"], 2)

        # 热扫描全部命中缓存，结果逐项一致。
        warm = adapter.scan({"cache_path": str(cache)})
        self.assertEqual(warm.extra["rollout_files_cached"], 4)
        self.assertEqual(warm.extra["rollout_files_parsed"], 0)
        self.assertEqual(
            {(e.event_key, e.input_tokens, e.cache_read_tokens, e.cache_write_tokens, e.output_tokens,
              e.reasoning_tokens, e.total_tokens, e.unknown_tokens, e.calls, e.measurement, e.model, e.ts)
             for e in warm.events},
            {(e.event_key, e.input_tokens, e.cache_read_tokens, e.cache_write_tokens, e.output_tokens,
              e.reasoning_tokens, e.total_tokens, e.unknown_tokens, e.calls, e.measurement, e.model, e.ts)
             for e in result.events},
        )

    def test_codex_refresh_replaces_stale_fork_total(self) -> None:
        db, sessions = make_codex_rollout_fixture(self.root / "codex-refresh")
        data_dir = self.root / "codex-refresh" / "data"
        service = TokenService(data_dir, adapters=[CodexAdapter(db, sessions_dir=sessions)])
        first = service.refresh()
        codex = next(a for a in first["apps"] if a["app"] == "codex")
        self.assertEqual((codex["records"], codex["total_tokens"]), (4, 1_570))

        # 模拟旧版缓存遗留的 fork 线程汇总行被线程表继承基线放大到 5,000,000。
        # 新版本按 (线程, 日期, 模型) 原子替换，旧行必须被清除，fork 线程只保留真实 1,000。
        stale_key = "codex:11111111-1111-7111-8111-111111111111"
        con = sqlite3.connect(data_dir / "usage.db")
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

        service2 = TokenService(data_dir, adapters=[CodexAdapter(db, sessions_dir=sessions)])
        second = service2.refresh()
        codex2 = next(a for a in second["apps"] if a["app"] == "codex")
        self.assertEqual((codex2["records"], codex2["total_tokens"]), (4, 1_570))
        events = service2.store.get_events(app="codex")
        self.assertNotIn(stale_key, {e["event_key"] for e in events})
        fork_events = [e for e in events if e["session_id"] == "11111111-1111-7111-8111-111111111111"]
        self.assertEqual(sum(e["total_tokens"] for e in fork_events), 1_000)
        self.assertEqual(service2.get_overview("all", "all")["summary"]["total_tokens"], 1_570)

    def test_workbuddy_dedupe_breakdown_incremental(self) -> None:
        fixtures = Fixtures(self.root)
        before_a, before_b = sha256(fixtures.wb_file_a), sha256(fixtures.wb_file_b)
        adapter = WorkBuddyAdapter(home_dir=fixtures.wb_home)
        first = adapter.scan()
        self.assertEqual(first.status, "ok")
        self.assertEqual(before_a, sha256(fixtures.wb_file_a))
        self.assertEqual(before_b, sha256(fixtures.wb_file_b))
        self.assertEqual(len(first.events), 3)
        self.assertEqual(first.extra["duplicates_merged"], 1)
        self.assertEqual(first.extra["error_lines"], 1)
        self.assertEqual(first.extra["files_changed"], 2)
        self.assertEqual(len(first.changed_files), 2)
        self.assertEqual(sum(e.total_tokens for e in first.events), 3300)
        by_key = {e.event_key: e for e in first.events}

        m1 = by_key["workbuddy:s1:m1"]
        self.assertEqual(m1.total_tokens, 1650)  # 取较大重复值
        self.assertEqual((m1.input_tokens, m1.cache_read_tokens, m1.cache_write_tokens, m1.output_tokens),
                         (500, 800, 100, 250))
        self.assertEqual((m1.reasoning_tokens, m1.unknown_tokens, m1.project), (50, 0, "buddy-demo"))
        self.assertEqual(m1.model, "deepseek-v4.1-flash")

        m2 = by_key["workbuddy:s1:m2"]
        self.assertEqual(m2.cache_read_tokens, 1000)  # cache_read > input 时被截断
        self.assertEqual((m2.input_tokens, m2.cache_write_tokens, m2.output_tokens), (0, 0, 100))
        self.assertEqual((m2.reasoning_tokens, m2.total_tokens), (20, 1100))

        s2 = by_key["workbuddy:s2:m1"]
        self.assertEqual(s2.model, "hy4-preview")  # 回退到 sessions.model
        self.assertEqual(s2.project, "fallback-project")
        self.assertEqual(s2.total_tokens, 550)

        # 未变化时使用缓存上下文，不重复解析文件。
        cache = {item["path"]: [item["mtime_ns"], item["size"]] for item in first.changed_files}
        second = adapter.scan({"files": cache})
        self.assertEqual(second.changed_files, [])
        self.assertEqual(second.events, [])
        self.assertEqual(second.extra["files_cached"], 2)

        # 只追加一条记录后，只应重扫变化的文件。
        extra = {
            "type": "assistant", "sessionId": "s1", "timestamp": epoch(0), "cwd": "/work/buddy-demo",
            "providerData": {"messageId": "m3", "model": "deepseek-v4-flash", "rawUsage": {}},
            "message": {"role": "assistant", "usage": {"input_tokens": 2000, "output_tokens": 100,
                                                       "total_tokens": 2100, "cache_read_input_tokens": 0}},
        }
        with fixtures.wb_file_a.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(extra, ensure_ascii=False) + "\n")
        # 只要有一个文件变化，就全量重扫当前所有文件，由服务层原子替换，避免旧键残留。
        third = adapter.scan({"files": cache})
        self.assertEqual(len(third.changed_files), 2)
        self.assertEqual(Path(third.changed_files[0]["path"]), fixtures.wb_file_a.resolve())
        self.assertEqual(third.extra["full_scan"], True)
        self.assertEqual(len(third.events), 4)
        self.assertEqual(sorted(e.total_tokens for e in third.events), [550, 1100, 1650, 2100])
        self.assertEqual({e.event_key: e.total_tokens for e in third.events}["workbuddy:s1:m3"], 2100)

        # 文件里的 sessionId 被改写后，新键出现、旧键消失；适配器应返回全量最新键集合。
        raw_a = fixtures.wb_file_a.read_text(encoding="utf-8").replace('"sessionId": "s1"', '"sessionId": "s9"')
        fixtures.wb_file_a.write_text(raw_a, encoding="utf-8")
        cache2 = {item["path"]: [item["mtime_ns"], item["size"]] for item in third.changed_files}
        fourth = adapter.scan({"files": cache2})
        keys4 = {e.event_key for e in fourth.events}
        self.assertIn("workbuddy:s9:m3", keys4)
        self.assertNotIn("workbuddy:s1:m3", keys4)
        self.assertEqual(len(fourth.events), 4)

    def test_missing_sources_are_reported_without_writing(self) -> None:
        missing = self.root / "does-not-exist"
        self.assertEqual(OpenCodeAdapter(missing / "opencode.db").scan().status, "not_found")
        self.assertEqual(CodexAdapter(missing / "state_5.sqlite").scan().status, "not_found")
        self.assertEqual(WorkBuddyAdapter(home_dir=missing).scan().status, "not_found")
        self.assertEqual(CherryStudioAdapter(missing / "cherrystudio.sqlite").scan().status, "not_found")
        self.assertEqual(TraeWorkAdapter(missing / "database.db").scan().status, "not_found")
        self.assertFalse(missing.exists())

    def test_cherrystudio_parsing_whitelist_and_readonly(self) -> None:
        fixtures = Fixtures(self.root)
        before = sha256(fixtures.cherry_path)
        result = CherryStudioAdapter(fixtures.cherry_path).scan()
        self.assertEqual(result.status, "ok")
        self.assertEqual(before, sha256(fixtures.cherry_path))
        self.assertEqual(len(result.events), 4)
        self.assertEqual(result.skipped, 1)
        self.assertEqual(sum(e.total_tokens for e in result.events), 1510)
        by_key = {e.event_key: e for e in result.events}

        c1 = by_key["cherrystudio:c1"]
        self.assertEqual(c1.project, "projA")
        self.assertEqual(c1.session_id, "sd1")
        self.assertEqual(c1.provider, "Anthropic")
        self.assertEqual((c1.input_tokens, c1.cache_read_tokens, c1.cache_write_tokens, c1.output_tokens),
                         (300, 600, 100, 200))
        self.assertEqual((c1.reasoning_tokens, c1.total_tokens, c1.calls), (50, 1200, 1))
        self.assertEqual((c1.native_cost, c1.native_cost_currency), (1.5, "USD"))
        self.assertEqual(c1.detail, "invocation:agent-session")

        c2 = by_key["cherrystudio:c2"]
        self.assertEqual((c2.input_tokens, c2.cache_read_tokens, c2.cache_write_tokens, c2.output_tokens),
                         (0, 50, 0, 20))
        self.assertEqual((c2.reasoning_tokens, c2.total_tokens), (20, 70))
        self.assertEqual((c2.native_cost, c2.native_cost_currency), (None, None))
        self.assertEqual(c2.session_id, "msg2")
        self.assertIn("invocation:unlinked", result.extra["kinds"])
        self.assertIn("legacy-aggregate:unlinked", result.extra["kinds"])
        self.assertEqual(result.extra["cache_overflow_rows"], 1)  # c2 的 cache_read 超过 input，已截断

        c3 = by_key["cherrystudio:c3"]
        self.assertEqual((c3.total_tokens, c3.native_cost, c3.native_cost_currency), (120, 6.0, "CNY"))
        self.assertEqual(c3.detail, "invocation:unlinked")

        c4 = by_key["cherrystudio:c4"]
        self.assertEqual((c4.total_tokens, c4.calls, c4.detail), (120, 7, "legacy-aggregate:unlinked"))
        self.assertEqual(result.extra["legacy_rows"], 1)
        self.assertEqual(result.extra["rows_total"], 5)
        self.assertEqual(result.extra["rows_selected"], 5)
        self.assertEqual(result.extra["recorded_cost_rows"], 2)
        self.assertEqual(result.extra["unpriced_rows"], 2)
        self.assertEqual(result.extra["skipped_zero"], 1)
        # 敏感列的值绝不能出现在返回值中。
        rendered = json.dumps([result.detail, result.extra, [e.to_row(0) for e in result.events]], ensure_ascii=False)
        self.assertNotIn("sk-secret-label", rendered)
        self.assertNotIn("must-not-leak", rendered)
        self.assertNotIn("api_key", rendered)

    def test_cherrystudio_schema_errors(self) -> None:
        empty = self.root / "cherry-empty.sqlite"
        con = sqlite3.connect(empty)
        con.execute("CREATE TABLE other (id TEXT)")
        con.commit()
        con.close()
        self.assertEqual(CherryStudioAdapter(empty).scan().status, "unsupported")
        broken = self.root / "cherry-broken.sqlite"
        con = sqlite3.connect(broken)
        con.execute("CREATE TABLE ai_usage_record (id TEXT, model_id TEXT)")
        con.commit()
        con.close()
        res = CherryStudioAdapter(broken).scan()
        self.assertEqual(res.status, "error")
        self.assertIn("缺少字段", res.detail)

    def test_traework_safe_probe_only(self) -> None:
        fixtures = Fixtures(self.root)
        before = sha256(fixtures.trae_home)
        res = TraeWorkAdapter(fixtures.trae_home).scan()
        self.assertEqual(res.status, "locked")
        self.assertEqual(res.events, [])
        self.assertEqual(before, sha256(fixtures.trae_home))
        self.assertTrue(res.extra["safe_skip"])
        self.assertEqual(res.extra["attempted_queries"], 0)
        self.assertFalse(res.extra["read_process_memory"])
        self.assertEqual(res.extra["network_requests"], 0)
        self.assertTrue(res.extra["encrypted"])
        self.assertIn("不读取进程内存", res.detail)

        plain = self.root / "plain.sqlite"
        con = sqlite3.connect(plain)
        con.execute("CREATE TABLE t (x TEXT)")
        con.commit()
        con.close()
        plain_before = sha256(plain)
        res_plain = TraeWorkAdapter(plain).scan()
        self.assertEqual(res_plain.status, "unsupported")
        self.assertEqual(res_plain.events, [])
        self.assertEqual(plain_before, sha256(plain))
        self.assertEqual(res_plain.extra["header_kind"], "sqlite_plaintext")


class PricingTests(unittest.TestCase):
    def test_recorded_cost_takes_priority(self) -> None:
        lookup = build_price_lookup({"deepseek-v4-flash": {"input": 99.0, "output": 99.0}})
        cost, status = cost_for_event({"model": "deepseek-v4-flash", "native_cost": 0.0, "total_tokens": 10_000_000}, lookup)
        self.assertEqual((cost, status), (0.0, "recorded"))

    def test_native_cost_currency_and_model_alias(self) -> None:
        lookup = build_price_lookup({"deepseek-v4-flash": {"input": 1.0, "output": 2.0, "blended": None}})
        usd, s1 = cost_for_event({"model": "m", "native_cost": 1.25, "native_cost_currency": "USD"}, lookup)
        self.assertEqual((usd, s1), (1.25, "recorded"))
        cny, s2 = cost_for_event({"model": "m", "native_cost": 7.2, "native_cost_currency": "CNY"}, lookup, fx_rate=7.2)
        self.assertEqual(s2, "recorded")
        self.assertAlmostEqual(cny, 1.0, places=9)
        # 旧缓存行缺币种按 USD 处理（历史上仅 OpenCode 写入 USD）
        old, s3 = cost_for_event({"model": "m", "native_cost": 0.5, "native_cost_currency": None}, lookup)
        self.assertEqual((old, s3), (0.5, "recorded"))
        # 未知币种不冒险当作 USD，回退到单价估算
        other, s4 = cost_for_event(
            {"model": "deepseek-v4-flash", "native_cost": 99.0, "native_cost_currency": "EUR",
             "input_tokens": 1_000_000, "total_tokens": 1_000_000},
            lookup,
        )
        self.assertEqual(s4, "estimated")
        self.assertAlmostEqual(other, 1.0, places=9)
        # provider 前缀别名可匹配
        self.assertIsNotNone(resolve_model_entry("deepseek-ai/DeepSeek-V4-Flash", lookup))
        self.assertIsNotNone(resolve_model_entry("openrouter:deepseek-v4-flash", lookup))
        # 不把 "(free)" 剥离成付费基础模型，但可作为 Free 模型按 0 元估算并标注
        self.assertIsNone(resolve_model_entry("deepseek-v4-flash(free)", lookup))
        self.assertTrue(is_free_model("deepseek-v4-flash(free)"))
        unpriced, s5 = cost_for_event(
            {"model": "deepseek-v4-flash(free)", "input_tokens": 1_000_000, "total_tokens": 1_000_000},
            lookup,
        )
        self.assertEqual((unpriced, s5), (0.0, "estimated"))

    def test_store_migration_and_integrity(self) -> None:
        db = Path(tempfile.mkdtemp(prefix="token-ledger-migrate-")) / "usage.db"
        con = sqlite3.connect(db)
        con.executescript(
            """
            CREATE TABLE events (
                event_key TEXT PRIMARY KEY, app TEXT NOT NULL, source TEXT NOT NULL,
                ts INTEGER NOT NULL, event_date TEXT NOT NULL, session_id TEXT NOT NULL DEFAULT '',
                project TEXT, model TEXT NOT NULL, provider TEXT,
                input_tokens INTEGER NOT NULL DEFAULT 0, cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens INTEGER NOT NULL DEFAULT 0, unknown_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0, calls INTEGER NOT NULL DEFAULT 0,
                native_cost REAL, measurement TEXT NOT NULL DEFAULT 'exact', detail TEXT,
                first_seen_at INTEGER NOT NULL, last_seen_at INTEGER NOT NULL
            );
            """
        )
        con.execute(
            "INSERT INTO events VALUES ('old:1','opencode','old',1,'2026-01-01','s','p','m','prov',"
            "100,0,0,20,0,0,120,1,0.5,'exact',NULL,1,1)"
        )
        con.commit()
        con.close()
        store = Store(db)
        con = sqlite3.connect(db)
        cols = {r[1] for r in con.execute("PRAGMA table_info(events)")}
        con.close()
        self.assertIn("native_cost_currency", cols)
        # 旧记录仍为 NULL，可正常读取
        old = store.get_events(app="opencode")[0]
        self.assertIsNone(old["native_cost_currency"])
        # 写入一个故意破坏分项和的行，用于验证自检能发现异常
        store.upsert_events([
            {"event_key": "bad:1", "app": "codex", "source": "x", "ts": 2, "event_date": "2026-01-01",
             "session_id": "s", "project": None, "model": "m", "provider": None, "input_tokens": 100, "cache_read_tokens": 0,
             "cache_write_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "unknown_tokens": 0,
             "total_tokens": 90, "calls": 0, "native_cost": None, "native_cost_currency": "USD",
             "measurement": "aggregate", "detail": None},
        ], now=1)
        audit = store.integrity()
        self.assertEqual(audit["mismatch_rows"], 1)
        self.assertEqual(audit["apps"]["codex"]["mismatch_rows"], 1)
        self.assertEqual(audit["apps"]["opencode"]["mismatch_rows"], 0)

    def test_component_pricing_and_missing_component(self) -> None:
        lookup = build_price_lookup({
            "m1": {"input": 1.0, "cache_read": 0.1, "cache_write": 0.5, "output": 2.0, "blended": None},
            "m2": {"input": 1.0, "cache_read": 0.1, "cache_write": None, "output": 2.0, "blended": None},
            "free": {"input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "output": 0.0, "blended": None},
        })
        base_event = {
            "model": "m1", "input_tokens": 1_000_000, "cache_read_tokens": 1_000_000,
            "cache_write_tokens": 1_000_000, "output_tokens": 1_000_000, "reasoning_tokens": 400_000,
            "unknown_tokens": 0, "total_tokens": 4_000_000, "native_cost": None,
        }
        cost, status = cost_for_event(base_event, lookup)
        self.assertEqual(status, "estimated")
        self.assertAlmostEqual(cost, 3.6, places=9)  # 推理包含在输出中，不重复计价

        partial = dict(base_event, model="m2")
        self.assertEqual(cost_for_event(partial, lookup), (None, "unpriced"))
        no_cache_write = dict(partial, cache_write_tokens=0)
        cost2, status2 = cost_for_event(no_cache_write, lookup)
        self.assertEqual(status2, "estimated")
        self.assertAlmostEqual(cost2, 3.1, places=9)

        free_event = dict(base_event, model="free", total_tokens=1_000_000, input_tokens=1_000_000)
        self.assertEqual(cost_for_event(free_event, lookup), (0.0, "estimated"))
        self.assertEqual(cost_for_event(dict(base_event, model="unknown"), lookup), (None, "unpriced"))

    def test_cache_savings_only_for_exact_priced_cache_read(self) -> None:
        lookup = build_price_lookup({
            "m1": {"input": 1.0, "cache_read": 0.1, "cache_write": 0.5, "output": 2.0, "blended": None},
            "no_cache_price": {"input": 1.0, "cache_read": None, "cache_write": None, "output": 2.0, "blended": None},
            "free": {"input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "output": 0.0, "blended": None},
            "flat": {"input": 0.5, "cache_read": 0.5, "cache_write": None, "output": 1.0, "blended": None},
        })
        event = {"model": "m1", "measurement": "exact", "cache_read_tokens": 2_000_000,
                 "input_tokens": 1_000_000, "unknown_tokens": 0, "native_cost": None}
        # 2M 缓存读，全价与缓存价每百万差 $0.9 → 省 $1.8
        self.assertAlmostEqual(cache_savings_for_event(event, lookup), 1.8, places=9)
        self.assertEqual(cache_savings_for_event(dict(event, measurement="aggregate"), lookup), 0.0)
        self.assertEqual(cache_savings_for_event(dict(event, unknown_tokens=5), lookup), 0.0)
        self.assertEqual(cache_savings_for_event(dict(event, model="no_cache_price"), lookup), 0.0)
        self.assertEqual(cache_savings_for_event(dict(event, model="free"), lookup), 0.0)
        self.assertEqual(cache_savings_for_event(dict(event, model="flat"), lookup), 0.0)
        self.assertEqual(cache_savings_for_event(dict(event, cache_read_tokens=0), lookup), 0.0)

    def test_aggregate_blended_and_fallback(self) -> None:
        lookup = build_price_lookup({
            "agg": {"input": None, "cache_read": None, "cache_write": None, "output": None, "blended": 0.5},
            "exact": {"input": None, "cache_read": None, "cache_write": None, "output": None, "blended": 0.25},
            "agg_none": {"input": 2.0, "output": 10.0, "blended": None},
        })
        agg_event = {"model": "agg", "unknown_tokens": 2_000_000, "total_tokens": 2_000_000, "native_cost": None}
        cost, status = cost_for_event(agg_event, lookup)
        self.assertEqual(status, "estimated")
        self.assertAlmostEqual(cost, 1.0, places=9)

        none_cost, none_status = cost_for_event(dict(agg_event, model="agg_none"), lookup)
        self.assertEqual((none_cost, none_status), (None, "unpriced"))

        # 拆分事件若所有分项未填，但有综合单价，则按综合单价估算。
        exact_event = {"model": "exact", "input_tokens": 2_000_000, "total_tokens": 2_000_000, "native_cost": None}
        cost_e, status_e = cost_for_event(exact_event, lookup)
        self.assertEqual(status_e, "estimated")
        self.assertAlmostEqual(cost_e, 0.5, places=9)

    def test_all_new_models_have_default_presets(self) -> None:
        newly_priced = {
            "gpt-5.6-luna", "gpt-6.1-sol", "codex-auto-review", "gpt-6.2-astra",
            "gpt-6-astra", "gpt-5.6-terra", "gpt-5.5", "gpt-6-sol",
            "glm-5.3", "glm-5.2", "glm-5.2-x", "deepseek-v4-pro",
            "hy4-preview-x", "hy3-x", "kimi-k3", "kimi-k3-1", "kimi-k2.7",
            "kimi-k2.6", "space-bunny", "step-5-preview", "minimax-m3",
            "minimax-m3.1-flash", "minimax-m4", "amd/deepseek-v4.1-flash-1214-amd",
            "qwen4", "qwen",
        }
        self.assertEqual(len(DEFAULT_PRICE_PRESETS), 43)
        self.assertTrue(newly_priced <= set(DEFAULT_PRICE_PRESETS))
        lookup = build_price_lookup(DEFAULT_PRICE_PRESETS)
        for model in sorted(newly_priced):
            entry = resolve_model_entry(model, lookup)
            self.assertIsNotNone(entry, model)
            self.assertTrue(
                any(entry.get(field) is not None for field in ("input", "cache_read", "cache_write", "output", "blended")),
                model,
            )
        # Codex 综合单价按 0.97*cache_read + 0.028*input + 0.002*output 的可复算公式
        for model, entry in DEFAULT_PRICE_PRESETS.items():
            if entry.get("blended") is not None and model != "codex-auto-review":
                if model in {"gpt-6.2-sol", "gpt-6-luna", "codex-auto-review"} or model not in newly_priced:
                    continue  # 既有历史预置保留原口径
                expected = 0.97 * entry["cache_read"] + 0.028 * entry["input"] + 0.002 * entry["output"]
                self.assertAlmostEqual(entry["blended"], expected, places=4, msg=model)
        self.assertEqual(DEFAULT_PRICE_PRESETS["codex-auto-review"]["blended"], DEFAULT_PRICE_PRESETS["gpt-5.6-luna"]["blended"])
        self.assertEqual(
            DEFAULT_PRICE_PRESETS["amd/deepseek-v4.1-flash-1214-amd"],
            DEFAULT_PRICE_PRESETS["deepseek-v4.1-flash"],
        )
        self.assertEqual(DEFAULT_PRICE_PRESETS["space-bunny"], DEFAULT_PRICE_PRESETS["minimax-m3.1-flash"])
        self.assertEqual(DEFAULT_PRICE_PRESETS["glm-5.2-x"], DEFAULT_PRICE_PRESETS["glm-5.2"])
        self.assertEqual(DEFAULT_PRICE_PRESETS["hy4-preview-x"], DEFAULT_PRICE_PRESETS["hy4-preview"])
        self.assertEqual(DEFAULT_PRICE_PRESETS["hy3-x"], DEFAULT_PRICE_PRESETS["hy3"])
        self.assertEqual(DEFAULT_PRICE_PRESETS["kimi-k3-1"], DEFAULT_PRICE_PRESETS["kimi-k3"])

    def test_old_config_merges_new_price_presets_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            old_cfg = {
                "config_version": 1,
                "currency": "USD",
                "usd_to_cny": 7.0,
                "price_snapshot_date": "2026-12-21",
                "prices": {
                    "gpt-6.2-sol": {"input": 3.0, "cache_read": 0.2, "cache_write": 3.0, "output": 12.0, "blended": 0.2},
                    "my-custom": {"input": 1.0, "output": 2.0},
                },
                "codex_official_tokens": 15_440_000_000,
            }
            (data_dir / "config.json").write_text(json.dumps(old_cfg), encoding="utf-8")
            cfg = load_config(data_dir)
            self.assertEqual(cfg["currency"], "USD")
            self.assertEqual(cfg["usd_to_cny"], 7.0)
            self.assertEqual(cfg["codex_official_tokens"], 15_440_000_000)
            self.assertEqual(cfg["prices"]["gpt-6.2-sol"]["input"], 3.0)  # 用户覆盖保留
            self.assertEqual(cfg["prices"]["my-custom"], {
                "input": 1.0, "cache_read": None, "cache_write": None, "output": 2.0, "blended": None,
            })
            for model in ("gpt-6.2-astra", "gpt-5.6-luna", "glm-5.3", "space-bunny", "qwen4", "deepseek-v4-pro"):
                self.assertIn(model, cfg["prices"])
            self.assertEqual(cfg["price_snapshot_date"], "2026-12-22")
            persisted = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(persisted["price_snapshot_date"], "2026-12-22")
            self.assertIn("codex-auto-review", persisted["prices"])
            # 迁移完成后，用户在设置里删除的默认行不会被下次加载再补回
            cfg["prices"].pop("gpt-6.2-astra")
            save_config(data_dir, {"prices": cfg["prices"]}, cfg)
            reloaded = load_config(data_dir)
            self.assertNotIn("gpt-6.2-astra", reloaded["prices"])
            self.assertIn("space-bunny", reloaded["prices"])

    def test_config_roundtrip_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            cfg = load_config(data_dir)
            self.assertEqual(cfg["currency"], "CNY")
            self.assertEqual(cfg["usd_to_cny"], 7.2)
            self.assertIn("gpt-6.2-sol", cfg["prices"])
            self.assertTrue((data_dir / "config.json").exists())

            saved = save_config(data_dir, {
                "currency": "USD", "usd_to_cny": 7.0,
                "codex_official_tokens": "15,440,000,000",
                "prices": {"m1": {"input": 1, "cache_read": 0, "cache_write": "", "output": 2}, "free": {"input": 0}},
            }, cfg)
            self.assertEqual(saved["currency"], "USD")
            self.assertEqual(saved["usd_to_cny"], 7.0)
            self.assertEqual(saved["codex_official_tokens"], 15_440_000_000)
            self.assertEqual(saved["prices"], {
                "m1": {"input": 1.0, "cache_read": 0.0, "cache_write": None, "output": 2.0, "blended": None},
                "free": {"input": 0.0, "cache_read": None, "cache_write": None, "output": None, "blended": None},
            })
            self.assertEqual(load_config(data_dir)["prices"], saved["prices"])
            self.assertEqual(load_config(data_dir)["codex_official_tokens"], 15_440_000_000)
            cleared = save_config(data_dir, {"codex_official_tokens": ""}, saved)
            self.assertIsNone(cleared["codex_official_tokens"])

            for bad in (
                {"currency": "EUR"},
                {"usd_to_cny": 0.01},
                {"usd_to_cny": True},
                {"prices": {"m1": {"input": -1}}},
                {"prices": {"m1": {"input": True}}},
                {"prices": {"m1": {"input": "abc"}}},
                {"prices": []},
                {"codex_official_tokens": True},
                {"codex_official_tokens": "abc"},
                {"codex_official_tokens": 0},
                {"codex_official_tokens": 1.5},
                {"codex_official_tokens": -5},
            ):
                with self.assertRaises(ValueError):
                    save_config(data_dir, bad, saved)
            self.assertEqual(load_config(data_dir)["currency"], "USD")

            with self.assertRaises(ValueError):
                normalize_prices({"x" * 201: {"input": 1}})

            # 损坏的 config.json 不应导致程序崩溃，回退到默认配置。
            (data_dir / "config.json").write_text("{broken json", encoding="utf-8")
            self.assertEqual(load_config(data_dir)["currency"], "CNY")
            self.assertEqual(load_config(data_dir)["prices"], DEFAULT_PRICE_PRESETS)


class ServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="token-ledger-service-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.fixtures = Fixtures(self.root / "fixtures")
        self.data_dir = self.root / "data"
        self.adapters = [
            OpenCodeAdapter(self.fixtures.opencode_path),
            CodexAdapter(self.fixtures.codex_path),
            WorkBuddyAdapter(home_dir=self.fixtures.wb_home),
        ]
        self.service = TokenService(self.data_dir, adapters=self.adapters)
        self.refresh = self.service.refresh()

    def test_refresh_and_overview_totals(self) -> None:
        self.assertEqual([a["app"] for a in self.refresh["apps"]], ["opencode", "codex", "workbuddy"])
        self.assertTrue(all(a["status"] == "ok" for a in self.refresh["apps"]))
        self.assertEqual([a["records"] for a in self.refresh["apps"]], [4, 3, 3])
        self.assertEqual([a["total_tokens"] for a in self.refresh["apps"]], [607_850, 1_300_000, 3_300])

        ov = self.service.get_overview("all", "all")
        s = ov["summary"]
        self.assertEqual(s["total_tokens"], 1_911_150)
        self.assertEqual((s["input_tokens"], s["cache_read_tokens"], s["cache_write_tokens"], s["output_tokens"],
                          s["reasoning_tokens"], s["unknown_tokens"]),
                         (104_000, 205_800, 100_200, 200_750, 120, 1_300_400))
        self.assertEqual((s["calls"], s["events"], s["sessions"], s["models"], s["apps_used"]),
                         (7, 10, 7, 7, 3))
        self.assertEqual((s["exact_tokens"], s["aggregate_tokens"]), (611_150, 1_300_000))
        self.assertEqual((s["active_days"], s["streak_current"], s["streak_longest"]), (7, 4, 4))
        self.assertEqual(s["peak_day"], {"date": (TODAY - timedelta(days=2)).isoformat(), "tokens": 1_000_000})
        self.assertAlmostEqual(s["avg_per_active_day"], 1_911_150 / 7, places=6)
        self.assertAlmostEqual(s["avg_per_session"], 1_911_150 / 7, places=6)
        self.assertAlmostEqual(s["cost_total_usd"], 0.24419245, places=9)
        self.assertAlmostEqual(s["cost_recorded_usd"], 0.0, places=9)
        self.assertAlmostEqual(s["cost_estimated_usd"], 0.24419245, places=9)
        self.assertEqual((s["priced_tokens"], s["cost_unknown_tokens"]), (1_259_650, 651_500))
        self.assertAlmostEqual(s["cost_coverage_pct"], 1_259_650 / 1_911_150 * 100, places=6)
        self.assertEqual(s["cost_status"], "partial")
        self.assertEqual(s["unpriced_models"], 3)

        apps = {a["app"]: a for a in ov["apps"]}
        self.assertEqual(apps["opencode"]["sessions"], 2)
        self.assertEqual(apps["opencode"]["cost_status"], "partial")
        self.assertAlmostEqual(apps["opencode"]["cost_usd"], 0.06045, places=9)
        self.assertEqual(apps["codex"]["calls"], 0)
        self.assertEqual(apps["codex"]["unknown_tokens"], 1_300_000)
        self.assertEqual(apps["workbuddy"]["cost_status"], "estimated")
        self.assertAlmostEqual(apps["workbuddy"]["cost_usd"], 0.00083245, places=9)
        self.assertAlmostEqual(sum(a["share"] for a in ov["apps"]), 100.0, places=6)
        quality_by_app = {row["app"]: row for row in ov["quality"]}
        self.assertEqual(quality_by_app["codex"]["extra"]["auto_threads"], 2)
        self.assertTrue(ov["summary"]["cost_is_reference"])
        self.assertTrue(ov["billing"]["cost_is_reference"])
        self.assertFalse(ov["billing"]["is_official_bill"])
        self.assertIn("非官方账单", ov["billing"]["label"])
        self.assertIn("不是厂商官方账单", ov["billing"]["notice"])
        self.assertEqual(ov["billing"]["subscription_apps"], [])
        meta = self.service.get_meta()
        self.assertTrue(meta["billing"]["cost_is_reference"])
        self.assertIn("非官方账单", meta["billing"]["label"])

        models = {m["model"]: m for m in ov["models"]}
        self.assertEqual(len(models), 7)
        self.assertEqual(models["deepseek-v4.1-flash"]["apps"], ["opencode", "workbuddy"])
        self.assertEqual(models["deepseek-v4.1-flash"]["total_tokens"], 201_000 + 1650)
        self.assertEqual(models["deepseek-v4.1-flash"]["app_tokens"], {"opencode": 201000, "workbuddy": 1650})
        self.assertAlmostEqual(models["deepseek-v4.1-flash"]["cost_usd"], 0.06045 + 0.0002274, places=9)
        self.assertEqual(models["custom-model"]["cost_status"], "unpriced")
        self.assertEqual(models["gpt-6.2-sol"]["total_tokens"], 1_050_000)
        self.assertAlmostEqual(models["gpt-6.2-sol"]["cost_usd"], 0.18291, places=9)
        self.assertEqual(models["fallback-model"]["unknown_tokens"], 400)
        self.assertEqual([m["model"] for m in ov["models"][:2]], ["gpt-6.2-sol", "custom-model"])

        # 日期区间
        ov7 = self.service.get_overview("7d", "all")
        self.assertEqual(ov7["summary"]["total_tokens"], 1_459_600)
        self.assertEqual(ov7["summary"]["events"], 7)
        self.assertEqual(ov7["range"]["days"], 7)
        self.assertEqual((ov7["summary"]["streak_current"], ov7["summary"]["streak_longest"]), (4, 4))
        ov_today = self.service.get_overview("today", "all")
        self.assertEqual(ov_today["summary"]["total_tokens"], 1500)
        self.assertEqual(ov_today["summary"]["active_days"], 1)
        self.assertEqual(ov_today["daily"][0]["opencode"], 1500)
        self.assertEqual(ov_today["daily"][0]["codex"], 0)

        # 应用筛选
        codex = self.service.get_overview("all", "codex")
        self.assertEqual(codex["summary"]["total_tokens"], 1_300_000)
        self.assertEqual(codex["summary"]["models"], 2)
        self.assertEqual([a["app"] for a in codex["apps"]], ["codex"])
        self.assertEqual(codex["models"][0]["apps"], ["codex"])
        ov_unknown = self.service.get_overview("all", "workbuddy")
        self.assertEqual(ov_unknown["summary"]["total_tokens"], 3_300)
        self.assertEqual(ov_unknown["apps"][0]["status"], "ok")

        # daily 的日期连续性与汇总一致性
        daily = ov["daily"]
        self.assertEqual(len(daily), 41)
        self.assertEqual(daily[0]["date"], (TODAY - timedelta(days=40)).isoformat())
        self.assertEqual(daily[-1]["date"], TODAY.isoformat())
        self.assertEqual(sum(d["total"] for d in daily), s["total_tokens"])
        for left, right in zip(daily, daily[1:]):
            self.assertEqual(date.fromisoformat(right["date"]) - date.fromisoformat(left["date"]), timedelta(days=1))

        # 不支持的参数
        with self.assertRaises(ValueError):
            self.service.get_overview("3d", "all")
        with self.assertRaises(ValueError):
            self.service.get_overview("all", "antigravity")

    def test_sessions_ordering_pagination_and_costs(self) -> None:
        data = self.service.get_sessions("all", "all", limit=2, offset=0)
        self.assertEqual(data["total"], 7)
        self.assertEqual(len(data["items"]), 2)
        first = data["items"][0]
        self.assertEqual((first["app"], first["session_id"], first["total_tokens"]), ("opencode", "s2", 1500))
        self.assertEqual((first["cost_status"], first["priced_tokens"], first["cost_usd"]), ("unpriced", 0, 0.0))
        self.assertEqual(first["models"], ["fallback-model"])
        page2 = self.service.get_sessions("all", "all", limit=2, offset=2)
        self.assertEqual(len(page2["items"]), 2)
        self.assertNotEqual(page2["items"][0]["session_id"], first["session_id"])

        all_sessions = self.service.get_sessions("all", "all", limit=100)["items"]
        by_key = {(s["app"], s["session_id"]): s for s in all_sessions}
        oc_s1 = by_key[("opencode", "s1")]
        self.assertEqual(oc_s1["total_tokens"], 606_350)
        self.assertEqual((oc_s1["project"], oc_s1["primary_model"], oc_s1["measurement"]), ("demo-app", "custom-model", "exact"))
        self.assertEqual(oc_s1["models"], ["custom-model", "deepseek-v4.1-flash", "deepseek-v4-flash"])
        self.assertEqual(oc_s1["cost_status"], "partial")
        self.assertEqual(oc_s1["priced_tokens"], 206_350)
        self.assertAlmostEqual(oc_s1["cost_usd"], 0.06045, places=9)
        self.assertEqual(oc_s1["calls"], 3)

        wb_s1 = by_key[("workbuddy", "s1")]
        self.assertEqual((wb_s1["project"], wb_s1["total_tokens"], wb_s1["calls"]), ("buddy-demo", 2750, 2))
        self.assertEqual(wb_s1["cost_status"], "estimated")
        self.assertAlmostEqual(wb_s1["cost_usd"], 0.0002904, places=9)
        codex_t1 = by_key[("codex", "t1")]
        self.assertEqual((codex_t1["measurement"], codex_t1["calls"], codex_t1["unknown_tokens"]),
                         ("aggregate", 0, 1_000_000))
        self.assertAlmostEqual(codex_t1["cost_usd"], 0.1742, places=9)
        self.assertEqual(codex_t1["priced_tokens"], 1_000_000)

        filtered = self.service.get_sessions("7d", "workbuddy", limit=10)
        self.assertEqual([s["session_id"] for s in filtered["items"]], ["s1"])
        # 分页参数校验与截断
        self.assertEqual(len(self.service.get_sessions("all", "all", limit=99999)["items"]), 7)
        self.assertEqual(self.service.get_sessions("all", "all", limit=1, offset=999)["items"], [])
        with self.assertRaises(ValueError):
            self.service.get_sessions("all", "all", limit="abc")

    def test_workbuddy_incremental_refresh_keeps_history(self) -> None:
        # 源文件未变化：WorkBuddy 复用缓存，不重复累计。
        second = self.service.refresh()
        wb = [a for a in second["apps"] if a["app"] == "workbuddy"][0]
        self.assertEqual((wb["events_scanned"], wb["changed_files"], wb["records"], wb["total_tokens"]), (0, 0, 3, 3300))
        self.assertEqual(self.service.get_overview("all", "all")["summary"]["total_tokens"], 1_911_150)

        extra = {
            "type": "assistant", "sessionId": "s1", "timestamp": epoch(0), "cwd": "/work/buddy-demo",
            "providerData": {"messageId": "m3", "model": "deepseek-v4-flash", "rawUsage": {}},
            "message": {"role": "assistant", "usage": {"input_tokens": 2000, "output_tokens": 100,
                                                       "total_tokens": 2100, "cache_read_input_tokens": 0}},
        }
        with self.fixtures.wb_file_a.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(extra, ensure_ascii=False) + "\n")
        third = self.service.refresh()
        wb = [a for a in third["apps"] if a["app"] == "workbuddy"][0]
        self.assertEqual((wb["events_scanned"], wb["changed_files"], wb["records"], wb["total_tokens"]), (4, 2, 4, 5400))
        ov = self.service.get_overview("all", "all")
        self.assertEqual(ov["summary"]["total_tokens"], 1_913_250)
        self.assertEqual(ov["summary"]["events"], 11)
        self.assertEqual(ov["summary"]["sessions"], 7)
        today = self.service.get_overview("today", "all")
        self.assertEqual(today["summary"]["total_tokens"], 3600)  # OpenCode 1500 + WorkBuddy 2100
        wb_model = {m["model"]: m for m in ov["models"]}["deepseek-v4-flash"]
        self.assertEqual(wb_model["app_tokens"], {"opencode": 5350, "workbuddy": 1100 + 2100})
        self.assertEqual(wb_model["calls"], 3)

        # 回归：源文件把 sessionId 从 s1 改写为 s9（文件重写导致旧键消失），缓存必须原子替换、不能保留旧键造成重复计数。
        raw_a = self.fixtures.wb_file_a.read_text(encoding="utf-8").replace('"sessionId": "s1"', '"sessionId": "s9"')
        self.fixtures.wb_file_a.write_text(raw_a, encoding="utf-8")
        rewritten = self.service.refresh()
        wb = [a for a in rewritten["apps"] if a["app"] == "workbuddy"][0]
        self.assertEqual((wb["records"], wb["total_tokens"]), (4, 5400))
        wb_events = self.service.store.get_events(app="workbuddy")
        self.assertEqual(len(wb_events), 4)
        wb_keys = {e["event_key"] for e in wb_events}
        self.assertIn("workbuddy:s9:m3", wb_keys)
        self.assertNotIn("workbuddy:s1:m3", wb_keys)
        self.assertEqual(self.service.get_overview("all", "all")["summary"]["total_tokens"], 1_913_250)

        # 模拟源文件缺失后再次扫描：状态变为 not_found，但保留历史缓存。
        self.fixtures.wb_file_a.unlink()
        self.fixtures.wb_file_b.unlink()
        fourth = self.service.refresh()
        wb = [a for a in fourth["apps"] if a["app"] == "workbuddy"][0]
        self.assertEqual(wb["status"], "not_found")
        self.assertEqual(wb["records"], 4)
        ov_after = self.service.get_overview("all", "workbuddy")
        self.assertEqual(ov_after["summary"]["total_tokens"], 5400)
        self.assertTrue(ov_after["apps"][0]["retained_history"])

    def test_five_apps_cherry_currency_integrity_and_locked_trae(self) -> None:
        svc = TokenService(
            self.root / "data5",
            adapters=[
                OpenCodeAdapter(self.fixtures.opencode_path),
                CodexAdapter(self.fixtures.codex_path),
                WorkBuddyAdapter(home_dir=self.fixtures.wb_home),
                CherryStudioAdapter(self.fixtures.cherry_path),
                TraeWorkAdapter(self.fixtures.trae_home),
            ],
        )
        sources = [self.fixtures.cherry_path, self.fixtures.trae_home]
        before = {str(p): sha256(p) for p in sources}
        ref = svc.refresh()
        self.assertEqual([a["app"] for a in ref["apps"]],
                         ["opencode", "codex", "workbuddy", "cherrystudio", "traework"])
        self.assertEqual([a["status"] for a in ref["apps"]],
                         ["ok", "ok", "ok", "ok", "locked"])
        self.assertEqual([a["records"] for a in ref["apps"]], [4, 3, 3, 4, 0])
        self.assertEqual([a["total_tokens"] for a in ref["apps"]],
                         [607_850, 1_300_000, 3_300, 1_510, 0])

        ov = svc.get_overview("all", "all")
        s = ov["summary"]
        self.assertEqual(s["total_tokens"], 1_912_660)
        self.assertEqual(s["apps_used"], 4)
        self.assertEqual(s["sessions"], 11)
        cherry_recorded = 1.5 + 6.0 / 7.2
        cherry_estimated = 50 / 1_000_000 * 0.003 + 20 / 1_000_000 * 0.6
        self.assertAlmostEqual(s["cost_recorded_usd"], cherry_recorded, places=9)
        self.assertAlmostEqual(s["cost_estimated_usd"], 0.24419245 + cherry_estimated, places=9)
        self.assertAlmostEqual(s["cost_total_usd"], 0.24419245 + cherry_recorded + cherry_estimated, places=9)
        self.assertEqual((s["priced_tokens"], s["cost_unknown_tokens"]), (1_259_650 + 1_390, 651_500 + 120))
        self.assertAlmostEqual(s["avg_usd_per_million"], s["cost_total_usd"] / s["priced_tokens"] * 1_000_000, places=9)

        apps = {a["app"]: a for a in ov["apps"]}
        cherry = apps["cherrystudio"]
        self.assertEqual((cherry["status"], cherry["measurement"], cherry["total_tokens"], cherry["events"]),
                         ("ok", "exact", 1_510, 4))
        self.assertEqual(cherry["sessions"], 4)
        self.assertEqual(cherry["models"], 4)
        self.assertEqual(cherry["cost_status"], "partial")
        self.assertAlmostEqual(cherry["cost_recorded_usd"], cherry_recorded, places=9)
        self.assertAlmostEqual(cherry["cost_estimated_usd"], cherry_estimated, places=9)
        self.assertEqual(cherry["cost_unknown_tokens"], 120)
        self.assertEqual(cherry["extra"]["legacy_rows"], 1)
        self.assertEqual(cherry["extra"]["skipped_zero"], 1)
        trae = apps["traework"]
        self.assertEqual((trae["status"], trae["measurement"], trae["total_tokens"], trae["events"]),
                         ("locked", "unavailable", 0, 0))
        self.assertEqual(trae["extra"]["attempted_queries"], 0)
        self.assertFalse(trae["extra"]["read_process_memory"])

        models = {m["model"]: m for m in ov["models"]}
        self.assertEqual(models["cny-model"]["apps"], ["cherrystudio"])
        self.assertEqual(models["cny-model"]["cost_status"], "recorded")
        self.assertAlmostEqual(models["cny-model"]["cost_usd"], 6.0 / 7.2, places=9)
        self.assertAlmostEqual(models["cny-model"]["avg_usd_per_million"], (6.0 / 7.2) / 120 * 1_000_000, places=6)
        self.assertAlmostEqual(models["claude-opus-5.5"]["avg_usd_per_million"], 1.5 / 1200 * 1_000_000, places=6)
        self.assertEqual(models["agg-model"]["cost_status"], "unpriced")
        self.assertIsNone(models["agg-model"]["avg_usd_per_million"])
        self.assertNotIn("qwen4", models)
        self.assertAlmostEqual(sum(m["cost_share"] for m in ov["models"]), 100.0, places=6)
        self.assertAlmostEqual(
            models["claude-opus-5.5"]["cost_share"],
            1.5 / s["cost_total_usd"] * 100,
            places=6,
        )

        integrity = ov["integrity"]
        self.assertTrue(integrity["ok"])
        self.assertEqual(len(integrity["checks"]), 6)
        self.assertTrue(all(c["ok"] for c in integrity["checks"]))
        self.assertEqual([src["app"] for src in integrity["sources"]],
                         ["opencode", "codex", "workbuddy", "cherrystudio", "traework", "claudecode", "cline"])
        trae_src = next(src for src in integrity["sources"] if src["app"] == "traework")
        self.assertEqual((trae_src["status"], trae_src["exists"], trae_src["read_only"], trae_src["total_tokens"]),
                         ("locked", True, True, 0))
        quality = {q["app"]: q for q in ov["quality"]}
        self.assertEqual(quality["traework"]["mode_label"], "安全未读取")
        self.assertIn("0 次数据库查询", quality["traework"]["notes"][0])

        # TraeWork 筛选下应为 0 用量，但自检仍通过且显示 locked。
        tr = svc.get_overview("all", "traework")
        self.assertEqual(tr["summary"]["total_tokens"], 0)
        self.assertEqual(tr["apps"][0]["status"], "locked")
        self.assertTrue(tr["integrity"]["ok"])
        self.assertEqual(len(tr["integrity"]["sources"]), 1)
        self.assertEqual(svc.get_sessions("all", "traework")["total"], 0)

        # Cherry 会话按 source_id / message_id / unlinked 分组。
        sessions = {x["session_id"]: x for x in svc.get_sessions("all", "cherrystudio", limit=100)["items"]}
        self.assertEqual(set(sessions), {"sd1", "msg2", "sd3", "unlinked"})
        self.assertEqual(sessions["sd1"]["total_tokens"], 1200)
        self.assertEqual(sessions["sd1"]["project"], "projA")
        self.assertEqual(sessions["sd1"]["cost_status"], "recorded")
        self.assertAlmostEqual(sessions["sd3"]["cost_usd"], 6.0 / 7.2, places=9)
        self.assertEqual(sessions["unlinked"]["calls"], 7)

        # 导出：事件表保留原币种；每日表动态包含五个应用列；模型表含均价与费用占比。
        _, events_csv, _ = svc.export_data("csv", "events", "all", "cherrystudio")
        import csv
        import io
        erows = list(csv.reader(io.StringIO(events_csv.lstrip("\ufeff"))))
        ehead = erows[0]
        ci = ehead.index("原始费用币种")
        cni = ehead.index("原始记录费用")
        usdi = ehead.index("费用USD")
        c3row = [r for r in erows[1:] if r[ehead.index("会话ID")] == "sd3"][0]
        self.assertEqual((c3row[ci], c3row[cni]), ("CNY", "6.0"))
        self.assertAlmostEqual(float(c3row[usdi]), 6.0 / 7.2, places=6)
        _, daily_csv, _ = svc.export_data("csv", "daily", "all", "all")
        dhead = list(csv.reader(io.StringIO(daily_csv.lstrip("\ufeff"))))[0]
        self.assertIn("Cherry Studio", dhead)
        self.assertIn("TraeWork CN", dhead)
        _, models_csv, _ = svc.export_data("csv", "models", "all", "all")
        mhead = list(csv.reader(io.StringIO(models_csv.lstrip("\ufeff"))))[0]
        self.assertIn("均价USD每百万", mhead)
        self.assertIn("费用占比%", mhead)

        # 修改汇率后，Cherry 的 CNY 记录费用按新汇率重算。
        svc.save_settings({"usd_to_cny": 7.0})
        ov7 = svc.get_overview("all", "all")
        apps7 = {a["app"]: a for a in ov7["apps"]}
        self.assertAlmostEqual(apps7["cherrystudio"]["cost_recorded_usd"], 1.5 + 6.0 / 7.0, places=9)
        self.assertEqual({m["model"]: m for m in ov7["models"]}["cny-model"]["cost_status"], "recorded")

        # 源文件字节不变
        after = {str(p): sha256(p) for p in sources}
        self.assertEqual(before, after)
        self.assertEqual(sorted(p.name for p in self.fixtures.cherry_path.parent.iterdir()), ["cherrystudio.sqlite"])

    def test_settings_recalculate_costs_and_replace_prices(self) -> None:
        payload = {
            "currency": "USD",
            "usd_to_cny": 7.0,
            "prices": {
                "deepseek-v4-flash": {"input": 1, "cache_read": 0.1, "cache_write": 0.5, "output": 2, "blended": None},
                "custom-model": {"input": 1, "cache_read": 0.1, "cache_write": 0.5, "output": 2, "blended": None},
                "custom-codex": {"input": None, "cache_read": None, "cache_write": None, "output": None, "blended": 1.0},
                "deepseek-v4.1-flash": {"input": 0.15, "cache_read": 0.003, "cache_write": 0.0, "output": 0.6},
                "gpt-6.2-sol": {"blended": 0.5},
                "hy4-preview": {"input": 1, "cache_read": 0.1, "cache_write": 0, "output": 2},
                "fallback-model": {"blended": 0.01},
            },
        }
        saved = self.service.save_settings(payload)
        self.assertEqual(saved["currency"], "USD")
        self.assertEqual(saved["usd_to_cny"], 7.0)
        self.assertNotIn("gpt-6.3-astra", saved["prices"])  # 传入 prices 是整体替换

        cfg = json.loads((self.data_dir / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["currency"], "USD")
        self.assertEqual(cfg["usd_to_cny"], 7.0)
        self.assertEqual(set(cfg["prices"]), set(payload["prices"]))

        ov = self.service.get_overview("all", "all")
        s = ov["summary"]
        self.assertEqual(s["cost_status"], "mixed")
        self.assertEqual(s["unpriced_models"], 0)
        self.assertEqual(s["priced_tokens"], s["total_tokens"])
        self.assertEqual(s["cost_unknown_tokens"], 0)
        self.assertAlmostEqual(s["cost_coverage_pct"], 100.0, places=9)
        self.assertAlmostEqual(s["cost_recorded_usd"], 0.0, places=9)
        self.assertAlmostEqual(s["cost_estimated_usd"], 1.1965924, places=9)
        self.assertAlmostEqual(s["cost_total_usd"], 1.1965924, places=9)

        apps = {a["app"]: a for a in ov["apps"]}
        self.assertAlmostEqual(apps["opencode"]["cost_usd"], 0.420465, places=9)
        self.assertAlmostEqual(apps["codex"]["cost_usd"], 0.775, places=9)
        self.assertAlmostEqual(apps["workbuddy"]["cost_usd"], 0.0011274, places=9)
        models = {m["model"]: m for m in ov["models"]}
        self.assertAlmostEqual(models["custom-model"]["cost_usd"], 0.36, places=9)
        self.assertAlmostEqual(models["deepseek-v4-flash"]["cost_usd"], 0.0003, places=9)  # OpenCode 原始 0 + WorkBuddy 新价
        self.assertAlmostEqual(models["fallback-model"]["cost_usd"], 0.000015, places=9)
        self.assertAlmostEqual(models["hy4-preview"]["cost_usd"], 0.0006, places=9)
        self.assertAlmostEqual(models["deepseek-v4.1-flash"]["cost_usd"], 0.06045 + 0.0002274, places=9)

        meta = self.service.get_meta()
        self.assertEqual(meta["config"]["currency"], "USD")
        self.assertEqual(len(meta["pricing_rows"]), 7)
        self.assertTrue(all(r["has_price"] for r in meta["pricing_rows"]))

        sessions = self.service.get_sessions("all", "all", limit=100)["items"]
        by_key = {(x["app"], x["session_id"]): x for x in sessions}
        self.assertAlmostEqual(by_key[("codex", "t1")]["cost_usd"], 0.5, places=9)
        self.assertEqual(by_key[("opencode", "s1")]["cost_status"], "mixed")
        self.assertAlmostEqual(by_key[("opencode", "s1")]["cost_usd"], 0.36 + 0.06045, places=9)

        # 新实例应从磁盘读回相同的设置。
        reloaded = TokenService(self.data_dir, adapters=self.adapters)
        self.assertEqual(reloaded.config["currency"], "USD")
        self.assertAlmostEqual(reloaded.get_overview("all", "all")["summary"]["cost_total_usd"], 1.1965924, places=9)

        with self.assertRaises(ValueError):
            self.service.save_settings({"currency": "EUR"})
        with self.assertRaises(ValueError):
            self.service.save_settings({"prices": {"bad": {"input": -3}}})
        self.assertEqual(self.service.config["currency"], "USD")

        # 只保留一项设置也应生效：清空某一模型的全部单价后它变为未定价。
        self.service.save_settings({"prices": {k: v for k, v in payload["prices"].items() if k != "custom-model"}})
        ov2 = self.service.get_overview("all", "all")
        self.assertEqual(ov2["summary"]["unpriced_models"], 1)
        self.assertEqual({m["model"]: m for m in ov2["models"]}["custom-model"]["cost_status"], "unpriced")

    def test_exports_all_kinds(self) -> None:
        import csv
        import io

        content_type, text, filename = self.service.export_data("csv", "events", "all", "all")
        self.assertEqual(content_type, "text/csv; charset=utf-8")
        self.assertEqual(filename, f"token-ledger-events-all-all-{TODAY.isoformat()}.csv")
        self.assertTrue(text.startswith("\ufeff"))
        rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
        self.assertEqual(len(rows), 1 + 10)
        headers = rows[0]
        self.assertIn("总Token", headers)
        self.assertIn("原始记录费用", headers)
        self.assertIn("原始费用币种", headers)
        total_idx = headers.index("总Token")
        self.assertEqual(sum(int(r[total_idx]) for r in rows[1:]), 1_911_150)
        cost_idx = headers.index("费用USD")
        recorded_idx = headers.index("原始记录费用")
        estimated_idx = headers.index("估算费用USD")
        m1_row = [r for r in rows[1:] if r[headers.index("会话ID")] == "s1" and r[headers.index("应用")] == "OpenCode" and r[total_idx] == "5350"][0]
        self.assertEqual(m1_row[cost_idx], "0.0")
        self.assertEqual(m1_row[recorded_idx], "0.0")
        self.assertEqual(m1_row[estimated_idx], "")

        for kind in ("daily", "models", "sessions"):
            ct, body, fn = self.service.export_data("csv", kind, "7d", "all")
            self.assertEqual(ct, "text/csv; charset=utf-8")
            self.assertTrue(body.startswith("\ufeff"))
            parsed = list(csv.reader(io.StringIO(body.lstrip("\ufeff"))))
            self.assertGreaterEqual(len(parsed), 2, kind)
            self.assertTrue(fn.startswith(f"token-ledger-{kind}-7d-all-"), fn)
        _, sessions_csv, _ = self.service.export_data("csv", "sessions", "all", "all")
        srows = list(csv.reader(io.StringIO(sessions_csv.lstrip("\ufeff"))))
        self.assertEqual(len(srows), 8)
        sidx = srows[0].index("会话ID")
        cidx = srows[0].index("已知费用USD")
        wb_row = [r for r in srows[1:] if r[sidx] == "s1" and r[srows[0].index("应用")] == "WorkBuddy"][0]
        self.assertNotEqual(wb_row[cidx], "")

        ct, js, fn = self.service.export_data("json", "snapshot", "30d", "codex")
        self.assertEqual(ct, "application/json; charset=utf-8")
        self.assertTrue(fn.endswith(".json"))
        snap = json.loads(js)
        self.assertEqual(snap["app_filter"], "codex")
        self.assertEqual(snap["summary"]["total_tokens"], 1_050_000)
        self.assertEqual(snap["sessions_total"], 2)
        self.assertEqual(len(snap["sessions_top"]), 2)
        self.assertEqual(snap["config"]["currency"], "CNY")
        self.assertIn("gpt-6.2-sol", snap["config"]["prices"])

        for bad in (("xml", "events", "all", "all"), ("csv", "unknown", "all", "all"), ("csv", "events", "1y", "all")):
            with self.assertRaises(ValueError):
                self.service.export_data(*bad)

    def test_codex_plan_type_surfaces_subscription_billing_notice(self) -> None:
        sub_root = self.root / "plan_case"
        fixtures = Fixtures(sub_root / "fixtures")
        sessions = fixtures.codex_path.parent / "sessions" / "2026" / "12" / "10"
        sessions.mkdir(parents=True)
        (sessions / "rollout-test.jsonl").write_text(
            '{"payload":{"type":"token_count","rate_limits":{"plan_type":"plus"}}}\n',
            encoding="utf-8",
        )
        svc = TokenService(sub_root / "data", adapters=[CodexAdapter(fixtures.codex_path)])
        svc.refresh()
        ov = svc.get_overview("all", "codex")
        self.assertEqual(ov["billing"]["subscription_apps"],
                         [{"app": "codex", "name": "Codex", "plan_type": "plus", "plan_label": "ChatGPT Plus"}])
        codex_q = next(q for q in ov["quality"] if q["app"] == "codex")
        self.assertTrue(any("订阅制" in n and "不是官方账单" in n for n in codex_q["notes"]))
        self.assertEqual(codex_q["extra"]["plan_type"], "plus")
        self.assertFalse(codex_q["extra"]["cost_is_official_bill"])

    def test_sources_remain_byte_identical(self) -> None:
        sources = [
            self.fixtures.opencode_path, self.fixtures.codex_path,
            self.fixtures.wb_home / "workbuddy.db", self.fixtures.wb_file_a, self.fixtures.wb_file_b,
        ]
        before = {str(p): sha256(p) for p in sources}
        self.service.refresh()
        self.service.get_overview("all", "all")
        self.service.get_sessions("all", "all")
        self.service.export_data("csv", "events", "all", "all")
        after = {str(p): sha256(p) for p in sources}
        self.assertEqual(before, after)
        self.assertEqual(sorted(p.name for p in self.fixtures.opencode_path.parent.iterdir()), ["opencode.db"])
        self.assertEqual(sorted(p.name for p in self.fixtures.codex_path.parent.iterdir()), ["state_5.sqlite"])


class HttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="token-ledger-http-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        fixtures = Fixtures(root / "fixtures")
        adapters = [
            OpenCodeAdapter(fixtures.opencode_path),
            CodexAdapter(fixtures.codex_path),
            WorkBuddyAdapter(home_dir=fixtures.wb_home),
        ]
        self.service = TokenService(root / "data", adapters=adapters)
        self.service.refresh()
        self.server = create_server(self.service, port=0)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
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

    def test_static_page_security_headers_and_no_external_urls(self) -> None:
        status, headers, raw = self.request("GET", "/")
        self.assertEqual(status, 200)
        html = raw.decode("utf-8")
        self.assertIn("Token 计费管理器", html)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertIn("小组件", html)
        self.assertIn("极简窗口", html)
        self.assertIn("单价 × Token = 费用", html)
        self.assertIn('rel="icon" type="image/svg+xml"', html)
        self.assertIn("data:image/svg+xml,", html)
        self.assertIn('id="ti-brand"', html)
        for sym in ("opencode", "codex", "workbuddy", "cherrystudio", "traework"):
            self.assertIn(f'id="ti-app-{sym}"', html)
        self.assertIn('id="appFilterIconUse"', html)
        self.assertIn("appGlyph", html)
        self.assertEqual(html.count('<symbol id="ti-'), 17)
        self.assertIn("default-src 'self'", headers["content-security-policy"])
        self.assertEqual(headers["x-frame-options"], "DENY")
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(headers["referrer-policy"], "no-referrer")

        status, _, _ = self.request("GET", "/favicon.ico")
        self.assertEqual(status, 204)
        status, headers, raw = self.request("GET", "/index.html")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])

    def test_host_header_is_enforced(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("GET", "/api/health", skip_host=True)
            conn.putheader("Host", "evil.example")
            conn.endheaders()
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 403)
            self.assertFalse(body["ok"])
        finally:
            conn.close()
        # 正常 Host 允许
        status, _, raw = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["ok"])

    def test_api_routes(self) -> None:
        status, _, raw = self.request("GET", "/api/meta")
        self.assertEqual(status, 200)
        meta = json.loads(raw)["meta"]
        self.assertEqual(meta["app"], "token-ledger")
        self.assertEqual([a["app"] for a in meta["apps"]], ["opencode", "codex", "workbuddy", "cherrystudio", "traework", "claudecode", "cline"])
        self.assertEqual(len(meta["pricing_rows"]), 7)
        self.assertEqual(len(meta["safety"]), 7)
        self.assertTrue(meta["billing"]["cost_is_reference"])
        self.assertFalse(meta["billing"]["is_official_bill"])

        status, _, raw = self.request("GET", "/api/overview?range=7d&app=codex")
        self.assertEqual(status, 200)
        ov = json.loads(raw)["overview"]
        self.assertEqual(ov["summary"]["total_tokens"], 1_050_000)
        self.assertEqual(ov["app_filter"], "codex")

        status, _, raw = self.request("GET", "/api/sessions?range=all&app=all&limit=2&offset=0")
        self.assertEqual(status, 200)
        sessions = json.loads(raw)["sessions"]
        self.assertEqual((sessions["total"], len(sessions["items"]), sessions["limit"]), (7, 2, 2))
        self.assertIn("priced_tokens", sessions["items"][0])

        for bad in ("/api/overview?range=3d", "/api/overview?app=antigravity",
                    "/api/sessions?limit=abc", "/api/sessions?range=bad"):
            status, _, raw = self.request("GET", bad)
            self.assertEqual(status, 400, bad)
            self.assertFalse(json.loads(raw)["ok"])
        for missing in ("/api/nope", "/nope", "/../server/app.py"):
            status, _, raw = self.request("GET", missing)
            self.assertEqual(status, 404, missing)
            self.assertFalse(json.loads(raw)["ok"])

    def test_exports_and_post_routes(self) -> None:
        status, headers, raw = self.request("GET", "/api/export?format=csv&kind=sessions&range=all&app=all")
        self.assertEqual(status, 200)
        self.assertIn("text/csv", headers["content-type"])
        self.assertIn("attachment; filename=\"token-ledger-sessions-all-all-", headers["content-disposition"])
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn("已知费用USD".encode("utf-8"), raw)

        status, headers, raw = self.request("GET", "/api/export?format=json&kind=snapshot&range=all&app=workbuddy")
        self.assertEqual(status, 200)
        snap = json.loads(raw.decode("utf-8"))
        self.assertEqual(snap["summary"]["total_tokens"], 3300)
        self.assertEqual(len(snap["sessions_top"]), 2)

        status, _, raw = self.request("POST", "/api/refresh", body={})
        self.assertEqual(status, 200)
        refresh = json.loads(raw)["refresh"]
        self.assertTrue(refresh["ok"])
        self.assertEqual([a["app"] for a in refresh["apps"]], ["opencode", "codex", "workbuddy"])

        # 保存设置 + 非法请求
        status, _, raw = self.request("POST", "/api/settings", body={"currency": "USD", "usd_to_cny": 7.0})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["config"]["currency"], "USD")
        status, _, raw = self.request("POST", "/api/settings", body={"currency": "EUR"})
        self.assertEqual(status, 400)
        self.assertFalse(json.loads(raw)["ok"])
        status, _, raw = self.request("POST", "/api/settings", body="{broken")
        self.assertEqual(status, 400)
        status, _, raw = self.request("POST", "/api/nope", body={})
        self.assertEqual(status, 404)
        status, _, raw = self.request("GET", "/api/export?format=xml&kind=events")
        self.assertEqual(status, 400)
        status, _, raw = self.request("GET", "/api/health")
        self.assertEqual(json.loads(raw)["ok"], True)
        self.assertIn("TokenLedger/", self.request("GET", "/api/health")[1]["server"])


class AdapterV18Tests(unittest.TestCase):
    def setUp(self) -> None:
        import shutil

        self.tmp = Path(tempfile.mkdtemp(prefix="token-ledger-v18-adapters-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def _claude_fixture(self) -> tuple[Path, Path, Path]:
        home = self.tmp / "home"
        projects = home / ".claude" / "projects" / "-work-myproj"
        projects.mkdir(parents=True, exist_ok=True)
        path = projects / "session-a.jsonl"
        lines = [
            {"type": "user", "sessionId": "sess-a", "timestamp": "2026-12-20T10:00:00Z", "cwd": "C:\\work\\myproj",
             "message": {"role": "user", "content": "TOP_SECRET_PROMPT_ALPHA"}},
            {"type": "assistant", "sessionId": "sess-a", "requestId": "req-1", "timestamp": "2026-12-20T10:00:01Z",
             "cwd": "C:\\work\\myproj", "isSidechain": False,
             "message": {"id": "msg_1", "role": "assistant", "model": "claude-sonnet-4-5-20250929",
                         "content": [{"type": "text", "text": "SECRET_REPLY_BETA"}],
                         "usage": {"input_tokens": 100, "cache_read_input_tokens": 50,
                                   "cache_creation_input_tokens": 20, "output_tokens": 30}}},
            {"type": "assistant", "sessionId": "sess-a", "requestId": "req-1", "timestamp": "2026-12-20T10:00:02Z",
             "cwd": "C:\\work\\myproj", "isSidechain": False,
             "message": {"id": "msg_1", "role": "assistant", "model": "claude-sonnet-4-5-20250929",
                         "usage": {"input_tokens": 100, "cache_read_input_tokens": 50,
                                   "cache_creation_input_tokens": 20, "output_tokens": 40}}},
            {"type": "assistant", "sessionId": "sess-a", "requestId": "req-2", "timestamp": "2026-12-20T10:00:03Z",
             "cwd": "C:\\work\\myproj", "isSidechain": True,
             "message": {"id": "msg_2", "role": "assistant", "model": "claude-haiku-4-5",
                         "usage": {"input_tokens": 10, "cache_read_input_tokens": 0,
                                   "cache_creation_input_tokens": 0, "output_tokens": 5}}},
            '{"type":"assistant","message":{"usage":{BROKEN}}',
        ]
        raw = "\n".join(line if isinstance(line, str) else json.dumps(line, ensure_ascii=False) for line in lines) + "\n"
        path.write_text(raw, encoding="utf-8")
        return home, projects, path

    def test_claudecode_adapter_stream_dedupe_privacy_and_cache(self) -> None:
        home, projects, path = self._claude_fixture()
        before = sha256(path)
        adapter = ClaudeCodeAdapter(home_dir=home)
        result = adapter.scan({})
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(result.events), 2)
        self.assertEqual(result.extra["duplicates_merged"], 1)
        self.assertEqual(result.extra["error_lines"], 1)
        self.assertEqual(result.extra["files_total"], 1)
        self.assertEqual(len(result.changed_files), 1)

        summarized = sorted((e.detail, e.input_tokens, e.cache_read_tokens, e.cache_write_tokens,
                             e.output_tokens, e.total_tokens, e.model, e.project, e.provider, e.measurement)
                            for e in result.events)
        self.assertEqual(summarized, [
            ("assistant_message", 100, 50, 20, 40, 210, "claude-sonnet-4-5-20250929", "myproj", "anthropic", "exact"),
            ("subagent", 10, 0, 0, 5, 15, "claude-haiku-4-5", "myproj", "anthropic", "exact"),
        ])
        rows_json = json.dumps([e.to_row(0) for e in result.events], ensure_ascii=False)
        self.assertNotIn("TOP_SECRET_PROMPT_ALPHA", rows_json)
        self.assertNotIn("SECRET_REPLY_BETA", rows_json)
        self.assertEqual(sha256(path), before)

        cache = {c["path"]: [c["mtime_ns"], c["size"]] for c in result.changed_files}
        again = adapter.scan({"files": cache})
        self.assertEqual(again.status, "ok")
        self.assertEqual(again.events, [])
        self.assertEqual(again.changed_files, [])
        self.assertEqual(again.extra["files_cached"], 1)
        self.assertFalse(again.extra["full_scan"])

        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "assistant", "sessionId": "sess-a", "requestId": "req-3",
                                 "timestamp": "2026-12-20T10:00:04Z", "cwd": "C:\\work\\myproj",
                                 "message": {"role": "assistant", "model": "claude-sonnet-4-5",
                                             "usage": {"input_tokens": 5, "output_tokens": 5}}}) + "\n")
        after_change = adapter.scan({"files": cache})
        self.assertEqual(len(after_change.events), 3)
        self.assertEqual(len(after_change.changed_files), 1)
        self.assertEqual(sum(e.total_tokens for e in after_change.events), 235)

        env_dir = self.tmp / "env-claude"
        env_projects = env_dir / "projects" / "p"
        env_projects.mkdir(parents=True, exist_ok=True)
        env_file = env_projects / "s.jsonl"
        env_file.write_text(json.dumps({"type": "assistant", "sessionId": "s-env", "requestId": "r-env",
                                        "timestamp": "2026-12-20T11:00:00Z",
                                        "message": {"role": "assistant", "model": "claude-sonnet-4-5",
                                                    "usage": {"input_tokens": 1, "output_tokens": 1}}}) + "\n",
                            encoding="utf-8")
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(env_dir)}):
            env_adapter = ClaudeCodeAdapter(home_dir=self.tmp / "other-home")
            self.assertEqual(env_adapter.projects_dir, env_dir / "projects")
            env_res = env_adapter.scan({})
            self.assertEqual(len(env_res.events), 1)
            self.assertEqual(env_res.events[0].total_tokens, 2)

    def test_cline_adapter_whitelist_extensions_cache_and_privacy(self) -> None:
        storage = self.tmp / "globalStorage"
        task_file = storage / "saoudrizwan.claude-dev" / "tasks" / "task-one" / "ui_messages.json"
        task_file.parent.mkdir(parents=True, exist_ok=True)
        payload = [
            {"say": "text", "text": "SECRET_PROMPT_ALPHA"},
            {"say": "api_req_started", "ts": 1766200000000,
             "text": json.dumps({"tokensIn": 100, "tokensOut": 50, "cacheReads": 20, "cacheWrites": 5,
                                 "cost": 1.25, "prompt": "SECRET_PROMPT_ALPHA",
                                 "completion": "SECRET_REPLY_BETA"})},
            {"say": "api_req_started", "ts": 1766200005000,
             "text": {"tokensIn": 10, "tokensOut": 5, "cacheReads": 0, "cacheWrites": 0}},
        ]
        task_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        roo_file = storage / "rooveterinaryinc.roo-cline" / "tasks" / "task-roo" / "ui_messages.json"
        roo_file.parent.mkdir(parents=True, exist_ok=True)
        roo_file.write_text(json.dumps([
            {"say": "api_req_started", "ts": 1766200010000,
             "text": json.dumps({"tokensIn": 7, "tokensOut": 3, "cacheReads": 0, "cacheWrites": 0, "cost": "0.5"})},
        ]), encoding="utf-8")

        before = sha256(task_file), sha256(roo_file)
        adapter = ClineAdapter(home_dir=self.tmp / "empty-home", storage_dir=storage)
        result = adapter.scan({})
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.extra["sources"], ["cline", "roo-code"])
        self.assertEqual(len(result.events), 3)
        by_key = {e.event_key: e for e in result.events}
        cline_events = sorted((e for e in result.events if e.detail == "cline"), key=lambda e: e.total_tokens)
        self.assertEqual([(e.input_tokens, e.output_tokens, e.cache_read_tokens, e.cache_write_tokens,
                           e.total_tokens, e.native_cost) for e in cline_events],
                         [(10, 5, 0, 0, 15, None), (100, 50, 20, 5, 175, 1.25)])
        self.assertEqual(cline_events[0].session_id, "task-one")
        self.assertEqual(cline_events[1].provider, "cline")
        roo = next(e for e in result.events if e.detail == "roo-code")
        self.assertEqual((roo.total_tokens, roo.native_cost, roo.session_id), (10, 0.5, "task-roo"))
        self.assertEqual(len(by_key), 3)
        rows_json = json.dumps([e.to_row(0) for e in result.events], ensure_ascii=False)
        self.assertNotIn("SECRET_PROMPT_ALPHA", rows_json)
        self.assertNotIn("SECRET_REPLY_BETA", rows_json)
        self.assertEqual((sha256(task_file), sha256(roo_file)), before)

        cache = {c["path"]: [c["mtime_ns"], c["size"]] for c in result.changed_files}
        again = adapter.scan({"files": cache})
        self.assertEqual(again.events, [])
        self.assertEqual(again.changed_files, [])
        self.assertEqual(again.extra["files_cached"], 2)
        self.assertFalse(again.extra["full_scan"])

        direct = self.tmp / "direct" / "kilocode.kilo-code" / "tasks" / "task-kilo"
        direct.mkdir(parents=True, exist_ok=True)
        (direct / "ui_messages.json").write_text(json.dumps([
            {"say": "api_req_started", "ts": 1766200020000,
             "text": {"tokensIn": 2, "tokensOut": 1, "cacheReads": 0, "cacheWrites": 0}},
        ]), encoding="utf-8")
        with unittest.mock.patch.dict(os.environ, {"CLINE_STORAGE_DIR": str(self.tmp / "direct")}):
            env_adapter = ClineAdapter(home_dir=self.tmp / "other-home")
            env_res = env_adapter.scan({})
            self.assertEqual(env_res.status, "ok")
            self.assertEqual(env_res.extra["sources"], ["kilo-code"])
            self.assertEqual(env_res.events[0].total_tokens, 3)


class PricingV18Tests(unittest.TestCase):
    def test_builtin_snapshot_meta_size_and_native_models(self) -> None:
        meta = builtin_price_meta()
        prices = builtin_litellm_prices()
        self.assertGreater(len(prices), 250)
        self.assertEqual(meta["count"], len(prices))
        self.assertEqual(meta["snapshot_date"], "2026-12-22")
        self.assertEqual(len(meta["source_commit"]), 40)
        self.assertEqual(meta["preset_count"], 43)
        self.assertLess((PROJECT_DIR / "core-rust" / "assets" / "builtin_prices.json").stat().st_size, 80 * 1024)

        lookup = build_price_lookup(DEFAULT_PRICE_PRESETS)
        for model in ("claude-sonnet-4-5", "claude-opus-4-7", "gemini-2.5-pro",
                      "gemini-3.5-flash", "deepseek-v4-flash", "glm-5.3", "kimi-k3", "qwen-max"):
            entry = resolve_model_entry(model, lookup)
            self.assertIsNotNone(entry, model)
        sonnet = resolve_model_entry("claude-sonnet-4-5", lookup)
        self.assertAlmostEqual(sonnet["input"], 3.0, places=6)
        self.assertAlmostEqual(sonnet["cache_read"], 0.3, places=6)
        self.assertAlmostEqual(sonnet["cache_write"], 3.75, places=6)
        self.assertAlmostEqual(sonnet["output"], 15.0, places=6)

    def test_safe_alias_normalization_never_strips_free(self) -> None:
        base = {
            "claude-3.7-sonnet": {"input": 3.0, "cache_read": 0.3, "cache_write": 3.75, "output": 15.0},
            "deepseek-v4-flash": {"input": 1.0, "cache_read": 0.1, "cache_write": 1.0, "output": 2.0},
            "gpt-6.2-sol": {"input": 2.0, "cache_read": 0.2, "cache_write": 2.0, "output": 8.0},
            "foo": {"input": 10.0, "cache_read": 1.0, "cache_write": 10.0, "output": 20.0},
        }
        lookup = build_price_lookup(base)
        self.assertIs(resolve_model_entry("claude-3-7-sonnet-20250219", lookup), lookup["claude-3.7-sonnet"])
        self.assertIs(resolve_model_entry("claude-3-7-sonnet-latest", lookup), lookup["claude-3.7-sonnet"])
        self.assertIs(resolve_model_entry("claude-3.7-sonnet@20250219", lookup), lookup["claude-3.7-sonnet"])
        self.assertIs(resolve_model_entry("openrouter:claude-3.7-sonnet", lookup), lookup["claude-3.7-sonnet"])
        self.assertIs(resolve_model_entry("openrouter/anthropic/claude-3.7-sonnet", lookup), lookup["claude-3.7-sonnet"])
        # 用户 config 最高优先级覆盖内置价
        self.assertAlmostEqual(lookup["gpt-6.2-sol"]["input"], 2.0)
        # free 后缀绝不被剥离成付费基础价
        self.assertIsNone(resolve_model_entry("deepseek-v4-flash:free", lookup))
        self.assertIsNone(resolve_model_entry("deepseek-v4-flash(free)", lookup))
        self.assertIsNone(resolve_model_entry("foo-free", lookup))
        self.assertIsNotNone(resolve_model_entry("openrouter:deepseek-v4-flash", lookup))
        self.assertIsNotNone(resolve_model_entry("deepseek-ai/DeepSeek-V4-Flash", lookup))
        free_cost, free_status = cost_for_event(
            {"model": "foo-free", "input_tokens": 1_000_000, "output_tokens": 1_000_000,
             "total_tokens": 2_000_000},
            lookup,
        )
        self.assertEqual((free_cost, free_status), (0.0, "estimated"))

    def test_free_model_detection_and_cost_semantics(self) -> None:
        positives = ("hy4-free", "deepseek-v4.1-flash-free", "deepseek-v4-flash(free)", "x:free",
                     "x_free", "foo（free）", "foo free", "free", "glm-5.3-flash-free-2026")
        negatives = ("freeform", "freedom", "carefree", "coffee", "freeware")
        for model in positives:
            self.assertTrue(is_free_model(model), model)
        for model in negatives:
            self.assertFalse(is_free_model(model), model)
        lookup = build_price_lookup(DEFAULT_PRICE_PRESETS)
        self.assertIsNotNone(effective_model_entry("x-preview-f-free", lookup))
        self.assertEqual(cost_for_event({"model": "x-preview-f-free", "input_tokens": 2_000_000,
                                         "total_tokens": 2_000_000}, lookup), (0.0, "estimated"))
        self.assertEqual(cost_for_event({"model": "hy4-free", "native_cost": 0.0, "native_cost_currency": "USD",
                                         "input_tokens": 100, "total_tokens": 100}, lookup), (0.0, "recorded"))
        # 记录费用优先保留（例如 Cherry 的 (free) 模型带有原始费用）
        cost, status = cost_for_event(
            {"model": "deepseek-v4.1-flash(free)", "native_cost": 11.221849,
             "native_cost_currency": "USD", "input_tokens": 100, "total_tokens": 100},
            lookup,
        )
        self.assertEqual(status, "recorded")
        self.assertAlmostEqual(cost, 11.221849)


class _StubAdapter:
    app = "opencode"

    def __init__(self) -> None:
        day = int(datetime.combine(TODAY, dtime(12, 0)).timestamp())

        def ev(key: str, session: str, model: str, tokens: int, *, native_cost=None) -> UsageEvent:
            return UsageEvent(event_key=key, app="opencode", source="stub", ts=day,
                              session_id=session, project="proj", model=model, provider="openai",
                              input_tokens=tokens, cache_read_tokens=0, cache_write_tokens=0,
                              output_tokens=0, reasoning_tokens=0, unknown_tokens=0,
                              total_tokens=tokens, calls=1, native_cost=native_cost,
                              native_cost_currency="USD", measurement="exact", detail="stub")

        self.events = [
            ev("paid-1", "s-paid", "gpt-6.2-sol", 1_000_000),
            ev("free-1", "s-free", "x-preview-f-free", 2_000_000),
            ev("free-2", "s-free-brand", "deepseek-v4.1-flash(free)", 500_000, native_cost=1.5),
        ]

    def scan(self, context=None) -> AppScanResult:
        return AppScanResult(app=self.app, status="ok", detail="stub", source_path="stub",
                             events=list(self.events))


class FreePolicyServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        import shutil

        self.tmp = Path(tempfile.mkdtemp(prefix="token-ledger-v18-free-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.svc = TokenService(self.tmp / "data", adapters=[_StubAdapter()])
        self.svc.refresh()

    def test_free_models_included_declared_and_toggle_excludes_without_data_loss(self) -> None:
        ov = self.svc.get_overview("all", "all")
        s = ov["summary"]
        self.assertTrue(s["free_included"])
        self.assertEqual(s["total_tokens"], 3_500_000)
        self.assertEqual(s["events"], 3)
        self.assertEqual(s["free_models"], 2)
        self.assertEqual(s["free_events"], 2)
        self.assertEqual(s["free_tokens"], 2_500_000)
        self.assertAlmostEqual(s["free_cost_usd"], 1.5, places=6)
        self.assertEqual(s["free_policy_notice"], FREE_MODEL_POLICY_NOTICE)
        self.assertTrue(ov["free_policy"]["included"])
        self.assertEqual(ov["free_policy"]["tokens"], 2_500_000)
        self.assertEqual(ov["apps"][0]["free_tokens"], 2_500_000)
        models = {m["model"]: m for m in ov["models"]}
        self.assertTrue(models["x-preview-f-free"]["is_free"])
        self.assertEqual(models["x-preview-f-free"]["cost_status"], "estimated")
        self.assertEqual(models["x-preview-f-free"]["cost_usd"], 0.0)
        self.assertEqual(models["deepseek-v4.1-flash(free)"]["cost_status"], "recorded")
        self.assertAlmostEqual(models["deepseek-v4.1-flash(free)"]["cost_usd"], 1.5, places=6)
        self.assertFalse(models["gpt-6.2-sol"]["is_free"])
        self.assertEqual(s["unpriced_models"], 0)

        saved = self.svc.save_settings({"include_free_models": False})
        self.assertFalse(saved["include_free_models"])
        self.assertFalse(self.svc.config["include_free_models"])
        off = self.svc.get_overview("all", "all")
        self.assertFalse(off["summary"]["free_included"])
        self.assertEqual(off["summary"]["total_tokens"], 1_000_000)
        self.assertEqual(off["summary"]["events"], 1)
        self.assertEqual(off["summary"]["free_tokens"], 2_500_000)
        self.assertFalse(off["free_policy"]["included"])
        self.assertEqual([m["model"] for m in off["models"]], ["gpt-6.2-sol"])
        self.assertEqual(off["apps"][0]["free_tokens"], 2_500_000)
        sessions_off = self.svc.get_sessions("all", "all", limit=100)
        self.assertEqual([item["session_id"] for item in sessions_off["items"]], ["s-paid"])
        _, csv_text, _ = self.svc.export_data("csv", "events", "all", "all")
        self.assertIn("gpt-6.2-sol", csv_text)
        self.assertNotIn("x-preview-f-free", csv_text)
        self.assertNotIn("deepseek-v4.1-flash(free)", csv_text)
        snapshot = json.loads(self.svc.export_snapshot("all", "all"))
        self.assertEqual(snapshot["summary"]["total_tokens"], 1_000_000)
        self.assertFalse(snapshot["config"]["include_free_models"])
        # 不删库：切回 true 立即恢复全部统计
        self.svc.save_settings({"include_free_models": True})
        restored = self.svc.get_overview("all", "all")
        self.assertEqual(restored["summary"]["total_tokens"], 3_500_000)
        self.assertEqual(restored["summary"]["events"], 3)
        self.assertEqual(len(self.svc.get_sessions("all", "all", limit=100)["items"]), 3)
        with self.assertRaises(ValueError):
            self.svc.save_settings({"include_free_models": "yes"})

    def test_config_default_and_persistence_for_free_toggle(self) -> None:
        data_dir = self.tmp / "cfg"
        cfg = load_config(data_dir)
        self.assertTrue(cfg["include_free_models"])
        cfg = save_config(data_dir, {"include_free_models": False}, cfg)
        self.assertFalse(cfg["include_free_models"])
        cfg = load_config(data_dir)
        self.assertFalse(cfg["include_free_models"])
        save_config(data_dir, {"include_free_models": True}, cfg)
        self.assertTrue(load_config(data_dir)["include_free_models"])


if __name__ == "__main__":
    unittest.main(verbosity=2)