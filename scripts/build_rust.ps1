$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

$root = Split-Path -Parent $PSScriptRoot
$crateDir = Join-Path $root 'core-rust'

function Resolve-Cargo {
    $cmd = Get-Command 'cargo.exe' -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $rustupHome = if ($env:RUSTUP_HOME) { $env:RUSTUP_HOME } else { Join-Path $env:USERPROFILE '.rustup' }
    $toolchains = Join-Path $rustupHome 'toolchains'
    if (Test-Path -LiteralPath $toolchains) {
        $candidates = Get-ChildItem -LiteralPath $toolchains -Directory -ErrorAction SilentlyContinue |
            ForEach-Object { Join-Path $_.FullName 'bin\cargo.exe' } |
            Where-Object { Test-Path -LiteralPath $_ }
        if ($candidates) { return ($candidates | Select-Object -Last 1) }
    }
    return $null
}

$cargo = Resolve-Cargo
if (-not $cargo) {
    Write-Host '未找到 cargo.exe。请先安装 Rust 工具链（rustup / MSVC Build Tools），或设置 RUSTUP_HOME。' -ForegroundColor Yellow
    exit 1
}

$toolbin = Split-Path -Parent $cargo
if (-not $env:RUSTUP_HOME) { $env:RUSTUP_HOME = Join-Path $env:USERPROFILE '.rustup' }
if (-not $env:CARGO_HOME) { $env:CARGO_HOME = Join-Path $env:USERPROFILE '.cargo' }
$env:Path = "$toolbin;$env:Path"

Write-Host ("使用 Cargo: " + $cargo)
Push-Location -LiteralPath $crateDir
try {
    & $cargo build --release
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    $exe = Join-Path $crateDir 'target\release\ledger-core.exe'
    $info = Get-Item -LiteralPath $exe
    Write-Host ("构建完成: " + $exe + " (" + [math]::Round($info.Length / 1MB, 2) + " MiB)")
    $guiExe = Join-Path $crateDir 'target\release\TokenLedger.exe'
    if (Test-Path -LiteralPath $guiExe) {
        $guiInfo = Get-Item -LiteralPath $guiExe
        Write-Host ("单文件 GUI 版: " + $guiExe + " (" + [math]::Round($guiInfo.Length / 1MB, 2) + " MiB)")
    }
    & $exe version
    exit 0
} finally {
    Pop-Location
}