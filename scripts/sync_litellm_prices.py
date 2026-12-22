#!/usr/bin/env python3
"""构建期同步 BerriAI/litellm 公开模型价格表为 Token Ledger 精简快照。

仅开发 / 构建期手动运行；Token Ledger 运行时绝不调用本脚本、也绝不联网。
输出：core-rust/assets/builtin_prices.json（Rust 通过 include_bytes! 内嵌，Python 直接读取同一文件）。

用法示例：
  python scripts/sync_litellm_prices.py --input path/to/model_prices_and_context_window.json --commit <sha>
  python scripts/sync_litellm_prices.py --commit <sha>          # 从固定 commit 的 raw URL 下载
  python scripts/sync_litellm_prices.py                         # 从 main 下载并尽力查询 commit
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / "core-rust" / "assets" / "builtin_prices.json"
RAW_BASE = "https://raw.githubusercontent.com/BerriAI/litellm/{ref}/model_prices_and_context_window.json"
COMMIT_API = "https://api.github.com/repos/BerriAI/litellm/commits/main"

# 越小越优先：原生厂商 > 平台直营 > 云转售商
PROVIDER_PRIORITY = {
    "openai": 0,
    "anthropic": 0,
    "google": 0,
    "gemini": 0,
    "deepseek": 0,
    "xai": 0,
    "moonshot": 0,
    "zai": 0,
    "dashscope": 10,
    "qwen_ai_platform": 11,
    "qwencloud": 12,
    "vertex_ai-language-models": 20,
    "vertex_ai-anthropic_models": 20,
    "chatgpt": 30,
}

STRIP_PREFIXES = (
    "gemini",
    "xai",
    "moonshot",
    "zai",
    "dashscope",
    "qwen_ai_platform",
    "qwencloud",
    "deepseek",
    "anthropic",
    "openai",
    "google",
    "vertex_ai",
    "chatgpt",
)

PRICE_FIELDS = (
    ("input_cost_per_token", "input"),
    ("cache_read_input_token_cost", "cache_read"),
    ("cache_creation_input_token_cost", "cache_write"),
    ("output_cost_per_token", "output"),
)

LONG_FIELDS = (
    ("input_cost_per_token_above_200k_tokens", "input"),
    ("cache_read_input_token_cost_above_200k_tokens", "cache_read"),
    ("cache_creation_input_token_cost_above_200k_tokens", "cache_write"),
    ("output_cost_per_token_above_200k_tokens", "output"),
)


def is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and value >= 0


def per_million(value: float) -> float:
    return round(float(value) * 1_000_000.0, 6)


def canonical_key(raw_key: str) -> str:
    key = raw_key.strip().lower()
    for prefix in STRIP_PREFIXES:
        if key.startswith(prefix + "/"):
            key = key[len(prefix) + 1 :]
            break
    return key


def fetch_bytes(url: str, timeout: int = 90) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "token-ledger-price-sync/1.8"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def resolve_commit(ref: str) -> str:
    if ref and ref != "main":
        return ref
    try:
        payload = json.loads(fetch_bytes(COMMIT_API, timeout=30).decode("utf-8"))
        sha = str(payload.get("sha") or "").strip()
        if sha:
            return sha
    except Exception:
        pass
    return "main"


def build_snapshot(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    best: dict[str, tuple[int, dict[str, Any]]] = {}
    for raw_key, info in raw.items():
        if not isinstance(info, dict):
            continue
        if info.get("mode") not in ("chat", "responses"):
            continue
        provider = str(info.get("litellm_provider") or "").strip()
        if provider not in PROVIDER_PRIORITY:
            continue
        if str(raw_key).lower().startswith("ft:"):
            continue
        if not any(is_num(info.get(src)) for src, _ in PRICE_FIELDS):
            continue
        key = canonical_key(str(raw_key))
        if not key or len(key) > 120:
            continue
        entry: dict[str, Any] = {}
        for src, dst in PRICE_FIELDS:
            value = info.get(src)
            if is_num(value):
                entry[dst] = per_million(value)
        if not entry:
            continue
        long_entry: dict[str, float] = {}
        for src, dst in LONG_FIELDS:
            value = info.get(src)
            if is_num(value):
                long_entry[dst] = per_million(value)
        if long_entry:
            entry["long_context_threshold"] = 200000
            entry["long_context"] = long_entry
        rank = PROVIDER_PRIORITY[provider]
        previous = best.get(key)
        if previous is None or rank < previous[0]:
            best[key] = (rank, entry)
    return {key: best[key][1] for key in sorted(best)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="同步 LiteLLM 公开价格快照到 Token Ledger（构建期工具）")
    parser.add_argument("--input", help="本地缓存的 LiteLLM model_prices_and_context_window.json")
    parser.add_argument("--url", help="自定义 raw URL；默认按 --commit 构造 GitHub raw URL")
    parser.add_argument("--commit", default="", help="固定 LiteLLM commit/ref，写入 source_commit")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT), help="输出路径")
    parser.add_argument("--snapshot-date", default=dt.date.today().isoformat(), help="快照日期 YYYY-MM-DD")
    parser.add_argument("--max-bytes", type=int, default=80 * 1024, help="最大输出字节数（默认 80 KiB）")
    args = parser.parse_args(argv)

    if args.input:
        raw_text = Path(args.input).read_text(encoding="utf-8")
        source_ref = args.commit or "local"
    else:
        if args.url:
            url = args.url
            ref = args.commit or "custom"
        else:
            ref = resolve_commit(args.commit or "main")
            url = RAW_BASE.format(ref=ref)
        print(f"[sync] downloading {url}", file=sys.stderr)
        raw_text = fetch_bytes(url).decode("utf-8")
        source_ref = args.commit or ref

    raw = json.loads(raw_text)
    if not isinstance(raw, dict):
        raise SystemExit("LiteLLM 原始价格表格式不正确：顶层必须是对象")
    models = build_snapshot(raw)
    snapshot = {
        "schema": 1,
        "source": "BerriAI/litellm:model_prices_and_context_window.json",
        "source_commit": source_ref,
        "snapshot_date": args.snapshot_date,
        "count": len(models),
        "models": models,
    }
    text = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")) + "\n"
    data = text.encode("utf-8")
    if len(data) > args.max_bytes:
        raise SystemExit(f"快照体积 {len(data)} 字节超过限制 {args.max_bytes} 字节，请收紧过滤条件")
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, out)
    print(f"[sync] wrote {out} ({len(models)} models, {len(data)} bytes, commit={source_ref})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())