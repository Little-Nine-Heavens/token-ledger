from __future__ import annotations

import math
import os
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

from .base import (
    AppScanResult,
    UsageEvent,
    normalize_epoch,
    reconcile_total,
    safe_int,
    sqlite_ro,
    table_columns,
)


class CherryStudioAdapter:
    """Cherry Studio 只读适配器。

    只查询 ai_usage_record 的用量白名单列；绝不 SELECT api_key_*、消息正文、
    配置或凭据相关列。Chat / Agent SDK / 历史汇总记录都来自同一张不可变账本表。
    """

    app = "cherrystudio"

    def __init__(self, db_path: str | Path | None = None) -> None:
        env_path = os.environ.get("CHERRYSTUDIO_DB")
        if db_path:
            self.db_path = Path(db_path).expanduser()
        elif env_path:
            self.db_path = Path(env_path).expanduser()
        else:
            candidates: list[Path] = []
            appdata = os.environ.get("APPDATA")
            if appdata:
                candidates.append(Path(appdata) / "CherryStudio" / "Data" / "cherrystudio.sqlite")
            candidates.extend(
                [
                    Path.home() / ".config" / "CherryStudio" / "Data" / "cherrystudio.sqlite",
                    Path.home() / "Library" / "Application Support" / "CherryStudio" / "Data" / "cherrystudio.sqlite",
                ]
            )
            self.db_path = next((p for p in candidates if p.exists()), candidates[0])

    @staticmethod
    def _select_expr(columns: set[str], wanted: str) -> str:
        return wanted if wanted in columns else f"NULL AS {wanted}"

    def scan(self, context: dict[str, Any] | None = None) -> AppScanResult:
        source = str(self.db_path)
        if not self.db_path.exists():
            return AppScanResult(
                app=self.app,
                status="not_found",
                detail="未找到 Cherry Studio 本地数据库",
                source_path=source,
            )

        con: sqlite3.Connection | None = None
        try:
            con = sqlite_ro(self.db_path)
            cols = table_columns(con, "ai_usage_record")
            if not cols:
                return AppScanResult(
                    app=self.app,
                    status="unsupported",
                    detail="Cherry Studio 数据库中尚无 ai_usage_record 表（版本较旧或尚未产生用量）",
                    source_path=source,
                    extra={"schema_ok": False},
                )

            required = {
                "id",
                "record_kind",
                "request_count",
                "message_kind",
                "message_id",
                "provider_id",
                "provider_name",
                "model_id",
                "model_name",
                "input_tokens",
                "output_tokens",
                "total_tokens",
                "reasoning_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "cost",
                "cost_currency",
                "created_at",
            }
            missing = sorted(required - cols)
            if missing:
                return AppScanResult(
                    app=self.app,
                    status="error",
                    detail="Cherry Studio 数据库结构不匹配：ai_usage_record 缺少字段 " + ", ".join(missing),
                    source_path=source,
                    extra={"schema_ok": False, "missing_columns": missing},
                )

            wanted = [
                "id",
                "request_id",
                "record_kind",
                "request_count",
                "message_kind",
                "message_id",
                "provider_id",
                "provider_name",
                "model_id",
                "model_name",
                "source_type",
                "source_id",
                "source_name",
                "input_tokens",
                "output_tokens",
                "total_tokens",
                "reasoning_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "cost",
                "cost_currency",
                "cost_source",
                "created_at",
            ]
            select_sql = ", ".join(self._select_expr(cols, c) for c in wanted)
            rows_total = int(con.execute("SELECT COUNT(*) FROM ai_usage_record").fetchone()[0])
            rows = con.execute(
                f"SELECT {select_sql} FROM ai_usage_record "
                "WHERE record_kind IN ('invocation', 'legacy-aggregate') "
                "ORDER BY created_at ASC, id ASC"
            ).fetchall()

            events: list[UsageEvent] = []
            skipped_zero = 0
            skipped_time = 0
            cache_overflow = 0
            legacy_rows = 0
            recorded_rows = 0
            unpriced_rows = 0
            kinds: Counter[str] = Counter()
            currencies: Counter[str] = Counter()

            for row in rows:
                record_kind = str(row["record_kind"] or "invocation")
                if record_kind not in ("invocation", "legacy-aggregate"):
                    continue
                input_all = safe_int(row["input_tokens"])
                output_tokens = safe_int(row["output_tokens"])
                raw_cache_read = safe_int(row["cache_read_tokens"])
                raw_cache_write = safe_int(row["cache_write_tokens"])
                # Cherry Studio 的 input_tokens 是含缓存的输入总量；拆分时避免超过 input。
                cache_write = min(raw_cache_write, input_all)
                cache_read = min(raw_cache_read, input_all - cache_write)
                if raw_cache_read + raw_cache_write > input_all:
                    cache_overflow += 1
                uncached_input = max(0, input_all - cache_write - cache_read)
                reasoning = min(safe_int(row["reasoning_tokens"]), output_tokens)

                components = uncached_input + cache_read + cache_write + output_tokens
                source_total = safe_int(row["total_tokens"]) or (input_all + output_tokens)
                total_tokens, unknown_tokens = reconcile_total(components, source_total)
                if total_tokens <= 0:
                    skipped_zero += 1
                    continue

                ts = normalize_epoch(row["created_at"])
                if ts <= 0:
                    skipped_time += 1
                    continue

                raw_cost = row["cost"]
                native_cost: float | None = None
                native_currency: str | None = None
                if raw_cost is not None and not isinstance(raw_cost, bool):
                    try:
                        val = float(raw_cost)
                        if math.isfinite(val) and val >= 0:
                            native_cost = val
                            cur = row["cost_currency"]
                            native_currency = str(cur).strip().upper() if cur else None
                            currencies[native_currency or "缺失"] += 1
                    except (TypeError, ValueError):
                        native_cost = None
                if native_cost is not None and native_currency in ("USD", "CNY"):
                    recorded_rows += 1
                else:
                    unpriced_rows += 1

                row_id = str(row["id"] or "").strip()
                request_id = str(row["request_id"] or "").strip()
                event_key = f"cherrystudio:{row_id or request_id or f'row-{ts}'}"
                session_id = str(row["source_id"] or row["message_id"] or "").strip() or "unlinked"
                source_name = str(row["source_name"] or "").strip()
                project = source_name[:120] if source_name else None
                model = str(row["model_id"] or row["model_name"] or "").strip() or "未知模型"
                provider = str(row["provider_name"] or row["provider_id"] or "").strip() or "Cherry Studio"
                message_kind = str(row["message_kind"] or "unlinked").strip() or "unlinked"
                if record_kind == "legacy-aggregate":
                    legacy_rows += 1
                kinds[f"{record_kind}:{message_kind}"] += 1

                calls = safe_int(row["request_count"])
                if calls <= 0 and record_kind == "invocation":
                    calls = 1

                events.append(
                    UsageEvent(
                        event_key=event_key,
                        app=self.app,
                        source="cherrystudio.sqlite",
                        ts=ts,
                        session_id=session_id,
                        project=project,
                        model=model,
                        provider=provider,
                        input_tokens=uncached_input,
                        cache_read_tokens=cache_read,
                        cache_write_tokens=cache_write,
                        output_tokens=output_tokens,
                        reasoning_tokens=reasoning,
                        unknown_tokens=unknown_tokens,
                        total_tokens=total_tokens,
                        calls=calls,
                        native_cost=native_cost,
                        native_cost_currency=native_currency,
                        measurement="exact",
                        detail=f"{record_kind}:{message_kind}",
                    )
                )

            detail = f"已读取 {len(events)} 条调用记录（ai_usage_record）"
            if skipped_zero:
                detail += f"，跳过 {skipped_zero} 条无用量行"
            if skipped_time:
                detail += f"，跳过 {skipped_time} 条无效时间行"
            if cache_overflow:
                detail += f"；{cache_overflow} 条缓存计数超过输入总量，已按 input 截断拆分"
            return AppScanResult(
                app=self.app,
                status="ok",
                detail=detail,
                source_path=source,
                events=events,
                skipped=skipped_zero + skipped_time,
                extra={
                    "schema_ok": True,
                    "rows_total": rows_total,
                    "rows_selected": len(rows),
                    "rows_with_usage": len(events),
                    "legacy_rows": legacy_rows,
                    "kinds": dict(sorted(kinds.items())),
                    "recorded_cost_rows": recorded_rows,
                    "unpriced_rows": unpriced_rows,
                    "cost_currencies": dict(sorted(currencies.items())),
                    "skipped_zero": skipped_zero,
                    "skipped_invalid_time": skipped_time,
                    "cache_overflow_rows": cache_overflow,
                },
            )
        except (sqlite3.Error, OSError) as exc:
            return AppScanResult(
                app=self.app,
                status="error",
                detail=f"读取 Cherry Studio 数据失败：{type(exc).__name__}: {exc}",
                source_path=source,
            )
        finally:
            if con is not None:
                con.close()