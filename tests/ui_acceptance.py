"""无头 Chrome + CDP 实际界面验收（v1.4.0）。

前置：
1. 已启动服务，例如：
   $env:TOKEN_LEDGER_RUST_CORE = "core-rust\\target\\release\\ledger-core.exe"
   python server\\app.py --port 8765 --no-browser
2. 已启动带远程调试端口的 Chrome，例如：
   chrome.exe --headless=new --remote-debugging-port=9223 --user-data-dir=<临时目录> about:blank

运行：
    python tests\\ui_acceptance.py --base-url http://127.0.0.1:8765 --cdp-port 9223 --out-dir docs
"""
from __future__ import annotations

import argparse
import base64
import json
import time
import urllib.request
from pathlib import Path
from typing import Any

import websocket

PROJECT_DIR = Path(__file__).resolve().parents[1]


def api_get(base_url: str, path: str) -> dict[str, Any]:
    with urllib.request.urlopen(base_url + path, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not data.get("ok"):
        raise RuntimeError(f"API {path} failed: {data}")
    return data


def fmt_tokens(n: float) -> str:
    n = float(n or 0)
    if n >= 1e8:
        return f"{n / 1e8:.2f} 亿"
    if n >= 1e4:
        v = n / 1e4
        if v >= 100:
            return f"{v:.1f} 万"
        return f"{v:.2f}".rstrip("0").rstrip(".") + " 万"
    return f"{round(n):,}"


def check(cond: bool, message: str) -> None:
    if not cond:
        raise AssertionError(message)
    print("PASS:", message)


class CDP:
    def __init__(self, ws_url: str) -> None:
        self.ws = websocket.create_connection(ws_url, timeout=20, suppress_origin=True)
        self.next_id = 0
        self.exceptions: list[str] = []
        self.errors: list[str] = []

    def _record(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if method == "Runtime.exceptionThrown":
            details = msg.get("params", {}).get("exceptionDetails", {})
            text = details.get("text") or details.get("exception", {}).get("description") or str(details)
            self.exceptions.append(text)
        elif method == "Runtime.consoleAPICalled" and msg.get("params", {}).get("type") in ("error", "assert"):
            args = msg.get("params", {}).get("args", [])
            self.errors.append("console: " + " ".join(str(a.get("value", a.get("description", ""))) for a in args))
        elif method == "Log.entryAdded":
            entry = msg.get("params", {}).get("entry", {})
            if entry.get("level") == "error":
                self.errors.append("log: " + str(entry.get("text")) + " " + str(entry.get("url", "")))

    def send(self, method: str, params: dict[str, Any] | None = None, timeout: float = 20) -> dict[str, Any]:
        self.next_id += 1
        rid = self.next_id
        self.ws.send(json.dumps({"id": rid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.ws.settimeout(max(0.1, deadline - time.time()))
            try:
                msg = json.loads(self.ws.recv())
            except websocket.WebSocketTimeoutException:
                break
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result", {})
            self._record(msg)
        raise TimeoutError(f"CDP {method} timed out")

    def eval(self, expr: str) -> Any:
        res = self.send("Runtime.evaluate", {
            "expression": expr, "returnByValue": True, "awaitPromise": True,
        })
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS eval exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def drain(self, seconds: float = 0.2) -> None:
        end = time.time() + seconds
        old_timeout = self.ws.gettimeout()
        self.ws.settimeout(0.08)
        try:
            while time.time() < end:
                try:
                    self._record(json.loads(self.ws.recv()))
                except websocket.WebSocketTimeoutException:
                    pass
        finally:
            self.ws.settimeout(old_timeout)

    def wait(self, expr: str, timeout: float = 15, label: str = "") -> None:
        deadline = time.time() + timeout
        last_err: Exception | None = None
        while time.time() < deadline:
            try:
                if self.eval(expr):
                    return
            except Exception as exc:  # 页面切换中偶发上下文重建
                last_err = exc
            self.drain(0.08)
        raise TimeoutError(f"wait timeout: {label or expr} ({last_err})")

    def navigate(self, url: str, expr: str, timeout: float = 15) -> None:
        self.send("Page.navigate", {"url": url})
        self.wait(expr, timeout, "navigate " + url)

    def set_viewport(self, width: int, height: int, mobile: bool = False) -> None:
        self.send("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile,
        })

    def screenshot_viewport(self, path: Path) -> None:
        res = self.send("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False})
        path.write_bytes(base64.b64decode(res["data"]))
        print("SHOT", path)

    def screenshot_full(self, path: Path, width: int) -> int:
        metrics = self.send("Page.getLayoutMetrics")
        content = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
        height = int(content.get("height", 1000))
        res = self.send("Page.captureScreenshot", {
            "format": "png",
            "captureBeyondViewport": True,
            "clip": {"x": 0, "y": 0, "width": width, "height": height, "scale": 1},
        }, timeout=30)
        path.write_bytes(base64.b64decode(res["data"]))
        print("SHOT", path, "height", height)
        return height


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8765")
    parser.add_argument("--cdp-port", type=int, default=9223)
    parser.add_argument("--out-dir", default=str(PROJECT_DIR / "docs"))
    args = parser.parse_args()
    base_url = args.base_url.rstrip("/")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    health = api_get(base_url, "/api/health")
    check(health["version"] == "1.8.0", f"server version {health['version']}")

    targets = api_get_raw_json(f"http://127.0.0.1:{args.cdp_port}/json/list")
    pages = [t for t in targets if t.get("type") == "page"]
    check(bool(pages), "CDP page target available")
    cdp = CDP(pages[0]["webSocketDebuggerUrl"])
    cdp.send("Runtime.enable")
    cdp.send("Page.enable")
    cdp.send("Log.enable")
    cdp.set_viewport(1440, 1000)

    ov_all = api_get(base_url, "/api/overview?range=all&app=all")["overview"]
    meta = api_get(base_url, "/api/meta")["meta"]
    s = ov_all["summary"]
    check(ov_all["integrity"]["ok"] is True, "API integrity ok")
    check(s["total_tokens"] == sum(a["total_tokens"] for a in ov_all["apps"]), "API total = sum of apps")
    check(s["total_tokens"] == sum(m["total_tokens"] for m in ov_all["models"]), "API total = sum of models")
    check(s["total_tokens"] == sum(d["total"] for d in ov_all["daily"]), "API total = sum of daily")
    check(ov_all["billing"]["cost_is_reference"] is True and ov_all["billing"]["is_official_bill"] is False,
          "API billing marked as reference, not official bill")
    check(meta["version"] == "1.8.0" and meta["billing"]["is_official_bill"] is False,
          "meta version 1.8.0 and billing disclaimer present")
    check(any(x["app"] == "codex" and x["plan_type"] == "plus" for x in ov_all["billing"]["subscription_apps"]),
          "API detects Codex ChatGPT Plus subscription")
    print("API total tokens:", s["total_tokens"], "events:", s["events"], "calls:", s["calls"])

    # 1) 总览
    cdp.navigate(base_url + "/?ui=" + str(time.time_ns()) + "#overview",
                 "document.querySelector('#view-overview .hero-value') && document.querySelector('#view-overview .hero-value').textContent.trim().length > 0")
    check(cdp.eval("document.querySelector('#view-overview .hero-value').textContent.trim()") == fmt_tokens(s["total_tokens"]),
          "overview hero total matches API")
    check(cdp.eval("document.querySelector('link[rel=\"icon\"]') !== null && document.querySelector('link[rel=\"icon\"]').getAttribute('href').startsWith('data:image/svg+xml,')"),
          "inline SVG favicon present")
    check(cdp.eval("document.querySelectorAll('svg symbol[id^=\"ti-\"]').length") >= 10,
          "brand + app + nav icon symbols loaded")
    check(cdp.eval("document.querySelector('.brand-mark svg use') && document.querySelector('.brand-mark svg use').getAttribute('href') === '#ti-brand'"),
          "brand mark renders Token Ledger icon")
    check(cdp.eval("document.querySelectorAll('#tabs .tab .tab-ic use').length") == 6,
          "six tabs use inline icons")
    check(cdp.eval("document.querySelectorAll('#view-overview .hero-meta .app-chip-ic .app-glyph').length") >= 4,
          "overview hero meta shows app glyph badges")
    check(cdp.eval("document.querySelectorAll('#view-overview .app-bar-row .app-chip-ic .app-glyph').length") == 7,
          "overview app bars use custom app icons")
    check(cdp.eval("document.querySelectorAll('#view-overview .app-bar-row').length") == 7, "overview lists 7 apps")
    check(cdp.eval("document.querySelector('#view-overview .integrity-card') !== null"), "integrity card rendered")
    check("6/6" in cdp.eval("document.querySelector('#view-overview .integrity-head .badge').textContent"),
          "integrity badge 6/6 passed")
    check(cdp.eval("document.querySelectorAll('#view-overview .integrity-chip').length") == 6, "6 integrity checks shown")
    check(cdp.eval("document.querySelectorAll('#view-overview .integrity-sources .source-pill').length") == 7,
          "7 source pills shown")
    check(cdp.eval("document.querySelector('#view-overview .integrity-sources .source-pill.locked') !== null"),
          "TraeWork source pill marked locked")
    check(cdp.eval("document.querySelectorAll('#view-overview .integrity-sources .source-pill .app-chip-ic .app-glyph').length") == 7,
          "integrity source pills use app icons")
    check(cdp.eval("document.querySelector('#view-overview .free-policy-banner') !== null") and
          "Free" in cdp.eval("document.querySelector('#view-overview .free-policy-banner').innerText"),
          "overview free-model policy banner rendered")
    banner = cdp.eval("document.querySelector('#view-overview .billing-banner').innerText")
    check("非官方账单" in banner and "ChatGPT Plus" in banner, "billing banner explains subscription and non-official bill")
    if meta["config"].get("codex_official_tokens"):
        check("官网累计对照" in banner and "倍" in banner, "billing banner shows Codex official anchor comparison")
    check("API 标价参考" in cdp.eval("document.querySelector('#view-overview .kpi-card .kpi-label').innerText"),
          "overview KPI labeled API reference")
    check("非账单" in cdp.eval("document.querySelector('#view-overview .kpi-card .kpi-tag').textContent"),
          "overview KPI tagged non-bill")
    check(cdp.eval("document.querySelector('#view-overview .explain-card .formula-main').textContent.includes('100 万')"),
          "cost formula explainer rendered")
    check(cdp.eval("document.querySelectorAll('#view-overview .relation-row').length") == 3,
          "top cost models relation rows rendered")
    check(cdp.eval("!document.body.innerText.includes('NaN') && !document.body.innerText.includes('undefined')"),
          "overview has no NaN/undefined")
    check(cdp.eval("document.querySelector('#view-overview .chart-wrap svg .day-col') !== null"), "trend chart rendered")
    cdp.eval("(() => { const hit = document.querySelector('#view-overview .day-hit'); hit.dispatchEvent(new MouseEvent('mousemove', {bubbles: true, clientX: 400, clientY: 420})); })()")
    check(cdp.eval("document.querySelector('#chartTip').classList.contains('show')"), "chart tooltip shows")
    cdp.eval("document.querySelector('#view-overview .chart-wrap').dispatchEvent(new MouseEvent('mouseleave', {bubbles: true}))")

    # 应用筛选
    cherry = next(a for a in ov_all["apps"] if a["app"] == "cherrystudio")
    cdp.eval("(() => { const s = document.querySelector('#appFilter'); s.value = 'cherrystudio'; s.dispatchEvent(new Event('change', {bubbles: true})); })()")
    cdp.wait(f"!document.querySelector('#busy').classList.contains('is-hidden') ? false : document.querySelector('#view-overview .hero-value').textContent.trim() === '{fmt_tokens(cherry['total_tokens'])}'", 12, "cherry filter")
    check(cdp.eval("document.querySelectorAll('#view-overview .app-bar-row').length") == 1, "Cherry filter narrows app bars to 1")
    check(cdp.eval("document.querySelector('#appFilterIconUse').getAttribute('href')") == "#ti-app-cherrystudio",
          "app filter icon switches to Cherry Studio glyph")
    cdp.eval("(() => { const s = document.querySelector('#appFilter'); s.value = 'traework'; s.dispatchEvent(new Event('change', {bubbles: true})); })()")
    cdp.wait("!document.querySelector('#busy').classList.contains('is-hidden') ? false : document.querySelector('#view-overview .hero-value').textContent.trim() === '0'", 12, "trae filter")
    check(cdp.eval("!document.body.innerText.includes('NaN') && !document.body.innerText.includes('undefined')"),
          "TraeWork filter has no NaN/undefined")
    cdp.eval("(() => { const s = document.querySelector('#appFilter'); s.value = 'all'; s.dispatchEvent(new Event('change', {bubbles: true})); })()")
    cdp.wait(f"!document.querySelector('#busy').classList.contains('is-hidden') ? false : document.querySelector('#view-overview .hero-value').textContent.trim() === '{fmt_tokens(s['total_tokens'])}'", 12, "reset all")
    check(cdp.eval("document.querySelector('#appFilterIconUse').getAttribute('href')") == "#ti-app-all",
          "app filter icon resets to all-apps glyph")
    cdp.screenshot_full(out_dir / "总览.png", 1440)

    # 2) 模型
    cdp.eval("document.querySelector('#tabs button[data-tab=\"models\"]').click()")
    cdp.wait("document.querySelectorAll('#modelsTableHost table.models-table tbody tr').length > 0", 8, "models table")
    check(cdp.eval("document.querySelectorAll('#modelsTableHost table.models-table tbody tr').length") == len(ov_all["models"]),
          f"models rows = {len(ov_all['models'])}")
    headers = cdp.eval("Array.from(document.querySelectorAll('#modelsTableHost thead th')).map(x => x.textContent.trim())")
    check("均价 / 百万" in headers, f"models table has avg header: {headers}")
    check(cdp.eval("document.querySelector('#modelsTableHost tbody tr td .cost-sub') !== null"), "model row shows sub details")
    cdp.screenshot_viewport(out_dir / "模型.png")

    # 3) 应用
    cdp.eval("document.querySelector('#tabs button[data-tab=\"apps\"]').click()")
    cdp.wait("document.querySelectorAll('#view-apps .app-card').length === 7", 8, "apps cards")
    app_names = cdp.eval("Array.from(document.querySelectorAll('#view-apps .app-card-name')).map(x => x.textContent.trim())")
    check(app_names == ["OpenCode", "Codex", "WorkBuddy", "Cherry Studio", "TraeWork CN", "Claude Code", "Cline / Roo / Kilo"], f"apps cards order/name: {app_names}")
    check(cdp.eval("document.querySelector('#view-apps .app-card-locked') !== null"), "TraeWork card locked style")
    check(cdp.eval("Array.from(document.querySelectorAll('#view-apps .app-card .app-icon use')).map(x => x.getAttribute('href'))")
          == ["#ti-app-opencode", "#ti-app-codex", "#ti-app-workbuddy", "#ti-app-cherrystudio", "#ti-app-traework", "#ti-app-claudecode", "#ti-app-cline"],
          "app cards render seven custom app icons")
    check(cdp.eval("document.querySelectorAll('#view-apps .ecosystem-strip .eco-item .app-glyph').length") == 7,
          "apps ecosystem strip lists seven icons")
    check(cdp.eval("Array.from(document.querySelectorAll('#view-apps .safety-item')).some(x => x.textContent.includes('TraeWork CN'))"),
          "safety list mentions TraeWork CN")
    check(cdp.eval("Array.from(document.querySelectorAll('#view-apps .safety-item')).some(x => x.textContent.includes('Claude Code'))"),
          "safety list mentions Claude Code")
    codex_card = cdp.eval("Array.from(document.querySelectorAll('#view-apps .app-card')).find(x => x.textContent.includes('Codex')).innerText")
    check("ChatGPT Plus" in codex_card and "不是官方账单" in codex_card, "Codex card shows Plus subscription and reference-price note")
    cdp.screenshot_full(out_dir / "应用.png", 1440)

    # 4) 会话：筛选 Cherry Studio
    cdp.eval("(() => { const s = document.querySelector('#appFilter'); s.value = 'cherrystudio'; s.dispatchEvent(new Event('change', {bubbles: true})); })()")
    cdp.wait("!document.querySelector('#busy').classList.contains('is-hidden') ? false : true", 8, "cherry filter for sessions")
    cdp.eval("document.querySelector('#tabs button[data-tab=\"sessions\"]').click()")
    cdp.wait("document.querySelectorAll('#view-sessions tbody tr').length > 0", 10, "cherry sessions")
    check(cdp.eval("document.querySelectorAll('#view-sessions tbody tr').length") == 5, "Cherry sessions rows = 5")
    check("Cherry Studio" in cdp.eval("document.querySelector('#view-sessions').innerText"), "sessions shows Cherry Studio")
    cdp.screenshot_viewport(out_dir / "会话.png")
    cdp.eval("(() => { const s = document.querySelector('#appFilter'); s.value = 'all'; s.dispatchEvent(new Event('change', {bubbles: true})); })()")
    cdp.wait("!document.querySelector('#busy').classList.contains('is-hidden') ? false : true", 8, "reset filter")

    # 5) 设置
    cdp.eval("document.querySelector('#tabs button[data-tab=\"settings\"]').click()")
    cdp.wait("document.querySelector('#view-settings .price-table') !== null", 8, "settings")
    check("不是官方账单" in cdp.eval("document.querySelector('#view-settings').innerText"),
          "settings mentions non-official-bill disclaimer")
    check("Cherry Studio" in cdp.eval("document.querySelector('#view-settings').innerText")
          and "TraeWork CN" in cdp.eval("document.querySelector('#view-settings').innerText")
          and "Claude Code" in cdp.eval("document.querySelector('#view-settings').innerText"),
          "settings safety mentions Cherry, TraeWork and Claude Code")
    check(cdp.eval("document.querySelector('#includeFreeToggle') !== null"), "settings has include-free-models toggle")
    check(cdp.eval("document.querySelector('#includeFreeToggle').checked === true"), "free toggle defaults to included")
    check("计入" in cdp.eval("document.querySelector('#view-settings').innerText"),
          "settings explains free-model counting policy")
    check(cdp.eval("document.querySelector('#codexAnchorInput') !== null"), "settings has Codex official anchor input")
    cdp.eval("(() => { const i = document.querySelector('#codexAnchorInput'); i.value = '12340000000'; i.dispatchEvent(new Event('input', {bubbles: true})); })()")
    anchor_preview = cdp.eval("document.querySelector('#codexAnchorPreview').textContent")
    check("123.40 亿" in anchor_preview and "倍" in anchor_preview, f"anchor live preview updates: {anchor_preview}")
    cdp.eval("(() => { const i = document.querySelector('#codexAnchorInput'); i.value = '" + str(meta["config"].get("codex_official_tokens") or "") + "'; i.dispatchEvent(new Event('input', {bubbles: true})); })()")

    # 6) 小组件 / 极简
    cdp.eval("document.querySelector('#tabs button[data-tab=\"widget\"]').click()")
    cdp.wait("document.querySelectorAll('#view-widget .w-card').length === 8", 8, "widget cards")
    widget_text = cdp.eval("document.querySelector('#view-widget').innerText")
    check("API 标价参考" in widget_text and "非账单" in widget_text, "widget labels cost as API reference / non-bill")
    check(cdp.eval("!document.querySelector('#view-widget').innerText.includes('NaN') && !document.querySelector('#view-widget').innerText.includes('undefined')"),
          "widget view no NaN/undefined")
    check(cdp.eval("document.querySelector('#view-widget .w-hero .w-value').textContent.trim()") == fmt_tokens(s["total_tokens"]),
          "widget hero total matches")
    check(cdp.eval("document.querySelector('#view-widget .w-sources .w-src.locked') !== null"), "widget sources shows TraeWork locked")
    check(cdp.eval("document.querySelectorAll('#view-widget .w-sources .w-src .app-glyph').length") == 7
          and cdp.eval("document.querySelectorAll('#view-widget .w-row .app-glyph').length") >= 7,
          "widget app/source rows use app icons")
    cdp.eval("document.querySelector('[data-toggle-widget=\"1\"]').click()")
    cdp.wait("document.body.classList.contains('widget-mode') && location.search.includes('widget=1')", 5, "widget mode on")
    cdp.set_viewport(430, 760)
    time.sleep(0.3)
    check(cdp.eval("document.documentElement.scrollWidth <= window.innerWidth + 1"), "widget 430px no horizontal overflow")
    cdp.screenshot_full(out_dir / "小组件.png", 430)
    cdp.eval("document.querySelector('[data-toggle-widget=\"0\"]').click()")
    cdp.wait("!document.body.classList.contains('widget-mode') && document.querySelector('#view-overview .hero-value') !== null", 8, "exit widget mode")
    check(cdp.eval("!location.search.includes('widget=1')"), "exit removes widget query")

    # 7) 深链 ?widget=1 + 可选自动局部刷新
    cdp.set_viewport(430, 760)
    cdp.navigate(base_url + "/?widget=1&auto=15&ui=" + str(time.time_ns()) + "#widget",
                 "document.body.classList.contains('widget-mode') && document.querySelectorAll('#view-widget .w-card').length === 8", 12)
    check(cdp.eval("document.querySelector('#view-widget .w-hero .w-value').textContent.trim()") == fmt_tokens(s["total_tokens"]),
          "deep-link widget renders total")
    check(cdp.eval("document.documentElement.scrollWidth <= window.innerWidth + 1"), "deep-link widget 430px no overflow")
    check("每 15 秒自动刷新" in cdp.eval("document.querySelector('#view-widget .widget-foot').innerText"),
          "deep-link widget auto=15 shows local auto-refresh footer")
    before_stamp = cdp.eval("document.querySelector('#view-widget .widget-foot').innerText")
    before_reqs = cdp.eval("performance.getEntriesByType('resource').filter(x => x.name.includes('/api/overview')).length")
    time.sleep(17.0)
    after_stamp = cdp.eval("document.querySelector('#view-widget .widget-foot').innerText")
    after_reqs = cdp.eval("performance.getEntriesByType('resource').filter(x => x.name.includes('/api/overview')).length")
    check(after_reqs > before_reqs and after_stamp != before_stamp,
          f"widget auto=15 performs local overview refresh: reqs {before_reqs}->{after_reqs}, stamp {before_stamp[:14]} -> {after_stamp[:14]}")
    cdp.navigate(base_url + "/?widget=1&ui=" + str(time.time_ns()) + "#widget",
                 "document.body.classList.contains('widget-mode') && document.querySelectorAll('#view-widget .w-card').length === 8", 12)
    check("自动刷新" not in cdp.eval("document.querySelector('#view-widget .widget-foot').innerText"),
          "widget without auto param has no auto-refresh label")

    # 8) 移动端
    cdp.set_viewport(390, 844, True)
    cdp.navigate(base_url + "/?ui=" + str(time.time_ns()) + "#overview",
                 "document.querySelector('#view-overview .hero-value') !== null", 12)
    check(cdp.eval("document.documentElement.scrollWidth <= window.innerWidth + 1"), "mobile overview no horizontal overflow")
    check(cdp.eval("document.querySelector('#view-overview .billing-banner') !== null"), "mobile overview billing banner present")
    cdp.screenshot_full(out_dir / "移动端.png", 390)

    # 9) 资源仅本地 + 无异常
    cdp.set_viewport(1440, 1000)
    cdp.navigate(base_url + "/?ui=" + str(time.time_ns()) + "#overview",
                 "document.querySelector('#view-overview .hero-value') !== null", 12)
    resources = cdp.eval("performance.getEntriesByType('resource').map(x => x.name)")
    check(all(str(x).startswith(base_url) for x in resources), f"all resource requests local: {resources}")
    cdp.drain(0.3)
    check(not cdp.exceptions, f"no JS exceptions: {cdp.exceptions}")
    check(not cdp.errors, f"no console/log errors: {cdp.errors}")
    print("ALL UI CHECKS PASSED")
    return 0


def api_get_raw_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


if __name__ == "__main__":
    raise SystemExit(main())