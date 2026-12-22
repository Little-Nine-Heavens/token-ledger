from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .base import AppScanResult


class TraeWorkAdapter:
    """TraeWork CN 安全占位适配器。

    只检测 database.db 是否存在并查看文件头，不读取加密内容、进程内存或密钥，
    也不调用任何在线接口/凭据。加密数据库按 locked（安全未读取）上报，
    不产生任何用量事件，避免误导性或高封号风险的数据采集。
    """

    app = "traework"
    SQLITE_MAGIC = b"SQLite format 3\x00"

    def __init__(self, db_path: str | Path | None = None) -> None:
        env_db = os.environ.get("TRAEWORK_DB")
        env_home = os.environ.get("TRAEWORK_HOME")
        if db_path:
            self.db_path = Path(db_path).expanduser()
        elif env_db:
            self.db_path = Path(env_db).expanduser()
        elif env_home:
            self.db_path = Path(env_home).expanduser() / "ModularData" / "ai-agent" / "database.db"
        else:
            appdata = os.environ.get("APPDATA")
            base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
            self.db_path = base / "TRAE SOLO CN" / "ModularData" / "ai-agent" / "database.db"

    def scan(self, context: dict[str, Any] | None = None) -> AppScanResult:
        source = str(self.db_path)
        if not self.db_path.exists() or not self.db_path.is_file():
            return AppScanResult(
                app=self.app,
                status="not_found",
                detail="未找到 TraeWork CN 本地数据库",
                source_path=source,
                extra={"detected": False},
            )

        try:
            stat = self.db_path.stat()
            with self.db_path.open("rb") as fh:
                header = fh.read(16)
        except OSError as exc:
            return AppScanResult(
                app=self.app,
                status="error",
                detail=f"无法读取 TraeWork CN 数据库文件头：{type(exc).__name__}: {exc}",
                source_path=source,
                extra={"detected": True},
            )

        base_extra: dict[str, Any] = {
            "detected": True,
            "db_size": int(stat.st_size),
            "file_mtime": int(stat.st_mtime),
            "safe_skip": True,
            "attempted_queries": 0,
            "read_process_memory": False,
            "network_requests": 0,
        }

        if not header:
            return AppScanResult(
                app=self.app,
                status="error",
                detail="TraeWork CN 数据库文件为空，无法判断格式；未读取内容",
                source_path=source,
                extra={**base_extra, "header_kind": "empty"},
            )

        if header.startswith(self.SQLITE_MAGIC):
            return AppScanResult(
                app=self.app,
                status="unsupported",
                detail="检测到明文 SQLite 数据库，但当前 TraeWork CN 版本未确认用量表结构；出于安全考虑未读取内容",
                source_path=source,
                extra={**base_extra, "header_kind": "sqlite_plaintext"},
            )

        return AppScanResult(
            app=self.app,
            status="locked",
            detail=(
                "检测到 TraeWork CN 本地数据库为非明文加密格式（SQLCipher / 私有格式）。"
                "为避免封号与安全风险，不读取进程内存、不提取密钥、不破解数据库、不调用在线接口；"
                "因此不统计其 Token，请以官方客户端用量页为准。"
            ),
            source_path=source,
            extra={
                **base_extra,
                "header_kind": "non_sqlite_encrypted",
                "encrypted": True,
                "header_hex": header[:8].hex(),
            },
        )