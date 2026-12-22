param(
    [string]$OutputDir = '',
    [switch]$SkipZip
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

$root = Split-Path -Parent $PSScriptRoot
if (-not $OutputDir) { $OutputDir = Join-Path $root 'dist' }
$OutputDir = [System.IO.Path]::GetFullPath($OutputDir)

function Resolve-Exe {
    if ($env:TOKEN_LEDGER_RUST_CORE -and (Test-Path -LiteralPath $env:TOKEN_LEDGER_RUST_CORE)) {
        return $env:TOKEN_LEDGER_RUST_CORE
    }
    $candidates = @(
        (Join-Path $root 'ledger-core.exe'),
        (Join-Path $root 'core-rust\target\release\ledger-core.exe')
    )
    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath $c) { return $c }
    }
    return $null
}

$exe = Resolve-Exe
if (-not $exe) {
    Write-Host '未找到 ledger-core.exe，请先运行 scripts\build_rust.ps1。' -ForegroundColor Yellow
    exit 1
}

$verInfo = & $exe version | ConvertFrom-Json
if (-not $verInfo.version) {
    Write-Host '无法读取 ledger-core 版本号。' -ForegroundColor Yellow
    exit 1
}
$version = [string]$verInfo.version
$folderName = "TokenLedger-$version-win64"
$stage = Join-Path $OutputDir $folderName
$zipPath = Join-Path $OutputDir ($folderName + '.zip')

if (-not (Test-Path -LiteralPath $OutputDir)) {
    New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
}
if (Test-Path -LiteralPath $stage) {
    Remove-Item -LiteralPath $stage -Recurse -Force
}
if (-not $SkipZip -and (Test-Path -LiteralPath $zipPath)) {
    Remove-Item -LiteralPath $zipPath -Force
}

New-Item -ItemType Directory -Path (Join-Path $stage 'web') -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $stage 'scripts') -Force | Out-Null

Copy-Item -LiteralPath $exe -Destination (Join-Path $stage 'ledger-core.exe') -Force
Copy-Item -LiteralPath (Join-Path $root 'web\index.html') -Destination (Join-Path $stage 'web\index.html') -Force
Copy-Item -LiteralPath (Join-Path $root 'scripts\launch.ps1') -Destination (Join-Path $stage 'scripts\launch.ps1') -Force
Copy-Item -LiteralPath (Join-Path $root 'scripts\launch_desktop.ps1') -Destination (Join-Path $stage 'scripts\launch_desktop.ps1') -Force
Copy-Item -LiteralPath (Join-Path $root '启动.cmd') -Destination (Join-Path $stage '启动.cmd') -Force
Copy-Item -LiteralPath (Join-Path $root '启动-桌面.cmd') -Destination (Join-Path $stage '启动-桌面.cmd') -Force
if (Test-Path -LiteralPath (Join-Path $root 'PRIVACY_AND_SAFETY.md')) {
    Copy-Item -LiteralPath (Join-Path $root 'PRIVACY_AND_SAFETY.md') -Destination (Join-Path $stage 'PRIVACY_AND_SAFETY.md') -Force
}

$readme = @"
Token Ledger 便携版 v$version
========================================
一个本地、只读、零联网的 AI 工具 Token 用量与费用参考面板。

一、启动方式
1. 「启动.cmd」：打开一个本地控制台窗口，运行 Rust 单进程服务（自动只读扫描一次），
   随后用默认浏览器打开 http://127.0.0.1:3210/ 。关闭窗口即停止。
2. 「启动-桌面.cmd」：无黑框后台启动原生系统托盘，并自动打开桌面小组件迷你窗。
   - 托盘图标：双击打开小组件；右键可「打开小组件 / 打开完整面板 / 刷新本地用量 / 退出」。
   - 小组件窗口默认每 60 秒只调用本机缓存接口做局部刷新（不重新扫描磁盘、不联网）。
   - 若需要更轻量，可在小组件底部点「退出极简」进入完整网页面板。

二、数据与隐私
- 本目录 data\ 保存扫描缓存 usage.db 与设置 config.json，首次启动自动创建；删除整个目录即卸载。
- 只读本机 OpenCode / Codex / WorkBuddy / Cherry Studio / Claude Code / Cline 系的本地日志与数据库，不写回源应用。
- Claude Code 仅读取 message.usage，Cline 系仅读取 Token/费用白名单数值，不读取对话正文。
- TraeWork CN 加密数据库仅探测前 16 字节文件头并安全跳过；Antigravity 完全不触碰。
- 不读凭据/API Key/Cookie/对话正文，不装 Hook，不联网，不调用厂商接口，不写注册表。
- 服务只监听 127.0.0.1；页面为本地单文件 HTML，无任何外部 CDN、字体或脚本。

三、费用口径
- 页面费用均为「API 标价参考（非官方账单）」，不是厂商实际扣款。
- 带 free 标记的模型默认计入并标为 FREE，可在设置中手动关闭不计入（关闭后不删除缓存）。
- Codex 若检测到 ChatGPT Plus 等订阅，按官方月费/额度计，不能把参考金额当账单。
- 未定价模型显示为「未定价」，不会当作 0 元。

四、常见问题
- 启动器只需要 Windows 自带的 PowerShell 与 Edge/Chrome（用于显示页面），不需要 Python。
- 小组件浏览器默认自动查找 Edge / Chrome；如需指定，可设置环境变量 TOKEN_LEDGER_BROWSER 为浏览器 exe 路径。
- 如果 3210 端口被占用，服务会自动尝试后面的端口，请以控制台/托盘提示的地址为准。
- 更多细节见本目录 PRIVACY_AND_SAFETY.md 或项目仓库 README。
"@
$enc = New-Object System.Text.UTF8Encoding($true)
[System.IO.File]::WriteAllText((Join-Path $stage '便携版说明.txt'), $readme, $enc)

if (-not $SkipZip) {
    Compress-Archive -Path $stage -DestinationPath $zipPath -CompressionLevel Optimal
    $hash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash
    $sumPath = Join-Path $OutputDir 'SHA256SUMS.txt'
    $line = "$hash  $($folderName).zip"
    [System.IO.File]::WriteAllText($sumPath, $line + "`r`n", [System.Text.Encoding]::ASCII)
}

$exeSize = [math]::Round((Get-Item -LiteralPath (Join-Path $stage 'ledger-core.exe')).Length / 1MB, 2)
Write-Host ("便携目录: " + $stage + "（ledger-core.exe " + $exeSize + " MiB）")
if (-not $SkipZip) {
    $zipSize = [math]::Round((Get-Item -LiteralPath $zipPath).Length / 1MB, 2)
    Write-Host ("便携压缩包: " + $zipPath + "（" + $zipSize + " MiB）")
    Write-Host ("SHA256: " + $hash)
}
exit 0