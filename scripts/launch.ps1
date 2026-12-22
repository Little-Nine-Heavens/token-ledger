param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$AppArgs
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root

function Test-PythonCandidate {
    param(
        [string]$Exe,
        [string[]]$Prefix = @()
    )
    if ([string]::IsNullOrWhiteSpace($Exe)) { return $false }
    if (-not (Test-Path -LiteralPath $Exe)) { return $false }
    $testArgs = @()
    if ($Prefix -and $Prefix.Count -gt 0) { $testArgs += $Prefix }
    $testArgs += @('-c', 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)')
    try {
        & $Exe @testArgs *> $null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

$serverMode = if ($env:TOKEN_LEDGER_SERVER) { $env:TOKEN_LEDGER_SERVER.Trim().ToLowerInvariant() } else { 'auto' }
$scanCoreMode = if ($env:TOKEN_LEDGER_SCAN_CORE) { $env:TOKEN_LEDGER_SCAN_CORE.Trim().ToLowerInvariant() } else { 'auto' }
$devRustExe = Join-Path $root 'core-rust\target\release\ledger-core.exe'
$portableRustExe = Join-Path $root 'ledger-core.exe'
$rustExe = if ($env:TOKEN_LEDGER_RUST_CORE -and (Test-Path -LiteralPath $env:TOKEN_LEDGER_RUST_CORE)) {
    $env:TOKEN_LEDGER_RUST_CORE
} elseif (Test-Path -LiteralPath $portableRustExe) {
    $portableRustExe
} else {
    $devRustExe
}
$hasRustExe = Test-Path -LiteralPath $rustExe

# 服务器选择：auto 默认优先 Rust 单进程；TOKEN_LEDGER_SCAN_CORE=python 仍兼容为回退 Python 服务。
$useRustServer = $false
if ($serverMode -eq 'rust') {
    if (-not $hasRustExe) {
        Write-Host '未找到 Rust 核心，请先运行 scripts\build_rust.ps1 或设置 TOKEN_LEDGER_RUST_CORE。' -ForegroundColor Yellow
        exit 1
    }
    $useRustServer = $true
} elseif ($serverMode -eq 'python') {
    $useRustServer = $false
} elseif ($serverMode -eq 'auto') {
    if ($scanCoreMode -eq 'python') {
        $useRustServer = $false
    } elseif ($hasRustExe) {
        $useRustServer = $true
    }
} else {
    Write-Host ("未知 TOKEN_LEDGER_SERVER 值：" + $serverMode + '，可选 auto / rust / python。') -ForegroundColor Yellow
    exit 1
}

if ($useRustServer) {
    Write-Host ''
    Write-Host 'Token 计费管理器 · 本地只读启动器'
    Write-Host ("服务与扫描核心: Rust 单进程（" + $rustExe + "）")
    Write-Host '无需 Python，页面与接口仍只监听 127.0.0.1，不联网；按 Ctrl+C 或关闭窗口可停止。'
    Write-Host ''
    $rustArgs = @('serve')
    if ($AppArgs -and $AppArgs.Count -gt 0) { $rustArgs += $AppArgs }
    & $rustExe @rustArgs
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        Write-Host ''
        Write-Host ("服务未能正常启动或已异常退出（退出码 " + $code + "）。") -ForegroundColor Yellow
    }
    exit $code
}

# ----- Python 服务回退（保留作为兼容与对照） -----
$candidates = New-Object System.Collections.Generic.List[string]
if ($env:TOKEN_LEDGER_PYTHON) { $candidates.Add($env:TOKEN_LEDGER_PYTHON) }
$candidates.Add((Join-Path $env:USERPROFILE 'anaconda3\python.exe'))
$candidates.Add((Join-Path $env:USERPROFILE 'miniconda3\python.exe'))
$candidates.Add((Join-Path $env:USERPROFILE 'miniforge3\python.exe'))
$candidates.Add((Join-Path $env:USERPROFILE 'mambaforge\python.exe'))
$pyPrograms = Join-Path $env:LOCALAPPDATA 'Programs\Python'
if (Test-Path -LiteralPath $pyPrograms) {
    Get-ChildItem -LiteralPath $pyPrograms -Directory -Filter 'Python3*' -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending |
        ForEach-Object {
            $exe = Join-Path $_.FullName 'python.exe'
            if (Test-Path -LiteralPath $exe) { $candidates.Add($exe) }
        }
}

$pyExe = $null
$pyPrefix = @()

foreach ($candidate in $candidates) {
    if (Test-PythonCandidate -Exe $candidate) {
        $pyExe = $candidate
        break
    }
}

if (-not $pyExe) {
    $pyCmd = Get-Command 'py.exe' -ErrorAction SilentlyContinue
    if ($pyCmd -and (Test-PythonCandidate -Exe $pyCmd.Source -Prefix @('-3'))) {
        $pyExe = $pyCmd.Source
        $pyPrefix = @('-3')
    }
}

if (-not $pyExe) {
    $pythonCmd = Get-Command 'python.exe' -ErrorAction SilentlyContinue
    if ($pythonCmd -and ($pythonCmd.Source -notmatch 'WindowsApps') -and (Test-PythonCandidate -Exe $pythonCmd.Source)) {
        $pyExe = $pythonCmd.Source
    }
}

if (-not $pyExe) {
    Write-Host ''
    Write-Host '未找到 Rust 核心与可用的 Python 3.10+。' -ForegroundColor Yellow
    Write-Host '推荐运行 scripts\build_rust.ps1 构建 Rust 单进程版；或安装 Python 3.10+ / 设置 TOKEN_LEDGER_PYTHON 后重试。'
    Write-Host ''
    exit 1
}

$useRustScanner = $false
if ($scanCoreMode -eq 'python') {
    Remove-Item Env:TOKEN_LEDGER_RUST_CORE -ErrorAction SilentlyContinue
} elseif ($scanCoreMode -eq 'rust' -or $scanCoreMode -eq 'auto') {
    if ($env:TOKEN_LEDGER_RUST_CORE -and (Test-Path -LiteralPath $env:TOKEN_LEDGER_RUST_CORE)) {
        $useRustScanner = $true
    } elseif ($hasRustExe) {
        $env:TOKEN_LEDGER_RUST_CORE = $rustExe
        $useRustScanner = $true
    }
}
if ($scanCoreMode -eq 'rust' -and -not $useRustScanner) {
    Write-Host '未找到 Rust 扫描核心，请先运行 scripts\build_rust.ps1 或设置 TOKEN_LEDGER_RUST_CORE。' -ForegroundColor Yellow
    exit 1
}
$scanCoreLabel = if ($useRustScanner) { 'Rust 扫描核心（HTTP/页面由 Python 提供）' } else { 'Python 扫描核心' }

Write-Host ''
Write-Host 'Token 计费管理器 · 本地只读启动器（Python 回退模式）'
Write-Host ("Python: " + $pyExe + $(if ($pyPrefix.Count -gt 0) { ' ' + ($pyPrefix -join ' ') } else { '' }))
Write-Host ("扫描核心: " + $scanCoreLabel)
Write-Host '正在启动本地服务（只监听 127.0.0.1，不联网；按 Ctrl+C 或关闭窗口可停止）...'
Write-Host ''

$launchArgs = @()
if ($pyPrefix.Count -gt 0) { $launchArgs += $pyPrefix }
$launchArgs += (Join-Path $root 'server\app.py')
if ($AppArgs -and $AppArgs.Count -gt 0) { $launchArgs += $AppArgs }

& $pyExe @launchArgs
$code = $LASTEXITCODE
if ($code -ne 0) {
    Write-Host ''
    Write-Host ("服务未能正常启动或已异常退出（退出码 " + $code + "）。") -ForegroundColor Yellow
}
exit $code