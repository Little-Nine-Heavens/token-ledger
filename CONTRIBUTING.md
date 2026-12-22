# 贡献指南

感谢愿意改进 Token Ledger！本项目坚持一个底线：**只读本地、零联网、不碰凭据与正文**。

## 本地开发

环境要求：Windows 10/11、Python 3.12+（仅开发 / 回退模式需要）、Rust stable + MSVC Build Tools（需 Windows SDK 的 `rc.exe` 以编译 exe 图标资源）。

```powershell
# 1. 构建 Rust 单进程核心（同时生成 ledger-core.exe 与 TokenLedger.exe）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\build_rust.ps1

# 2. 运行全部单元测试与 Rust↔Python 夹具对账
python -m unittest discover -s tests -p "test_*.py"

# 3. 本地运行
& '.\core-rust\target\release\ledger-core.exe' serve --port 3210 --data-dir .\data --no-browser --no-scan

# 4. 重新生成品牌图标 / 展示资产（需要 Pillow）
python scripts\generate_brand_assets.py

# 5. 打包（单文件与便携版）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\package_single_exe.ps1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\package_portable.ps1
```

## 必须遵守的红线

1. **不联网**：运行时不发起网络请求、不调用任何厂商 API、不查询在线额度。
2. **不写回源应用**：所有日志 / 数据库以只读方式打开，不装 Hook、不改配置、不写注册表。
3. **不读凭据与正文**：不读取 API Key、Cookie、auth 文件、对话标题 / 正文；Cherry Studio 仅按白名单列读取。
4. **高风险应用不碰**：Antigravity 完全不接入；TraeWork CN 仅探测文件存在性与前 16 字节头，不读取加密数据库或进程内存。
5. **页面零外链**：`web/index.html` 必须保持单文件、内联 CSS/JS、资源全部本地，不引用 CDN / 外链字体 / 外部图片。
6. **费用口径**：所有费用标注为「API 标价参考（非官方账单）」，未定价不按 0 元计算。

## 代码结构

| 路径 | 说明 |
|---|---|
| `web/index.html` | 单文件前端（原生 JS + 内联 SVG 图标符号） |
| `core-rust/src/` | Rust 默认实现：扫描、SQLite 缓存、定价、HTTP、托盘 |
| `core-rust/src/adapters/` | 各应用只读适配器 |
| `server/` | Python 回退实现与对账基线 |
| `assets/` | 品牌 ICO / PNG 与各应用独立图标 |
| `scripts/` | 构建、打包、品牌资产生成 |
| `tests/` | 夹具测试、Rust 对账、接口对账、UI 验收 |

## 修改适配器时

- 先写合成夹具测试（`tests/test_core.py`），再同步 Python 与 Rust 两套实现。
- 用 `tests/reconcile_rust.py` 验证逐事件与元数据一致；任何口径变化都必须更新 README。
- 不要凭猜测接入新应用：必须有本地可验证、只读且不违反厂商条款的数据源。

## 提交规范

- 提交信息建议使用 `feat:` / `fix:` / `docs:` / `test:` / `chore:` 前缀。
- 改前端后请重新运行 `tests/ui_acceptance.py` 并更新 `docs/` 截图。
- 涉及版本号时，同步 `server/service.py`、`core-rust/Cargo.toml`、`core-rust/src/catalog.rs`、相关测试与文档。