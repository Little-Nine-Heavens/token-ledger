from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters import (
    APP_IDS,
    APP_META,
    AppScanResult,
    CherryStudioAdapter,
    ClaudeCodeAdapter,
    ClineAdapter,
    CodexAdapter,
    OpenCodeAdapter,
    TraeWorkAdapter,
    WorkBuddyAdapter,
    pretty_path,
)
from pricing import (
    FREE_MODEL_POLICY_NOTICE,
    PRICE_FIELDS,
    PRICE_FIELD_LABELS,
    PRICE_SNAPSHOT_DATE,
    build_price_lookup,
    builtin_price_meta,
    cache_savings_for_event,
    cost_for_event,
    effective_model_entry,
    is_free_model,
    load_config,
    resolve_model_entry,
    save_config,
)
from store import Store

VERSION = "1.8.0"
RANGE_KEYS = ("all", "90d", "30d", "7d", "today")
BILLING_REFERENCE_LABEL = "API 标价参考（非官方账单）"
BILLING_REFERENCE_NOTICE = (
    "页面费用按公开 API 单价快照折算，仅用于横向比较，不是厂商官方账单。"
    "订阅套餐（例如本地检测到的 Codex ChatGPT Plus）按套餐月费与官方额度计，"
    "不应把这里的参考金额当作实际扣款。"
)
TOKEN_FIELDS = (
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
    "unknown_tokens",
    "total_tokens",
    "calls",
)
COST_STATUS_LABELS = {
    "recorded": "已记录",
    "estimated": "已估算",
    "mixed": "记录 + 估算",
    "partial": "部分未定价",
    "unpriced": "未定价",
}


def discover_adapters() -> list[Any]:
    return [
        OpenCodeAdapter(),
        CodexAdapter(),
        WorkBuddyAdapter(),
        CherryStudioAdapter(),
        TraeWorkAdapter(),
        ClaudeCodeAdapter(),
        ClineAdapter(),
    ]


SNAPSHOT_APPS = ("workbuddy", "claudecode", "cline")


MODE_LABELS = {"exact": "逐条精确", "aggregate": "应用汇总", "unavailable": "安全未读取"}


def _mode_label(measurement: str) -> str:
    return MODE_LABELS.get(measurement, measurement)


def _zero_tokens() -> dict[str, int]:
    return {field: 0 for field in TOKEN_FIELDS}


def _range_bounds(range_key: str, today: date) -> tuple[str | None, str, str]:
    if range_key == "all":
        return None, today.isoformat(), "全部时间"
    if range_key == "today":
        return today.isoformat(), today.isoformat(), "今天"
    if range_key in ("7d", "30d", "90d"):
        days = int(range_key[:-1])
        start = today - timedelta(days=days - 1)
        return start.isoformat(), today.isoformat(), f"近 {days} 天"
    raise ValueError("不支持的时间范围")


def _cost_status_label(status: str) -> str:
    return COST_STATUS_LABELS.get(status, status)


def _cost_status(priced_tokens: int, unknown_tokens: int, recorded_tokens: int, estimated_tokens: int) -> str:
    if priced_tokens <= 0:
        return "unpriced"
    if unknown_tokens > 0:
        return "partial"
    if recorded_tokens > 0 and estimated_tokens > 0:
        return "mixed"
    if estimated_tokens > 0:
        return "estimated"
    return "recorded"


def _streaks(active_dates: set[str], today: date) -> tuple[int, int]:
    active = {d for d in active_dates if d and d <= today.isoformat()}
    longest = 0
    running = 0
    prev: date | None = None
    for day_str in sorted(active):
        try:
            current = date.fromisoformat(day_str)
        except ValueError:
            continue
        if prev is not None and (current - prev).days == 1:
            running += 1
        else:
            running = 1
        longest = max(longest, running)
        prev = current

    cursor = today if today.isoformat() in active else today - timedelta(days=1)
    current_streak = 0
    while cursor.isoformat() in active:
        current_streak += 1
        cursor -= timedelta(days=1)
    return current_streak, longest


def _fmt_ts(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


class TokenService:
    def __init__(self, data_dir: str | Path, adapters: list[Any] | None = None) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.data_dir / "usage.db")
        self._lock = threading.RLock()
        self.adapters = list(adapters) if adapters is not None else discover_adapters()
        self.config = load_config(self.data_dir)

    # ------------------------------------------------------------------ scan
    def _refresh_via_rust_core(self, rust_exe: str, started: float) -> dict[str, Any] | None:
        """可选：把扫描工作交给 Rust 核心（写同一套 usage.db），失败则回退 Python。"""
        exe_path = Path(rust_exe).expanduser()
        if not exe_path.exists() or not exe_path.is_file():
            return None
        cmd = [str(exe_path), "scan", "--data-dir", str(self.data_dir), "--home", str(Path.home())]
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=240,
                **kwargs,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        if not lines:
            return None
        try:
            payload = json.loads(lines[-1])
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict) or not payload.get("ok"):
            return None
        payload["core"] = "rust"
        payload.setdefault("elapsed_ms", int((time.time() - started) * 1000))
        payload.setdefault("apps", [])
        return payload

    def refresh(self) -> dict[str, Any]:
        with self._lock:
            started = time.time()
            now = int(started)
            rust_exe = os.environ.get("TOKEN_LEDGER_RUST_CORE", "").strip()
            if rust_exe:
                payload = self._refresh_via_rust_core(rust_exe, started)
                if payload is not None:
                    return payload
            results: list[dict[str, Any]] = []
            for adapter in self.adapters:
                app_id = str(getattr(adapter, "app", "unknown"))
                context: dict[str, Any] | None = None
                if app_id == "workbuddy":
                    # 旧版缓存（逐文件增量、可能残留被改写文件的旧 event_key）强制做一次全量重建；
                    # 之后只要文件无变化就复用缓存，有任何变化则全量重扫并原子替换。
                    if self.store.get_meta("workbuddy_full_sync") == "1":
                        context = {"files": self.store.get_file_cache(app_id)}
                elif app_id in ("claudecode", "cline"):
                    # 与 WorkBuddy 一致：文件无变化复用缓存，有任何增删改则全量重扫并原子替换。
                    context = {"files": self.store.get_file_cache(app_id)}
                elif app_id == "codex":
                    # rollout 逐文件解析缓存（只含 Token 数值与文件名元数据，位于本工具 data/）。
                    context = {"cache_path": str(self.data_dir / "codex_rollout_index.json")}
                try:
                    result = adapter.scan(context)
                except Exception as exc:  # 适配器异常不能拖垮其他应用
                    result = AppScanResult(
                        app=app_id,
                        status="error",
                        detail=f"扫描异常：{type(exc).__name__}: {exc}",
                        source_path="",
                    )
                if app_id in SNAPSHOT_APPS:
                    if result.status == "ok":
                        if result.changed_files:
                            self.store.replace_app_events(app_id, result.events, now)
                            self.store.mark_files(app_id, result.changed_files, now)
                            self.store.prune_file_cache(
                                app_id, [f.get("path", "") for f in result.changed_files]
                            )
                        if app_id == "workbuddy":
                            self.store.set_meta("workbuddy_full_sync", "1")
                elif app_id == "codex":
                    if result.status == "ok":
                        # Codex 以 rollout 逐次调用校准线程自身用量，fork 线程可能比线程表旧值小；
                        # 全量替换，避免旧缓存里被继承基线放大的事件无法被下调。
                        self.store.replace_app_events(app_id, result.events, now)
                    elif result.events:
                        self.store.upsert_events(result.events, now)
                    if result.changed_files:
                        self.store.mark_files(app_id, result.changed_files, now)
                else:
                    if result.events:
                        self.store.upsert_events(result.events, now)
                    if result.changed_files:
                        self.store.mark_files(app_id, result.changed_files, now)
                status_row = self.store.update_app_status(
                    app_id,
                    result.status,
                    result.detail,
                    result.source_path,
                    result.extra,
                    now,
                )
                results.append(
                    {
                        "app": app_id,
                        "name": APP_META.get(app_id, {}).get("name", app_id),
                        "status": result.status,
                        "detail": result.detail,
                        "events_scanned": len(result.events),
                        "records": status_row["records"],
                        "total_tokens": status_row["total_tokens"],
                        "changed_files": len(result.changed_files),
                    }
                )
            elapsed_ms = int((time.time() - started) * 1000)
            self.store.set_meta("last_scan", str(now))
            self.store.set_meta("last_scan_duration_ms", str(elapsed_ms))
            return {"ok": True, "core": "python", "elapsed_ms": elapsed_ms, "apps": results}

    # --------------------------------------------------------------- helpers
    def _enrich(self, events: list[dict[str, Any]], price_lookup: dict[str, dict[str, float | None]]) -> list[dict[str, Any]]:
        fx_rate = float(self.config.get("usd_to_cny") or 7.2)
        for event in events:
            cost, status = cost_for_event(event, price_lookup, fx_rate=fx_rate)
            event["cost_usd"] = cost
            event["cost_status"] = status
            event["cache_savings_usd"] = cache_savings_for_event(event, price_lookup)
        return events

    def _price_lookup(self) -> dict[str, dict[str, float | None]]:
        return build_price_lookup(self.config.get("prices") or {})

    def _include_free_models(self) -> bool:
        return bool(self.config.get("include_free_models", True))

    @staticmethod
    def _free_policy_stats(events: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        free_models: set[str] = set()
        free_events = 0
        free_tokens = 0
        free_cost = 0.0
        per_app: dict[str, dict[str, Any]] = {}
        for ev in events:
            if not is_free_model(ev.get("model")):
                continue
            aid = str(ev.get("app") or "")
            model = str(ev.get("model") or "未知模型")
            tokens = int(ev.get("total_tokens") or 0)
            free_models.add(model)
            free_events += 1
            free_tokens += tokens
            cost = ev.get("cost_usd")
            if cost is not None:
                free_cost += float(cost)
            bucket = per_app.setdefault(aid, {"models": set(), "events": 0, "tokens": 0, "cost_usd": 0.0})
            bucket["models"].add(model)
            bucket["events"] += 1
            bucket["tokens"] += tokens
            if cost is not None:
                bucket["cost_usd"] += float(cost)
        stats = {
            "free_models": len(free_models),
            "free_events": free_events,
            "free_tokens": free_tokens,
            "free_cost_usd": free_cost,
        }
        normalized_apps = {
            aid: {
                "free_models": len(bucket["models"]),
                "free_events": bucket["events"],
                "free_tokens": bucket["tokens"],
                "free_cost_usd": bucket["cost_usd"],
            }
            for aid, bucket in per_app.items()
        }
        return stats, normalized_apps

    def _apply_free_policy(
        self,
        events: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any], dict[str, dict[str, Any]]]:
        included = self._include_free_models()
        stats, per_app = self._free_policy_stats(events)
        stats["free_included"] = included
        stats["free_policy_notice"] = FREE_MODEL_POLICY_NOTICE
        policy = {
            "included": included,
            "label": "Free 模型计入统计" if included else "Free 模型不计入统计",
            "notice": FREE_MODEL_POLICY_NOTICE,
            "models": stats["free_models"],
            "events": stats["free_events"],
            "tokens": stats["free_tokens"],
            "cost_usd": stats["free_cost_usd"],
        }
        if included:
            return events, stats, policy, per_app
        filtered = [ev for ev in events if not is_free_model(ev.get("model"))]
        return filtered, stats, policy, per_app

    def _load_range(self, range_key: str, app: str) -> tuple[list[dict[str, Any]], str, str, str]:
        if range_key not in RANGE_KEYS:
            raise ValueError("不支持的时间范围")
        if app not in ("all",) + APP_IDS:
            raise ValueError("未知应用")
        today = date.today()
        start, end, label = _range_bounds(range_key, today)
        app_filter = None if app == "all" else app
        if range_key == "all":
            events = self.store.get_events(app=app_filter)
            if events:
                dates = [e["event_date"] for e in events]
                start = min(min(dates), today.isoformat())
                end = max(today.isoformat(), max(dates))
            else:
                start = end = today.isoformat()
        else:
            events = self.store.get_events(app=app_filter, start=start, end=end)
        assert start is not None
        return events, start, end, label

    # -------------------------------------------------------------- overview
    def get_overview(self, range_key: str = "all", app: str = "all") -> dict[str, Any]:
        raw_events, start, end, label = self._load_range(range_key, app)
        price_lookup = self._price_lookup()
        raw_events = self._enrich(raw_events, price_lookup)
        events, free_stats, free_policy, app_free = self._apply_free_policy(raw_events)
        app_filter = None if app == "all" else app
        selected_apps = [app] if app_filter else list(APP_IDS)
        statuses = self.store.get_app_statuses()

        totals = _zero_tokens()
        total_sessions: set[str] = set()
        total_models: set[str] = set()
        total_events = 0
        exact_tokens = 0
        aggregate_tokens = 0

        cost_known = 0.0
        cost_recorded = 0.0
        cost_estimated = 0.0
        cost_unknown_tokens = 0
        priced_tokens = 0
        recorded_tokens = 0
        estimated_tokens = 0
        cache_savings_usd = 0.0

        apps_data: dict[str, dict[str, Any]] = {}
        for aid in selected_apps:
            apps_data[aid] = {
                "totals": _zero_tokens(),
                "sessions": set(),
                "models": set(),
                "active_days": set(),
                "events": 0,
                "first_date": None,
                "last_date": None,
                "cost_usd": 0.0,
                "cost_recorded_usd": 0.0,
                "cost_estimated_usd": 0.0,
                "cost_unknown_tokens": 0,
                "priced_tokens": 0,
                "recorded_tokens": 0,
                "estimated_tokens": 0,
                "cache_savings_usd": 0.0,
            }

        models_data: dict[str, dict[str, Any]] = {}
        daily_map: dict[str, dict[str, Any]] = {}
        try:
            d0 = date.fromisoformat(start)
            d1 = date.fromisoformat(end)
        except ValueError:
            d0 = d1 = date.today()
        if d1 < d0:
            d1 = d0
        cursor = d0
        while cursor <= d1:
            key = cursor.isoformat()
            daily_map[key] = {
                "date": key,
                "total": 0,
                "calls": 0,
                "events": 0,
                "cost_usd": 0.0,
                "cost_unknown_tokens": 0,
                **{aid: 0 for aid in APP_IDS},
            }
            cursor += timedelta(days=1)

        for ev in events:
            aid = ev["app"]
            if aid not in apps_data:
                continue
            total_events += 1
            session_id = str(ev.get("session_id") or "")
            total_sessions.add(f"{aid}:{session_id}")
            model = str(ev.get("model") or "未知模型")
            total_models.add(model)
            ev_total = int(ev.get("total_tokens") or 0)
            if ev.get("measurement") == "aggregate":
                aggregate_tokens += ev_total
            else:
                exact_tokens += ev_total

            for field in TOKEN_FIELDS:
                val = int(ev.get(field) or 0)
                totals[field] += val
                apps_data[aid]["totals"][field] += val
            apps_data[aid]["sessions"].add(session_id)
            apps_data[aid]["models"].add(model)
            apps_data[aid]["events"] += 1
            apps_data[aid]["active_days"].add(ev["event_date"])
            apps_data[aid]["first_date"] = min(filter(None, [apps_data[aid]["first_date"], ev["event_date"]]))
            apps_data[aid]["last_date"] = max(filter(None, [apps_data[aid]["last_date"], ev["event_date"]]))

            if model not in models_data:
                models_data[model] = {
                    "totals": _zero_tokens(),
                    "sessions": set(),
                    "app_tokens": {},
                    "events": 0,
                    "first_date": ev["event_date"],
                    "last_date": ev["event_date"],
                    "cost_usd": 0.0,
                    "cost_recorded_usd": 0.0,
                    "cost_estimated_usd": 0.0,
                    "cost_unknown_tokens": 0,
                    "priced_tokens": 0,
                    "recorded_tokens": 0,
                    "estimated_tokens": 0,
                    "cache_savings_usd": 0.0,
                }
            md = models_data[model]
            for field in TOKEN_FIELDS:
                md["totals"][field] += int(ev.get(field) or 0)
            md["sessions"].add(session_id)
            md["app_tokens"][aid] = md["app_tokens"].get(aid, 0) + ev_total
            md["events"] += 1
            md["first_date"] = min(md["first_date"], ev["event_date"])
            md["last_date"] = max(md["last_date"], ev["event_date"])

            savings = float(ev.get("cache_savings_usd") or 0.0)
            if savings > 0:
                cache_savings_usd += savings
                apps_data[aid]["cache_savings_usd"] += savings
                md["cache_savings_usd"] += savings

            cost = ev.get("cost_usd")
            cstatus = ev.get("cost_status")
            if cost is None:
                cost_unknown_tokens += ev_total
                apps_data[aid]["cost_unknown_tokens"] += ev_total
                md["cost_unknown_tokens"] += ev_total
            else:
                cost_f = float(cost)
                cost_known += cost_f
                priced_tokens += ev_total
                apps_data[aid]["cost_usd"] += cost_f
                apps_data[aid]["priced_tokens"] += ev_total
                md["cost_usd"] += cost_f
                md["priced_tokens"] += ev_total
                if cstatus == "recorded":
                    cost_recorded += cost_f
                    recorded_tokens += ev_total
                    apps_data[aid]["cost_recorded_usd"] += cost_f
                    apps_data[aid]["recorded_tokens"] += ev_total
                    md["cost_recorded_usd"] += cost_f
                    md["recorded_tokens"] += ev_total
                else:
                    cost_estimated += cost_f
                    estimated_tokens += ev_total
                    apps_data[aid]["cost_estimated_usd"] += cost_f
                    apps_data[aid]["estimated_tokens"] += ev_total
                    md["cost_estimated_usd"] += cost_f
                    md["estimated_tokens"] += ev_total

            day = daily_map.get(ev["event_date"])
            if day is not None:
                day["total"] += ev_total
                day["calls"] += int(ev.get("calls") or 0)
                day["events"] += 1
                if aid in day:
                    day[aid] += ev_total
                if cost is not None:
                    day["cost_usd"] += float(cost)
                else:
                    day["cost_unknown_tokens"] += ev_total

        grand_total = totals["total_tokens"]
        apps_out: list[dict[str, Any]] = []
        for aid in selected_apps:
            ad = apps_data[aid]
            meta = APP_META[aid]
            st = statuses.get(aid, {})
            source_path = st.get("source_path") or meta["default_path"]
            app_total = ad["totals"]["total_tokens"]
            apps_out.append(
                {
                    "app": aid,
                    "name": meta["name"],
                    "color": meta["color"],
                    "soft": meta["soft"],
                    "tagline": meta["tagline"],
                    "measurement": meta["measurement"],
                    "notes": list(meta["notes"]),
                    "status": st.get("status", "not_found"),
                    "status_detail": st.get("detail", "尚未扫描"),
                    "extra": st.get("extra") or {},
                    "source_path": source_path,
                    "pretty_source_path": pretty_path(source_path),
                    "total_tokens": app_total,
                    "input_tokens": ad["totals"]["input_tokens"],
                    "cache_read_tokens": ad["totals"]["cache_read_tokens"],
                    "cache_write_tokens": ad["totals"]["cache_write_tokens"],
                    "cache_hit_rate_pct": (
                        ad["totals"]["cache_read_tokens"]
                        / (ad["totals"]["input_tokens"] + ad["totals"]["cache_read_tokens"])
                        * 100
                        if (ad["totals"]["input_tokens"] + ad["totals"]["cache_read_tokens"]) > 0
                        else 0.0
                    ),
                    "cache_savings_usd": ad["cache_savings_usd"],
                    "output_tokens": ad["totals"]["output_tokens"],
                    "reasoning_tokens": ad["totals"]["reasoning_tokens"],
                    "unknown_tokens": ad["totals"]["unknown_tokens"],
                    "calls": ad["totals"]["calls"],
                    "events": ad["events"],
                    "free_models": int((app_free.get(aid) or {}).get("free_models", 0)),
                    "free_events": int((app_free.get(aid) or {}).get("free_events", 0)),
                    "free_tokens": int((app_free.get(aid) or {}).get("free_tokens", 0)),
                    "free_cost_usd": float((app_free.get(aid) or {}).get("free_cost_usd", 0.0)),
                    "sessions": len(ad["sessions"]),
                    "models": len(ad["models"]),
                    "days": len(ad["active_days"]),
                    "first_date": ad["first_date"],
                    "last_date": ad["last_date"],
                    "share": (app_total / grand_total * 100) if grand_total else 0.0,
                    "cost_usd": ad["cost_usd"],
                    "cost_recorded_usd": ad["cost_recorded_usd"],
                    "cost_estimated_usd": ad["cost_estimated_usd"],
                    "cost_unknown_tokens": ad["cost_unknown_tokens"],
                    "priced_tokens": ad["priced_tokens"],
                    "priced_share": (ad["priced_tokens"] / app_total * 100) if app_total else 0.0,
                    "cost_status": _cost_status(
                        ad["priced_tokens"],
                        ad["cost_unknown_tokens"],
                        ad["recorded_tokens"],
                        ad["estimated_tokens"],
                    ),
                    "retained_history": st.get("status") in ("error", "not_found") and ad["events"] > 0,
                }
            )

        models_out: list[dict[str, Any]] = []
        for model, md in models_data.items():
            m_total = md["totals"]["total_tokens"]
            models_out.append(
                {
                    "model": model,
                    "is_free": is_free_model(model),
                    "total_tokens": m_total,
                    "input_tokens": md["totals"]["input_tokens"],
                    "cache_read_tokens": md["totals"]["cache_read_tokens"],
                    "cache_write_tokens": md["totals"]["cache_write_tokens"],
                    "output_tokens": md["totals"]["output_tokens"],
                    "reasoning_tokens": md["totals"]["reasoning_tokens"],
                    "unknown_tokens": md["totals"]["unknown_tokens"],
                    "calls": md["totals"]["calls"],
                    "events": md["events"],
                    "sessions": len(md["sessions"]),
                    "apps": [a for a in APP_IDS if a in md["app_tokens"]],
                    "app_tokens": md["app_tokens"],
                    "share": (m_total / grand_total * 100) if grand_total else 0.0,
                    "first_date": md["first_date"],
                    "last_date": md["last_date"],
                    "cost_usd": md["cost_usd"],
                    "cost_recorded_usd": md["cost_recorded_usd"],
                    "cost_estimated_usd": md["cost_estimated_usd"],
                    "cache_savings_usd": md["cache_savings_usd"],
                    "cost_unknown_tokens": md["cost_unknown_tokens"],
                    "priced_tokens": md["priced_tokens"],
                    "priced_share": (md["priced_tokens"] / m_total * 100) if m_total else 0.0,
                    "cost_share": (md["cost_usd"] / cost_known * 100) if cost_known > 0 else 0.0,
                    "avg_usd_per_million": (
                        md["cost_usd"] / md["priced_tokens"] * 1_000_000 if md["priced_tokens"] > 0 else None
                    ),
                    "cost_status": _cost_status(
                        md["priced_tokens"],
                        md["cost_unknown_tokens"],
                        md["recorded_tokens"],
                        md["estimated_tokens"],
                    ),
                }
            )
        models_out.sort(key=lambda x: (-x["total_tokens"], x["model"].lower()))

        daily = [daily_map[k] for k in sorted(daily_map)]
        active_days = sum(1 for d in daily if d["total"] > 0)
        peak = max(daily, key=lambda d: d["total"]) if daily else {"date": None, "total": 0}
        peak_day = {"date": peak["date"], "tokens": peak["total"]} if peak["total"] > 0 else {"date": None, "tokens": 0}

        # 连续活跃天数始终按当前筛选应用的全部历史计算，不随窗口截断。
        if range_key == "all":
            streak_events = events
        else:
            streak_events = self.store.get_events(app=app_filter)
            if not self._include_free_models():
                streak_events = [e for e in streak_events if not is_free_model(e.get("model"))]
        active_all = {e["event_date"] for e in streak_events if int(e.get("total_tokens") or 0) > 0}
        streak_current, streak_longest = _streaks(active_all, date.today())

        summary = {
            "total_tokens": grand_total,
            "input_tokens": totals["input_tokens"],
            "cache_read_tokens": totals["cache_read_tokens"],
            "cache_write_tokens": totals["cache_write_tokens"],
            "cache_hit_rate_pct": (
                totals["cache_read_tokens"] / (totals["input_tokens"] + totals["cache_read_tokens"]) * 100
                if (totals["input_tokens"] + totals["cache_read_tokens"]) > 0
                else 0.0
            ),
            "cache_savings_usd": cache_savings_usd,
            "output_tokens": totals["output_tokens"],
            "reasoning_tokens": totals["reasoning_tokens"],
            "unknown_tokens": totals["unknown_tokens"],
            "calls": totals["calls"],
            "events": total_events,
            "sessions": len(total_sessions),
            "models": len(total_models),
            "apps_used": sum(1 for aid in selected_apps if apps_data[aid]["totals"]["total_tokens"] > 0),
            "active_days": active_days,
            "streak_current": streak_current,
            "streak_longest": streak_longest,
            "avg_per_active_day": (grand_total / active_days) if active_days else 0,
            "avg_per_session": (grand_total / len(total_sessions)) if total_sessions else 0,
            "peak_day": peak_day,
            "exact_tokens": exact_tokens,
            "aggregate_tokens": aggregate_tokens,
            "cost_total_usd": cost_known,
            "cost_recorded_usd": cost_recorded,
            "cost_estimated_usd": cost_estimated,
            "cost_unknown_tokens": cost_unknown_tokens,
            "priced_tokens": priced_tokens,
            "priced_tokens_share": (priced_tokens / grand_total * 100) if grand_total else 0.0,
            "cost_coverage_pct": (priced_tokens / grand_total * 100) if grand_total else 0.0,
            "cost_status": _cost_status(priced_tokens, cost_unknown_tokens, recorded_tokens, estimated_tokens),
            "unpriced_models": sum(1 for m in models_out if m["cost_unknown_tokens"] > 0),
            "avg_usd_per_million": (cost_known / priced_tokens * 1_000_000) if priced_tokens > 0 else None,
            "cost_is_reference": True,
            "cost_basis": "api_list_price_reference",
            "free_included": free_stats["free_included"],
            "free_models": free_stats["free_models"],
            "free_events": free_stats["free_events"],
            "free_tokens": free_stats["free_tokens"],
            "free_cost_usd": free_stats["free_cost_usd"],
            "free_policy_notice": FREE_MODEL_POLICY_NOTICE,
        }

        subscription_apps: list[dict[str, Any]] = []
        for aid in selected_apps:
            extra = (statuses.get(aid) or {}).get("extra") or {}
            plan_type = str(extra.get("plan_type") or "").strip().lower()
            if aid == "codex" and plan_type:
                subscription_apps.append(
                    {
                        "app": aid,
                        "name": APP_META[aid]["name"],
                        "plan_type": plan_type,
                        "plan_label": extra.get("plan_label") or plan_type,
                    }
                )
        billing = {
            "cost_is_reference": True,
            "cost_basis": "api_list_price_reference",
            "is_official_bill": False,
            "label": BILLING_REFERENCE_LABEL,
            "notice": BILLING_REFERENCE_NOTICE,
            "subscription_apps": subscription_apps,
        }

        quality: list[dict[str, Any]] = []
        for aid in selected_apps:
            meta = APP_META[aid]
            st = statuses.get(aid, {})
            extra = st.get("extra") or {}
            notes = list(meta["notes"])
            if aid == "codex" and extra:
                notes.insert(
                    0,
                    f"{extra.get('threads_with_usage', '—')} 个有用量线程（共 {extra.get('threads_total', '—')} 个），"
                    f"其中 {extra.get('auto_threads', 0)} 个为自动审查或子代理线程。",
                )
                plan_type = extra.get("plan_type")
                if plan_type:
                    plan_label = extra.get("plan_label") or plan_type
                    notes.insert(
                        1,
                        f"本地 rollout 限流记录显示套餐：{plan_label}（订阅制）。"
                        "下方费用是按 API 标价折算的参考值，不是官方账单；套餐内实际按官方额度/月费计。",
                    )
            if aid == "workbuddy" and extra:
                if extra.get("duplicates_merged"):
                    notes.append(f"最近一次扫描合并了 {extra['duplicates_merged']} 条重复记录。")
                if extra.get("files_cached") and not extra.get("files_changed"):
                    notes.append("源文件无变化，本次直接复用本地缓存。")
            if aid == "cherrystudio" and extra.get("schema_ok"):
                notes.insert(
                    0,
                    f"最近一次扫描读取 {extra.get('rows_selected', 0)} 行 ai_usage_record，"
                    f"其中 {extra.get('recorded_cost_rows', 0)} 行带原始费用、"
                    f"{extra.get('unpriced_rows', 0)} 行无原始费用（按单价表估算），"
                    f"{extra.get('legacy_rows', 0)} 行为历史汇总行。",
                )
                if extra.get("cache_overflow_rows"):
                    notes.append(
                        f"{extra['cache_overflow_rows']} 条记录的缓存计数超过输入总量，已按 input 截断拆分。"
                    )
            if aid == "traework" and st.get("status") == "locked":
                notes.insert(0, "仅做文件头探测：0 次数据库查询、0 次联网、0 次进程内存读取。")
            quality.append(
                {
                    "app": aid,
                    "name": meta["name"],
                    "color": meta["color"],
                    "measurement": meta["measurement"],
                    "mode_label": _mode_label(meta["measurement"]),
                    "status": st.get("status", "not_found"),
                    "status_detail": st.get("detail", "尚未扫描"),
                    "notes": notes,
                    "extra": extra,
                }
            )

        # ---------- 计算与读取链路自检（用于界面展示，不修改任何数据）----------
        audit = self.store.integrity()
        audit_apps = {aid: audit["apps"].get(aid, {}) for aid in selected_apps}
        mismatch_rows = sum(int(x.get("mismatch_rows") or 0) for x in audit_apps.values())
        negative_rows = sum(int(x.get("negative_rows") or 0) for x in audit_apps.values())
        reasoning_bad_rows = sum(int(x.get("reasoning_gt_output_rows") or 0) for x in audit_apps.values())
        structure_total = (
            summary["input_tokens"] + summary["cache_read_tokens"] + summary["cache_write_tokens"]
            + summary["output_tokens"] + summary["unknown_tokens"]
        )
        apps_sum = sum(a["total_tokens"] for a in apps_out)
        models_sum = sum(m["total_tokens"] for m in models_out)
        daily_sum = sum(d["total"] for d in daily)
        cost_partition = priced_tokens + cost_unknown_tokens

        checks = [
            {
                "id": "row_math",
                "label": "逐条分项和 = 单条总量",
                "ok": mismatch_rows == 0 and negative_rows == 0 and reasoning_bad_rows == 0,
                "detail": (
                    f"不一致 {mismatch_rows} 行 · 负数 {negative_rows} 行 · 推理超输出 {reasoning_bad_rows} 行"
                ),
            },
            {
                "id": "structure",
                "label": "结构分项和 = 总 Token",
                "ok": structure_total == grand_total,
                "detail": f"{structure_total:,} vs {grand_total:,}",
            },
            {
                "id": "apps",
                "label": "应用合计 = 总 Token",
                "ok": apps_sum == grand_total,
                "detail": f"{apps_sum:,} vs {grand_total:,}",
            },
            {
                "id": "models",
                "label": "模型合计 = 总 Token",
                "ok": models_sum == grand_total,
                "detail": f"{models_sum:,} vs {grand_total:,}",
            },
            {
                "id": "daily",
                "label": "每日趋势合计 = 总 Token",
                "ok": daily_sum == grand_total,
                "detail": f"{daily_sum:,} vs {grand_total:,}",
            },
            {
                "id": "cost",
                "label": "已定价 + 未定价 = 总 Token",
                "ok": cost_partition == grand_total,
                "detail": f"{priced_tokens:,} + {cost_unknown_tokens:,} = {cost_partition:,}",
            },
        ]
        sources: list[dict[str, Any]] = []
        for aid in selected_apps:
            meta = APP_META[aid]
            st = statuses.get(aid, {})
            raw_path = str(st.get("source_path") or meta["default_path"])
            try:
                exists = Path(raw_path).expanduser().exists()
            except OSError:
                exists = False
            sources.append(
                {
                    "app": aid,
                    "name": meta["name"],
                    "status": st.get("status", "not_found"),
                    "source_path": raw_path,
                    "pretty_source_path": pretty_path(raw_path),
                    "exists": exists,
                    "records": int(st.get("records") or 0),
                    "total_tokens": int(st.get("total_tokens") or 0),
                    "read_only": True,
                    "measurement": meta["measurement"],
                    "detail": st.get("detail", "尚未扫描"),
                    "updated_at": st.get("updated_at"),
                }
            )
        integrity = {
            "ok": all(c["ok"] for c in checks),
            "checks": checks,
            "sources": sources,
            "row_mismatch_rows": mismatch_rows,
            "negative_rows": negative_rows,
            "reasoning_gt_output_rows": reasoning_bad_rows,
            "verified_at": int(time.time()),
        }

        last_scan = self.store.get_meta("last_scan")
        return {
            "generated_at": int(time.time()),
            "last_scan": int(last_scan) if last_scan and last_scan.isdigit() else None,
            "range": {"key": range_key, "label": label, "start": start, "end": end, "days": len(daily)},
            "app_filter": app,
            "summary": summary,
            "billing": billing,
            "free_policy": free_policy,
            "daily": daily,
            "apps": apps_out,
            "models": models_out,
            "quality": quality,
            "integrity": integrity,
        }

    # -------------------------------------------------------------- sessions
    def get_sessions(
        self,
        range_key: str = "all",
        app: str = "all",
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        try:
            limit = int(limit)
            offset = int(offset)
        except (TypeError, ValueError):
            raise ValueError("分页参数不是有效数字")
        limit = max(1, min(limit, 1000))
        offset = max(0, offset)
        events, start, end, label = self._load_range(range_key, app)
        events = self._enrich(events, self._price_lookup())
        if not self._include_free_models():
            events = [ev for ev in events if not is_free_model(ev.get("model"))]

        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for ev in events:
            aid = ev["app"]
            sid = str(ev.get("session_id") or "")
            key = (aid, sid)
            if key not in groups:
                groups[key] = {
                    "app": aid,
                    "session_id": sid,
                    "project": None,
                    "projects": Counter(),
                    "first_ts": ev["ts"],
                    "last_ts": ev["ts"],
                    "totals": _zero_tokens(),
                    "models": Counter(),
                    "events": 0,
                    "measurements": set(),
                    "cost_usd": 0.0,
                    "cost_recorded_usd": 0.0,
                    "cost_estimated_usd": 0.0,
                    "cost_unknown_tokens": 0,
                    "priced_tokens": 0,
                    "recorded_tokens": 0,
                    "estimated_tokens": 0,
                }
            g = groups[key]
            g["first_ts"] = min(g["first_ts"], ev["ts"])
            g["last_ts"] = max(g["last_ts"], ev["ts"])
            g["events"] += 1
            g["measurements"].add(ev.get("measurement") or "exact")
            if ev.get("project"):
                g["projects"][str(ev["project"])] += 1
            model = str(ev.get("model") or "未知模型")
            ev_total = int(ev.get("total_tokens") or 0)
            g["models"][model] += ev_total
            for field in TOKEN_FIELDS:
                g["totals"][field] += int(ev.get(field) or 0)
            cost = ev.get("cost_usd")
            if cost is None:
                g["cost_unknown_tokens"] += ev_total
            else:
                cost_f = float(cost)
                g["cost_usd"] += cost_f
                g["priced_tokens"] += ev_total
                if ev.get("cost_status") == "recorded":
                    g["cost_recorded_usd"] += cost_f
                    g["recorded_tokens"] += ev_total
                else:
                    g["cost_estimated_usd"] += cost_f
                    g["estimated_tokens"] += ev_total

        sessions: list[dict[str, Any]] = []
        for g in groups.values():
            models_sorted = [m for m, _ in sorted(g["models"].items(), key=lambda kv: (-kv[1], kv[0].lower()))]
            project = g["projects"].most_common(1)[0][0] if g["projects"] else None
            measurements = g["measurements"]
            if measurements == {"aggregate"}:
                measurement = "aggregate"
            elif measurements == {"exact"}:
                measurement = "exact"
            else:
                measurement = "mixed"
            sessions.append(
                {
                    "app": g["app"],
                    "name": APP_META.get(g["app"], {}).get("name", g["app"]),
                    "session_id": g["session_id"],
                    "project": project,
                    "first_ts": g["first_ts"],
                    "last_ts": g["last_ts"],
                    "models": models_sorted,
                    "primary_model": models_sorted[0] if models_sorted else "未知模型",
                    "total_tokens": g["totals"]["total_tokens"],
                    "input_tokens": g["totals"]["input_tokens"],
                    "cache_read_tokens": g["totals"]["cache_read_tokens"],
                    "cache_write_tokens": g["totals"]["cache_write_tokens"],
                    "output_tokens": g["totals"]["output_tokens"],
                    "unknown_tokens": g["totals"]["unknown_tokens"],
                    "calls": g["totals"]["calls"],
                    "events": g["events"],
                    "measurement": measurement,
                    "cost_usd": g["cost_usd"],
                    "cost_recorded_usd": g["cost_recorded_usd"],
                    "cost_estimated_usd": g["cost_estimated_usd"],
                    "cost_unknown_tokens": g["cost_unknown_tokens"],
                    "priced_tokens": g["priced_tokens"],
                    "cost_status": _cost_status(
                        g["priced_tokens"],
                        g["cost_unknown_tokens"],
                        g["recorded_tokens"],
                        g["estimated_tokens"],
                    ),
                }
            )
        sessions.sort(key=lambda s: (-s["last_ts"], -s["total_tokens"], s["app"], s["session_id"]))
        total = len(sessions)
        page = sessions[offset: offset + limit]
        return {
            "range": {"key": range_key, "label": label, "start": start, "end": end},
            "app_filter": app,
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": page,
        }

    # ------------------------------------------------------------------ meta
    def get_meta(self) -> dict[str, Any]:
        statuses = self.store.get_app_statuses()
        apps: list[dict[str, Any]] = []
        for aid in APP_IDS:
            meta = APP_META[aid]
            st = statuses.get(aid, {})
            source_path = st.get("source_path") or meta["default_path"]
            apps.append(
                {
                    "app": aid,
                    "name": meta["name"],
                    "color": meta["color"],
                    "soft": meta["soft"],
                    "tagline": meta["tagline"],
                    "measurement": meta["measurement"],
                    "mode_label": _mode_label(meta["measurement"]),
                    "notes": list(meta["notes"]),
                    "default_path": meta["default_path"],
                    "source_path": source_path,
                    "pretty_source_path": pretty_path(source_path),
                    "status": st.get("status", "not_found"),
                    "detail": st.get("detail", "尚未扫描"),
                    "records": int(st.get("records") or 0),
                    "total_tokens": int(st.get("total_tokens") or 0),
                    "sessions": int(st.get("sessions") or 0),
                    "models": int(st.get("models") or 0),
                    "first_date": st.get("first_date"),
                    "last_date": st.get("last_date"),
                    "extra": st.get("extra") or {},
                    "updated_at": st.get("updated_at"),
                }
            )

        stored_prices = self.config.get("prices") or {}
        price_lookup = build_price_lookup(stored_prices)
        pricing_rows: list[dict[str, Any]] = []
        for row in self.store.model_totals():
            entry = effective_model_entry(str(row["model"]), price_lookup)
            pricing_rows.append(
                {
                    "model": row["model"],
                    "is_free": is_free_model(row["model"]),
                    "total_tokens": row["total_tokens"],
                    "events": row["events"],
                    "calls": row["calls"],
                    "apps": row["apps"],
                    "has_price": entry is not None,
                    "price": {field: (entry or {}).get(field) for field in PRICE_FIELDS},
                }
            )

        last_scan = self.store.get_meta("last_scan")
        duration = self.store.get_meta("last_scan_duration_ms")
        db_files = [self.data_dir / "usage.db", self.data_dir / "usage.db-wal"]
        db_size = 0
        for f in db_files:
            try:
                db_size += f.stat().st_size
            except OSError:
                pass

        return {
            "app": "token-ledger",
            "version": VERSION,
            "billing": {
                "cost_is_reference": True,
                "cost_basis": "api_list_price_reference",
                "is_official_bill": False,
                "label": BILLING_REFERENCE_LABEL,
                "notice": BILLING_REFERENCE_NOTICE,
            },
            "generated_at": int(time.time()),
            "last_scan": int(last_scan) if last_scan and last_scan.isdigit() else None,
            "last_scan_duration_ms": int(duration) if duration and duration.isdigit() else None,
            "event_count": self.store.event_count(),
            "cache_db_bytes": db_size,
            "apps": apps,
            "config": {
                "currency": self.config.get("currency", "CNY"),
                "usd_to_cny": self.config.get("usd_to_cny", 7.2),
                "prices": stored_prices,
                "price_snapshot_date": self.config.get("price_snapshot_date", PRICE_SNAPSHOT_DATE),
                "codex_official_tokens": self.config.get("codex_official_tokens"),
                "include_free_models": self._include_free_models(),
            },
            "price_fields": [{"key": k, "label": PRICE_FIELD_LABELS[k]} for k in PRICE_FIELDS],
            "pricing_rows": pricing_rows,
            "price_snapshot": builtin_price_meta(),
            "free_policy": {
                "included": self._include_free_models(),
                "label": "Free 模型计入统计" if self._include_free_models() else "Free 模型不计入统计",
                "notice": FREE_MODEL_POLICY_NOTICE,
            },
            "ranges": [
                {"key": "all", "label": "全部"},
                {"key": "90d", "label": "90 天"},
                {"key": "30d", "label": "30 天"},
                {"key": "7d", "label": "7 天"},
                {"key": "today", "label": "今天"},
            ],
            "safety": [
                "只读本地日志与数据库，不写入 OpenCode、Codex、WorkBuddy、Cherry Studio、Claude Code、Cline 系或 TraeWork CN 目录。",
                "不读取 auth.json、Cookie、Local Storage、api_key_*、Cherry Studio 凭据或任何登录凭据。",
                "不调用厂商接口，不查询在线额度，不挂代理，不注入 Hook。",
                "只提取 Token、模型、时间、会话 ID、来源/项目名与费用字段；Claude Code 只读取 message.usage，Cline 系只读取 api_req_started 的 Token/费用白名单数值；不提取、不保存、不展示提示词和回复正文。",
                "TraeWork CN 本地数据库为加密格式：不读取进程内存、不提取密钥、不破解数据库，仅做文件头探测并安全跳过。",
                "费用列是公开 API 标价参考值，不是官方账单；订阅套餐以月费和官方额度为准。",
                "服务只监听 127.0.0.1，页面不加载任何外部 CDN、字体或脚本。",
            ],
        }

    def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.config = save_config(self.data_dir, payload, self.config)
            return {
                "currency": self.config["currency"],
                "usd_to_cny": self.config["usd_to_cny"],
                "prices": self.config["prices"],
                "price_snapshot_date": self.config.get("price_snapshot_date", PRICE_SNAPSHOT_DATE),
                "codex_official_tokens": self.config.get("codex_official_tokens"),
                "include_free_models": self._include_free_models(),
            }

    # --------------------------------------------------------------- exports
    @staticmethod
    def _csv_text(headers: list[str], rows: list[list[Any]]) -> str:
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(headers)
        writer.writerows(rows)
        return "\ufeff" + buf.getvalue()

    def _cost_columns(self, ev: dict[str, Any]) -> tuple[Any, str, Any, Any, str]:
        status = str(ev.get("cost_status") or "unpriced")
        cost = ev.get("cost_usd")
        currency = str(ev.get("native_cost_currency") or "USD").upper()
        if cost is None:
            return "", "", "", "", _cost_status_label(status)
        if status == "recorded":
            return (
                round(float(ev.get("native_cost") or 0.0), 8),
                currency,
                "",
                round(float(cost), 8),
                _cost_status_label(status),
            )
        return "", "", round(float(cost), 8), round(float(cost), 8), _cost_status_label(status)

    def export_data(self, fmt: str, kind: str, range_key: str = "all", app: str = "all") -> tuple[str, str, str]:
        fmt = (fmt or "").lower()
        kind = (kind or "").lower()
        if fmt not in ("csv", "json"):
            raise ValueError("导出格式只支持 csv 或 json")
        if fmt == "json":
            content = self.export_snapshot(range_key, app)
            filename = f"token-ledger-snapshot-{range_key}-{app}-{date.today().isoformat()}.json"
            return "application/json; charset=utf-8", content, filename

        if kind == "events":
            events, start, end, _ = self._load_range(range_key, app)
            events = self._enrich(events, self._price_lookup())
            if not self._include_free_models():
                events = [ev for ev in events if not is_free_model(ev.get("model"))]
            headers = [
                "日期", "时间", "应用", "模型", "提供商", "项目", "会话ID",
                "输入_未缓存Token", "缓存读取Token", "缓存写入Token", "输出Token", "其中推理Token",
                "未拆分Token", "总Token", "调用或记录", "口径", "费用状态",
                "费用USD", "原始记录费用", "原始费用币种", "估算费用USD",
            ]
            rows = []
            for ev in events:
                native_c, native_cur, est_c, cost_c, label = self._cost_columns(ev)
                rows.append(
                    [
                        ev["event_date"],
                        _fmt_ts(ev["ts"]),
                        APP_META.get(ev["app"], {}).get("name", ev["app"]),
                        ev["model"],
                        ev.get("provider") or "",
                        ev.get("project") or "",
                        ev.get("session_id") or "",
                        ev["input_tokens"],
                        ev["cache_read_tokens"],
                        ev["cache_write_tokens"],
                        ev["output_tokens"],
                        ev["reasoning_tokens"],
                        ev["unknown_tokens"],
                        ev["total_tokens"],
                        ev["calls"],
                        "逐条精确" if ev.get("measurement") == "exact" else _mode_label(str(ev.get("measurement") or "")),
                        label,
                        cost_c,
                        native_c,
                        native_cur,
                        est_c,
                    ]
                )
            filename = f"token-ledger-events-{range_key}-{app}-{date.today().isoformat()}.csv"
            return "text/csv; charset=utf-8", self._csv_text(headers, rows), filename

        if kind == "daily":
            overview = self.get_overview(range_key, app)
            headers = (
                ["日期", "总Token"]
                + [APP_META[aid]["name"] for aid in APP_IDS]
                + ["调用或记录", "记录数", "已知费用USD", "未定价Token"]
            )
            rows = [
                [
                    d["date"], d["total"],
                    *[d.get(aid, 0) for aid in APP_IDS],
                    d["calls"], d["events"], round(float(d.get("cost_usd") or 0), 6), d.get("cost_unknown_tokens") or 0,
                ]
                for d in overview["daily"]
            ]
            filename = f"token-ledger-daily-{range_key}-{app}-{date.today().isoformat()}.csv"
            return "text/csv; charset=utf-8", self._csv_text(headers, rows), filename

        if kind == "models":
            overview = self.get_overview(range_key, app)
            headers = [
                "排名", "模型", "应用", "总Token", "占比%", "输入_未缓存Token", "缓存读取Token",
                "缓存写入Token", "输出Token", "其中推理Token", "未拆分Token", "调用或记录",
                "响应记录数", "已知费用USD", "费用占比%", "已定价Token", "均价USD每百万", "未定价Token", "费用状态",
            ]
            rows = []
            for idx, m in enumerate(overview["models"], 1):
                rows.append(
                    [
                        idx,
                        m["model"],
                        " / ".join(APP_META.get(a, {}).get("name", a) for a in m["apps"]),
                        m["total_tokens"],
                        round(m["share"], 4),
                        m["input_tokens"],
                        m["cache_read_tokens"],
                        m["cache_write_tokens"],
                        m["output_tokens"],
                        m["reasoning_tokens"],
                        m["unknown_tokens"],
                        m["calls"],
                        m["events"],
                        round(m["cost_usd"], 8) if m["cost_usd"] else (0 if m["priced_tokens"] else ""),
                        round(m.get("cost_share", 0.0), 4),
                        m["priced_tokens"],
                        round(m["avg_usd_per_million"], 6) if m.get("avg_usd_per_million") is not None else "",
                        m["cost_unknown_tokens"],
                        _cost_status_label(m["cost_status"]),
                    ]
                )
            filename = f"token-ledger-models-{range_key}-{app}-{date.today().isoformat()}.csv"
            return "text/csv; charset=utf-8", self._csv_text(headers, rows), filename

        if kind == "sessions":
            data = self.get_sessions(range_key, app, limit=1000, offset=0)
            headers = [
                "应用", "项目", "会话ID", "主要模型", "全部模型", "首次时间", "最近时间",
                "总Token", "调用或记录", "记录数", "口径", "已知费用USD", "未定价Token", "费用状态",
            ]
            rows = []
            for s in data["items"]:
                rows.append(
                    [
                        APP_META.get(s["app"], {}).get("name", s["app"]),
                        s.get("project") or "",
                        s["session_id"],
                        s["primary_model"],
                        " / ".join(s["models"]),
                        _fmt_ts(s["first_ts"]),
                        _fmt_ts(s["last_ts"]),
                        s["total_tokens"],
                        s["calls"],
                        s["events"],
                        {"exact": "逐条精确", "aggregate": "应用汇总", "mixed": "混合"}.get(s["measurement"], s["measurement"]),
                        round(s["cost_usd"], 8) if s["cost_usd"] else (0 if s["priced_tokens"] else ""),
                        s["cost_unknown_tokens"],
                        _cost_status_label(s["cost_status"]),
                    ]
                )
            filename = f"token-ledger-sessions-{range_key}-{app}-{date.today().isoformat()}.csv"
            return "text/csv; charset=utf-8", self._csv_text(headers, rows), filename

        raise ValueError("不支持的导出类型")

    def export_snapshot(self, range_key: str, app: str) -> str:
        overview = self.get_overview(range_key, app)
        sessions = self.get_sessions(range_key, app, limit=500, offset=0)
        payload = {
            "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "app": "token-ledger",
            "version": VERSION,
            "range": overview["range"],
            "app_filter": app,
            "config": {
                "currency": self.config.get("currency", "CNY"),
                "usd_to_cny": self.config.get("usd_to_cny", 7.2),
                "price_snapshot_date": self.config.get("price_snapshot_date", PRICE_SNAPSHOT_DATE),
                "prices": self.config.get("prices") or {},
                "codex_official_tokens": self.config.get("codex_official_tokens"),
                "include_free_models": self._include_free_models(),
            },
            "summary": overview["summary"],
            "daily": overview["daily"],
            "apps": overview["apps"],
            "models": overview["models"],
            "quality": overview["quality"],
            "integrity": overview["integrity"],
            "sessions_total": sessions["total"],
            "sessions_top": sessions["items"],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)