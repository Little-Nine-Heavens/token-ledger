"""桌面托盘壳与便携目录的集成冒烟测试（Windows）。

- 托盘：启动 `ledger-core tray --no-scan --no-open`，验证本地服务与 Win32 托盘窗口存在，
  发送 WM_CLOSE 后能干净退出并停止服务；不打开任何浏览器窗口。
- 便携目录：把 exe / web / 启动脚本复制到独立目录，验证 exe 从任意工作目录都能找到同目录
  `web/index.html` 并把数据写到同目录 `data/`；再验证受限 PATH、无 Python 时 `启动.cmd`
  仍能凭 Rust 单进程启动。
- 打包脚本：验证 `scripts/package_portable.ps1 -SkipZip` 能生成完整便携目录。
"""
from __future__ import annotations

import ctypes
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
RUST_EXE = PROJECT_DIR / "core-rust" / "target" / "release" / "ledger-core.exe"
EXPECTED_VERSION = "1.8.0"

TRAY_CLASS = "TokenLedgerTrayWindow"
WM_CLOSE = 0x0010
CREATE_NO_WINDOW = 0x08000000


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_health(port: int, proc: subprocess.Popen, timeout: float = 12.0):
    deadline = time.time() + timeout
    last_err = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if proc.poll() is not None:
                out = proc.stdout.read() if proc.stdout else ""
                raise RuntimeError(f"进程提前退出 rc={proc.returncode}: {out!r}")
            time.sleep(0.1)
    raise RuntimeError(f"等待健康检查超时: {last_err}")


def wait_port_closed(port: int, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=0.4):
                time.sleep(0.1)
        except Exception:  # noqa: BLE001
            return True
    return False


def cleanup_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=4)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                pass
    if proc.stdout:
        try:
            proc.stdout.close()
        except Exception:  # noqa: BLE001
            pass
    if proc.stderr:
        try:
            proc.stderr.close()
        except Exception:  # noqa: BLE001
            pass


def kill_tree(pid: int) -> None:
    subprocess.run(
        ["taskkill", "/PID", str(pid), "/T", "/F"],
        capture_output=True, text=True, timeout=15,
    )


def clean_env(**overrides) -> dict:
    env = os.environ.copy()
    for key in (
        "TOKEN_LEDGER_SERVER", "TOKEN_LEDGER_SCAN_CORE", "TOKEN_LEDGER_RUST_CORE",
        "TOKEN_LEDGER_WEB_INDEX", "TOKEN_LEDGER_DATA", "TOKEN_LEDGER_PORT",
        "TOKEN_LEDGER_PYTHON", "OPENCODE_DB", "CODEX_STATE_DB", "CODEX_SESSIONS_DIR",
        "WORKBUDDY_HOME", "CHERRYSTUDIO_DB", "TRAEWORK_DB", "TRAEWORK_HOME",
        "CLAUDE_CONFIG_DIR", "CLINE_STORAGE_DIR",
    ):
        env.pop(key, None)
    env.update(overrides)
    return env


@unittest.skipUnless(sys.platform == "win32", "桌面托盘与 PowerShell 启动器仅 Windows")
class TrayShellTests(unittest.TestCase):
    def setUp(self) -> None:
        if not RUST_EXE.exists():
            self.skipTest("Rust ledger-core.exe 尚未构建，请先运行 scripts/build_rust.ps1")
        self.tmp = tempfile.TemporaryDirectory(prefix="token-ledger-tray-test-", ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.procs: list[subprocess.Popen] = []
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        for proc in self.procs:
            cleanup_proc(proc)

    def test_tray_creates_window_serves_health_and_exits_cleanly(self) -> None:
        port = free_port()
        data_dir = Path(self.tmp.name) / "data"
        args = [
            str(RUST_EXE), "tray", "--port", str(port),
            "--data-dir", str(data_dir), "--home", str(Path.home()),
            "--no-scan", "--no-open",
        ]
        proc = subprocess.Popen(
            args, cwd=str(PROJECT_DIR), env=clean_env(),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", creationflags=CREATE_NO_WINDOW,
        )
        self.procs.append(proc)
        health = wait_health(port, proc)
        self.assertEqual(health["version"], EXPECTED_VERSION)
        self.assertTrue(health["ok"])

        user32 = ctypes.windll.user32
        user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
        user32.FindWindowW.restype = ctypes.c_void_p
        title = f"Token Ledger Tray {port}"
        hwnd = 0
        for _ in range(30):
            hwnd = user32.FindWindowW(TRAY_CLASS, title) or 0
            if hwnd:
                break
            time.sleep(0.1)
        self.assertTrue(hwnd, "未找到隐藏的托盘消息窗口")

        user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
        user32.PostMessageW.restype = ctypes.c_int
        self.assertTrue(user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))
        rc = proc.wait(timeout=6)
        self.assertEqual(rc, 0, "WM_CLOSE 后托盘进程应正常退出")
        self.assertTrue(wait_port_closed(port), "退出后本地服务端口应释放")
        out = proc.stdout.read() if proc.stdout else ""
        self.assertIn("桌面托盘已就绪", out)
        self.assertIn("仅监听 127.0.0.1", out)


@unittest.skipUnless(sys.platform == "win32", "便携启动器仅 Windows")
class PortableLayoutTests(unittest.TestCase):
    def setUp(self) -> None:
        if not RUST_EXE.exists():
            self.skipTest("Rust ledger-core.exe 尚未构建，请先运行 scripts/build_rust.ps1")
        self.tmp = tempfile.TemporaryDirectory(prefix="token-ledger-portable-test-", ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.procs: list[subprocess.Popen] = []
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        for proc in self.procs:
            if proc.poll() is None and sys.platform == "win32":
                kill_tree(proc.pid)
            cleanup_proc(proc)

    def _stage_portable(self) -> Path:
        stage = self.root / "TokenLedger-test-win64"
        (stage / "web").mkdir(parents=True)
        (stage / "scripts").mkdir(parents=True)
        shutil.copy2(RUST_EXE, stage / "ledger-core.exe")
        shutil.copy2(PROJECT_DIR / "web" / "index.html", stage / "web" / "index.html")
        shutil.copy2(PROJECT_DIR / "scripts" / "launch.ps1", stage / "scripts" / "launch.ps1")
        shutil.copy2(PROJECT_DIR / "scripts" / "launch_desktop.ps1", stage / "scripts" / "launch_desktop.ps1")
        shutil.copy2(PROJECT_DIR / "启动.cmd", stage / "启动.cmd")
        shutil.copy2(PROJECT_DIR / "启动-桌面.cmd", stage / "启动-桌面.cmd")
        return stage

    def test_portable_exe_dir_resolution_and_rust_only_launcher(self) -> None:
        stage = self._stage_portable()
        other_cwd = self.root / "elsewhere"
        other_cwd.mkdir()

        # 1) 直接运行便携目录里的 exe，但把工作目录切到别处：仍应找到同目录 web/ 与 data/
        port1 = free_port()
        proc1 = subprocess.Popen(
            [
                str(stage / "ledger-core.exe"), "serve", "--port", str(port1),
                "--no-browser", "--no-scan", "--home", str(Path.home()),
            ],
            cwd=str(other_cwd), env=clean_env(),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", creationflags=CREATE_NO_WINDOW,
        )
        self.procs.append(proc1)
        health = wait_health(port1, proc1)
        self.assertEqual(health["version"], EXPECTED_VERSION)
        with urllib.request.urlopen(f"http://127.0.0.1:{port1}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        self.assertIn("Token 计费管理器", html)
        with urllib.request.urlopen(f"http://127.0.0.1:{port1}/api/meta", timeout=5) as resp:
            meta = json.loads(resp.read().decode("utf-8"))["meta"]
        self.assertEqual(meta["version"], EXPECTED_VERSION)
        self.assertTrue((stage / "data" / "usage.db").exists(), "数据应写在便携目录 data/ 而非工作目录")
        self.assertFalse((other_cwd / "data" / "usage.db").exists())
        proc1.terminate()
        proc1.wait(timeout=5)
        self.assertTrue(wait_port_closed(port1))

        # 2) 受限 PATH + 不存在的 Python 路径下，通过「启动.cmd」启动便携版
        port2 = free_port()
        env = clean_env()
        env["PATH"] = r"C:\Windows\System32;C:\Windows"
        env["TOKEN_LEDGER_PYTHON"] = r"C:\nope\python.exe"
        proc2 = subprocess.Popen(
            ["cmd.exe", "/c", str(stage / "启动.cmd"), "--port", str(port2), "--no-browser", "--no-scan"],
            cwd=str(stage), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", creationflags=CREATE_NO_WINDOW,
        )
        self.procs.append(proc2)
        health2 = wait_health(port2, proc2, timeout=15)
        self.assertEqual(health2["version"], EXPECTED_VERSION)

    def test_package_script_stages_complete_folder(self) -> None:
        out_dir = self.root / "dist"
        proc = subprocess.run(
            [
                "powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(PROJECT_DIR / "scripts" / "package_portable.ps1"),
                "-OutputDir", str(out_dir), "-SkipZip",
            ],
            cwd=str(PROJECT_DIR), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        stage = out_dir / f"TokenLedger-{EXPECTED_VERSION}-win64"
        for rel in (
            "ledger-core.exe", "web/index.html", "scripts/launch.ps1", "scripts/launch_desktop.ps1",
            "启动.cmd", "启动-桌面.cmd", "便携版说明.txt",
        ):
            self.assertTrue((stage / rel).is_file(), f"便携包缺少 {rel}")
        self.assertFalse((stage / "data").exists(), "便携包不应夹带本机扫描缓存")
        text = (stage / "便携版说明.txt").read_text(encoding="utf-8-sig")
        self.assertIn(f"v{EXPECTED_VERSION}", text)
        self.assertIn("API 标价参考", text)


if __name__ == "__main__":
    unittest.main()