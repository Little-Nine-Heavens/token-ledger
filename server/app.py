from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

SERVER_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from service import TokenService, VERSION  # noqa: E402

WEB_INDEX = PROJECT_DIR / "web" / "index.html"
DEFAULT_DATA_DIR = Path(os.environ.get("TOKEN_LEDGER_DATA") or (PROJECT_DIR / "data"))

CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)


class LedgerHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler: type[BaseHTTPRequestHandler], service: TokenService):
        super().__init__(server_address, handler)
        self.service = service


def create_server(service: TokenService, port: int = 3210, host: str = "127.0.0.1") -> LedgerHTTPServer:
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("服务只能绑定到本机回环地址")
    candidates = [0] if port == 0 else list(range(port, port + 20))
    last_exc: OSError | None = None
    for candidate in candidates:
        try:
            return LedgerHTTPServer(("127.0.0.1", candidate), LedgerHandler, service)
        except OSError as exc:
            last_exc = exc
            continue
    if last_exc is not None:
        raise last_exc
    raise OSError("无法绑定本地端口")


class LedgerHandler(BaseHTTPRequestHandler):
    server_version = f"TokenLedger/{VERSION}"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    @property
    def service(self) -> TokenService:
        return self.server.service  # type: ignore[attr-defined]

    # -------------------------------------------------------------- plumbing
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        # 保持控制台干净；真正的异常由 _safe_dispatch 输出。
        return

    def _host_allowed(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        port = self.server.server_port
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            allowed |= {"127.0.0.1", "localhost"}
        return host in allowed

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json(status, {"ok": False, "error": message})

    def _query(self, parsed: Any) -> dict[str, str]:
        values = parse_qs(parsed.query, keep_blank_values=True)
        return {k: v[-1] for k, v in values.items() if v}

    def _read_json_body(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_length)
        except ValueError:
            raise ValueError("请求长度无效")
        if length <= 0:
            return {}
        if length > 2_000_000:
            raise ValueError("请求内容过大")
        body = self.rfile.read(length)
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("请求内容不是有效的 JSON")
        if not isinstance(data, dict):
            raise ValueError("请求内容格式不正确")
        return data

    def _safe_dispatch(self, method: str, fn: Any) -> None:
        if not self._host_allowed():
            self._send_error_json(403, "仅允许通过 127.0.0.1 或 localhost 访问")
            return
        try:
            fn()
        except ValueError as exc:
            self._send_error_json(400, str(exc))
        except Exception:
            traceback.print_exc()
            self._send_error_json(500, f"{method} 请求处理失败，请查看启动窗口日志")

    # ------------------------------------------------------------------ GET
    def do_GET(self) -> None:  # noqa: N802
        self._safe_dispatch("GET", self._handle_get)

    def _handle_get(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        q = self._query(parsed)

        if path in ("/", "/index.html"):
            if not WEB_INDEX.exists():
                self._send_error_json(500, "缺少 web/index.html 页面文件")
                return
            body = WEB_INDEX.read_bytes()
            self._send_bytes(
                200,
                body,
                "text/html; charset=utf-8",
                {"Content-Security-Policy": CSP, "X-Frame-Options": "DENY"},
            )
            return

        if path == "/favicon.ico":
            self._send_bytes(204, b"", "image/x-icon")
            return

        if path == "/api/health":
            self._send_json(200, {"ok": True, "app": "token-ledger", "version": VERSION, "time": int(time.time())})
            return

        if path == "/api/meta":
            self._send_json(200, {"ok": True, "meta": self.service.get_meta()})
            return

        if path == "/api/overview":
            range_key = q.get("range", "all") or "all"
            app = q.get("app", "all") or "all"
            self._send_json(200, {"ok": True, "overview": self.service.get_overview(range_key, app)})
            return

        if path == "/api/sessions":
            range_key = q.get("range", "all") or "all"
            app = q.get("app", "all") or "all"
            try:
                limit = int(q.get("limit", "200"))
                offset = int(q.get("offset", "0"))
            except ValueError:
                raise ValueError("分页参数不是有效数字")
            data = self.service.get_sessions(range_key, app, limit=limit, offset=offset)
            self._send_json(200, {"ok": True, "sessions": data})
            return

        if path == "/api/export":
            fmt = q.get("format", "csv") or "csv"
            kind = q.get("kind", "events") or "events"
            range_key = q.get("range", "all") or "all"
            app = q.get("app", "all") or "all"
            content_type, content, filename = self.service.export_data(fmt, kind, range_key, app)
            body = content.encode("utf-8")
            self._send_bytes(
                200,
                body,
                content_type,
                {"Content-Disposition": f'attachment; filename="{filename}"'},
            )
            return

        if path.startswith("/api/"):
            self._send_error_json(404, "接口不存在")
            return

        self._send_error_json(404, "页面不存在")

    # ----------------------------------------------------------------- POST
    def do_POST(self) -> None:  # noqa: N802
        self._safe_dispatch("POST", self._handle_post)

    def _handle_post(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/refresh":
            self._read_json_body()
            result = self.service.refresh()
            self._send_json(200, {"ok": True, "refresh": result})
            return

        if path == "/api/settings":
            payload = self._read_json_body()
            config = self.service.save_settings(payload)
            self._send_json(200, {"ok": True, "config": config})
            return

        self._send_error_json(404, "接口不存在")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Token 计费管理器 · 本地只读用量面板")
    parser.add_argument("--port", type=int, default=int(os.environ.get("TOKEN_LEDGER_PORT", "3210")))
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-scan", action="store_true")
    args = parser.parse_args(argv)

    service = TokenService(args.data_dir)
    if not args.no_scan:
        print("正在读取本地用量（只读模式，不联网）...", flush=True)
        result = service.refresh()
        for item in result["apps"]:
            print(
                f"  · {item['name']}: {item['status']} | {item['records']} 条记录 | "
                f"{item['total_tokens']:,} Token | {item['detail']}",
                flush=True,
            )

    try:
        server = create_server(service, port=args.port)
    except OSError as exc:
        print(f"启动失败：无法绑定本地端口（{exc}）。可尝试关闭占用端口的程序，或用 --port 指定其他端口。", flush=True)
        return 1

    actual_port = server.server_port
    url = f"http://127.0.0.1:{actual_port}/"
    print("", flush=True)
    print(f"Token 计费管理器已启动：{url}", flush=True)
    print("数据只在本机处理；关闭此窗口或按 Ctrl+C 停止服务。", flush=True)
    print("", flush=True)

    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止。", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())