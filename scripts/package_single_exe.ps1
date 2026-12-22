param(
    [string]$OutputDir = ''
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

$root = Split-Path -Parent $PSScriptRoot

function Get-Sha256Hex([string]$path) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $fs = [System.IO.File]::OpenRead($path)
        try { $hashBytes = $sha.ComputeHash($fs) } finally { $fs.Dispose() }
        return ([System.BitConverter]::ToString($hashBytes)).Replace('-', '').ToUpperInvariant()
    } finally {
        $sha.Dispose()
    }
}
if (-not $OutputDir) { $OutputDir = Join-Path $root 'dist' }
$OutputDir = [System.IO.Path]::GetFullPath($OutputDir)

$guiExe = Join-Path $root 'core-rust\target\release\TokenLedger.exe'
$cliExe = Join-Path $root 'core-rust\target\release\ledger-core.exe'
if (-not (Test-Path -LiteralPath $guiExe)) {
    Write-Host '未找到 TokenLedger.exe，请先运行 scripts\build_rust.ps1。' -ForegroundColor Yellow
    exit 1
}
if (-not (Test-Path -LiteralPath $cliExe)) {
    Write-Host '未找到 ledger-core.exe，请先运行 scripts\build_rust.ps1。' -ForegroundColor Yellow
    exit 1
}

$verInfo = & $cliExe version | ConvertFrom-Json
$version = [string]$verInfo.version
if (-not $version) {
    Write-Host '无法读取版本号。' -ForegroundColor Yellow
    exit 1
}

$folderName = "TokenLedger-$version-single"
$stage = Join-Path $OutputDir $folderName
$zipPath = Join-Path $OutputDir ($folderName + '.zip')
$sumPath = Join-Path $OutputDir 'SHA256SUMS-single.txt'

if (-not (Test-Path -LiteralPath $OutputDir)) {
    New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
}
if (Test-Path -LiteralPath $stage) {
    Remove-Item -LiteralPath $stage -Recurse -Force
}
if (Test-Path -LiteralPath $zipPath) {
    Remove-Item -LiteralPath $zipPath -Force
}

New-Item -ItemType Directory -Path $stage -Force | Out-Null
Copy-Item -LiteralPath $guiExe -Destination (Join-Path $stage 'TokenLedger.exe') -Force

$readme = @"
Token Ledger 单文件轻量版 v$version
========================================
一个本地、只读、零联网的 AI 工具 Token 用量与费用参考面板
（已接入 OpenCode / Codex / WorkBuddy / Cherry Studio / Claude Code / Cline 系；TraeWork CN 仅安全探测，不读取加密库）。

一、使用方法
1. 双击 TokenLedger.exe：启动系统托盘，并自动打开桌面小组件。
   - 小组件默认每 60 秒只请求本机缓存接口做局部刷新，不重新扫描磁盘、不联网。
   - 托盘图标：双击打开小组件；右键可「打开小组件 / 打开完整面板 / 刷新本地用量 / 退出」。
2. 再次双击 TokenLedger.exe：若已有实例在运行，会直接唤起它的小组件，不会重复启动。
3. 不需要 web 文件夹、启动脚本、Python 或安装；页面已编译进 exe 内部。

二、数据与隐私
- 首次运行会在 TokenLedger.exe 同目录创建 data\（usage.db 与 config.json）。
  移动 exe 时请把 data\ 一起带走；删除 data\ 即清空本地缓存、设置和手动锚点。
- 只读取本机应用日志/数据库，不写回源应用；不读凭据/API Key/正文；不联网；仅监听 127.0.0.1。
- Claude Code 仅读取 message.usage，Cline 系仅读取 Token/费用白名单数值，不读取对话正文。
- TraeWork CN 只探测文件头；Antigravity 完全不碰。

三、费用口径
- 页面费用均为「API 标价参考（非官方账单）」，不是厂商实际扣款。
- 未定价模型显示为「未定价」，不会当作 0 元。
- 带 free 标记的模型默认计入并标为 FREE，可在设置中手动关闭不计入（关闭后不删除缓存）。
- Codex 官方锚点为手动填写，仅作口径倍数对照，不参与费用计算。

四、可选命令行参数（调试/自动化）
TokenLedger.exe --port 8765 --no-open --no-scan --data-dir PATH --home PATH
"@
$enc = New-Object System.Text.UTF8Encoding($true)
[System.IO.File]::WriteAllText((Join-Path $stage '使用说明.txt'), $readme, $enc)

Compress-Archive -Path (Join-Path $stage 'TokenLedger.exe') -DestinationPath $zipPath -CompressionLevel Optimal
$exeHash = Get-Sha256Hex (Join-Path $stage 'TokenLedger.exe')
$zipHash = Get-Sha256Hex $zipPath
$lines = @(
    "$exeHash  TokenLedger.exe",
    "$zipHash  $($folderName).zip"
) -join "`r`n"
[System.IO.File]::WriteAllText($sumPath, $lines + "`r`n", [System.Text.Encoding]::ASCII)

$exeSize = [math]::Round((Get-Item -LiteralPath (Join-Path $stage 'TokenLedger.exe')).Length / 1MB, 2)
$zipSize = [math]::Round((Get-Item -LiteralPath $zipPath).Length / 1MB, 2)
Write-Host ("单文件 exe: " + (Join-Path $stage 'TokenLedger.exe') + "（" + $exeSize + " MiB）")
Write-Host ("单文件压缩包: " + $zipPath + "（" + $zipSize + " MiB）")
Write-Host ("exe SHA256: " + $exeHash)
Write-Host ("zip SHA256: " + $zipHash)
exit 0