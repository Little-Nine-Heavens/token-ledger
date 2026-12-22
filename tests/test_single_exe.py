"""单文件轻量 GUI 版 `TokenLedger.exe` 的独立运行与打包脚本测试（Windows）。"""
from __future__ import annotations

import ctypes
import http.client
import json
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from test_desktop_portable import (
    CREATE_NO_WINDOW,
    EXPECTED_VERSION,
    PROJECT_DIR,
    TRAY_CLASS,
    WM_CLOSE,
    clean_env,
    cleanup_proc,
    free_port,
    wait_health,
    wait_port_closed,
)

GUI_EXE = PROJECT_DIR / "core-rust" / "target" / "release" / "TokenLedger.exe"
CLI_EXE = PROJECT_DIR / "core-rust" / "target" / "release" / "ledger-core.exe"


def pe_subsystem(path: Path) -> int:
    data = path.read_bytes()
    if data[:2] != b"MZ":
        raise AssertionError("not a PE file")
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\x00\x00":
        raise AssertionError("missing PE signature")
    return struct.unpack_from("<H", data, pe + 24 + 68)[0]


@unittest.skipUnless(sys.platform == "win32", "单文件 GUI 版仅 Windows")
class SingleExeTests(unittest.TestCase):
    def setUp(self) -> None:
        if not GUI_EXE.exists():
            self.skipTest("TokenLedger.exe 尚未构建，请先运行 scripts/build_rust.ps1")
        self.tmp = tempfile.TemporaryDirectory(prefix="token-ledger-single-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.procs: list[subprocess.Popen] = []
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        for proc in self.procs:
            cleanup_proc(proc)

    def test_single_gui_exe_runs_alone_with_embedded_web_and_local_data(self) -> None:
        self.assertEqual(pe_subsystem(GUI_EXE), 2, "TokenLedger.exe 应为 Windows GUI 子系统（无黑框）")
        if CLI_EXE.exists():
            self.assertEqual(pe_subsystem(CLI_EXE), 3, "ledger-core.exe 应保持控制台子系统")

        # 只复制这一个 exe 到完全空白的目录：没有 web/、scripts/、data/ 或任何 dll
        alone = self.root / "alone"
        alone.mkdir()
        exe = alone / "TokenLedger.exe"
        shutil.copy2(GUI_EXE, exe)
        port = free_port()
        cwd_elsewhere = self.root / "elsewhere"
        cwd_elsewhere.mkdir()

        proc = subprocess.Popen(
            [
                str(exe), "--port", str(port), "--home", str(Path.home()),
                "--no-open", "--no-scan",
            ],
            cwd=str(cwd_elsewhere), env=clean_env(),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
        self.procs.append(proc)

        health = wait_health(port, proc)
        self.assertEqual(health["version"], EXPECTED_VERSION)
        self.assertEqual(health["app"], "token-ledger")

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("GET", "/?widget=1&auto=60#widget")
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", "replace")
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("X-Ledger-Web"), "embedded", "应命中编译期嵌入的页面")
            self.assertIn("Token 计费管理器", body)
            self.assertGreater(len(body), 100_000)
        finally:
            conn.close()

        # 默认数据目录 = exe 同目录 data/，不写到工作目录
        deadline = time.time() + 5
        while time.time() < deadline and not (alone / "data" / "usage.db").exists():
            time.sleep(0.1)
        self.assertTrue((alone / "data" / "usage.db").exists(), "单文件版应在 exe 同目录创建 data/usage.db")
        self.assertFalse((cwd_elsewhere / "data").exists(), "不应把数据写到当前工作目录")
        self.assertEqual(sorted(p.name for p in alone.iterdir()), ["TokenLedger.exe", "data"])

        # 托盘窗口存在；WM_CLOSE 后干净退出并释放端口
        user32 = ctypes.windll.user32
        user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
        user32.FindWindowW.restype = ctypes.c_void_p
        title = f"Token Ledger Tray {port}"
        hwnd = 0
        for _ in range(40):
            hwnd = user32.FindWindowW(TRAY_CLASS, title) or 0
            if hwnd:
                break
            time.sleep(0.1)
        self.assertTrue(hwnd, "单文件 GUI 版未创建托盘窗口")
        user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
        user32.PostMessageW.restype = ctypes.c_int
        self.assertTrue(user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))
        rc = proc.wait(timeout=6)
        self.assertEqual(rc, 0, "WM_CLOSE 后单文件 GUI 版应正常退出")
        self.assertTrue(wait_port_closed(port), "退出后端口应释放")

    def test_package_single_script_outputs_zip_and_hash(self) -> None:
        out_dir = self.root / "dist"
        proc = subprocess.run(
            [
                "powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(PROJECT_DIR / "scripts" / "package_single_exe.ps1"),
                "-OutputDir", str(out_dir),
            ],
            cwd=str(PROJECT_DIR), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=90,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        stage = out_dir / f"TokenLedger-{EXPECTED_VERSION}-single"
        exe = stage / "TokenLedger.exe"
        readme = stage / "使用说明.txt"
        zip_path = out_dir / f"TokenLedger-{EXPECTED_VERSION}-single.zip"
        sums = out_dir / "SHA256SUMS-single.txt"
        for p in (exe, readme, zip_path, sums):
            self.assertTrue(p.is_file(), f"缺少 {p.name}")
        self.assertLess(exe.stat().st_size, 4 * 1024 * 1024, "单文件 exe 应保持轻量（< 4 MiB）")
        text = readme.read_text(encoding="utf-8-sig")
        self.assertIn(f"v{EXPECTED_VERSION}", text)
        self.assertIn("API 标价参考", text)
        self.assertIn("双击 TokenLedger.exe", text)
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            self.assertEqual(len(names), 1, f"单文件 zip 应只含 TokenLedger.exe: {names}")
            self.assertTrue(names[0].lower().endswith("tokenledger.exe"))
        lines = [ln for ln in sums.read_text(encoding="ascii").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].endswith("TokenLedger.exe"))
        self.assertTrue(lines[1].endswith(f"TokenLedger-{EXPECTED_VERSION}-single.zip"))


if __name__ == "__main__":
    unittest.main()