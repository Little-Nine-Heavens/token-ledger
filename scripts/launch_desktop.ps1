param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$AppArgs
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root

$devExe = Join-Path $root 'core-rust\target\release\ledger-core.exe'
$portableExe = Join-Path $root 'ledger-core.exe'
$exe = if ($env:TOKEN_LEDGER_RUST_CORE -and (Test-Path -LiteralPath $env:TOKEN_LEDGER_RUST_CORE)) {
    $env:TOKEN_LEDGER_RUST_CORE
} elseif (Test-Path -LiteralPath $portableExe) {
    $portableExe
} elseif (Test-Path -LiteralPath $devExe) {
    $devExe
} else {
    $null
}

if (-not $exe) {
    Add-Type -AssemblyName System.Windows.Forms -ErrorAction SilentlyContinue
    [System.Windows.Forms.MessageBox]::Show(
        '未找到 ledger-core.exe。请先运行 scripts\build_rust.ps1，或使用便携版文件夹。',
        'Token Ledger',
        [System.Windows.Forms.MessageBoxButtons]::OK,
        [System.Windows.Forms.MessageBoxIcon]::Warning
    ) | Out-Null
    exit 1
}

$trayArgs = @('tray')
if ($AppArgs -and $AppArgs.Count -gt 0) { $trayArgs += $AppArgs }
Start-Process -FilePath $exe -ArgumentList $trayArgs -WorkingDirectory $root -WindowStyle Hidden
exit 0