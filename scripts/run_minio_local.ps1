<#
.SYNOPSIS
Launch native MinIO server on Windows for AgroScan Server PC Case (2-machine LAN or local dev).

.DESCRIPTION
Starts MinIO without requiring Docker Desktop, loads credentials from .env if present,
waits for /minio/health/live, and initializes the evidence bucket with versioning via
`python -m agroscan.services.minio_storage_service --init-bucket`.

.EXAMPLE
.\scripts\run_minio_local.ps1 -BindAddress 0.0.0.0
#>
param(
    [string]$DataDir = "",
    [string]$BindAddress = "",
    [int]$ApiPort = 9000,
    [int]$ConsolePort = 9001,
    [string]$MinioExe = "",
    [switch]$InitOnly
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$EnvFile = Join-Path $RepoRoot ".env"

function Import-DotEnvSafe {
    param([string]$Path)
    if (-not (Test-Path $Path)) { return }
    Get-Content $Path -Encoding UTF8 | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith("#") -or -not $line.Contains("=")) { return }
        $parts = $line.Split("=", 2)
        $k = $parts[0].Trim()
        $v = $parts[1].Trim().Trim('"').Trim("'")
        if ($k -and -not [Environment]::GetEnvironmentVariable($k)) {
            [Environment]::SetEnvironmentVariable($k, $v, "Process")
        }
    }
}

Import-DotEnvSafe -Path $EnvFile

if (-not $BindAddress) {
    $BindAddress = $env:AGROSCAN_BIND_ADDR
    if (-not $BindAddress) { $BindAddress = "127.0.0.1" }
}
if (-not $DataDir) {
    $DataDir = Join-Path (Split-Path -Parent $RepoRoot) "agroscan_minio_data"
}

$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    $PythonExe = "python"
}

if (-not $InitOnly) {
    if (-not $MinioExe) {
        $cmd = Get-Command "minio.exe" -ErrorAction SilentlyContinue
        if (-not $cmd) { $cmd = Get-Command "minio" -ErrorAction SilentlyContinue }
        if ($cmd) {
            $MinioExe = $cmd.Source
        } else {
            $candidates = @(
                (Join-Path (Split-Path -Parent $RepoRoot) "04_minio_local\minio.exe"),
                (Join-Path $RepoRoot "tools\minio.exe"),
                "C:\minio\minio.exe"
            )
            foreach ($cand in $candidates) {
                if (Test-Path $cand) {
                    $MinioExe = $cand
                    break
                }
            }
        }
    }

    if (-not $MinioExe -or -not (Test-Path $MinioExe)) {
        Write-Host "[ERROR] minio.exe was not found on PATH or in ..\04_minio_local\minio.exe." -ForegroundColor Red
        Write-Host "Download minio.exe from https://dl.min.io/server/minio/release/windows-amd64/minio.exe" -ForegroundColor Yellow
        Write-Host "Or start via Docker Compose: docker compose up -d" -ForegroundColor Yellow
        exit 1
    }

    New-Item -ItemType Directory -Force -Path $DataDir | Out-Null

    if (-not $env:MINIO_ROOT_USER) {
        if ($env:AGROSCAN_MINIO_ACCESS_KEY) {
            $env:MINIO_ROOT_USER = $env:AGROSCAN_MINIO_ACCESS_KEY
        } else {
            $env:MINIO_ROOT_USER = "minioadmin"
        }
    }
    if (-not $env:MINIO_ROOT_PASSWORD) {
        if ($env:AGROSCAN_MINIO_SECRET_KEY) {
            $env:MINIO_ROOT_PASSWORD = $env:AGROSCAN_MINIO_SECRET_KEY
        } else {
            Write-Host "[ERROR] Set AGROSCAN_MINIO_SECRET_KEY or MINIO_ROOT_PASSWORD in .env before starting MinIO." -ForegroundColor Red
            exit 1
        }
    }

    Write-Host "=== AgroScan MinIO Server Startup ===" -ForegroundColor Cyan
    Write-Host "Data Dir     : $DataDir"
    Write-Host "S3 API Bind  : ${BindAddress}:${ApiPort}"
    Write-Host "Console Bind : ${BindAddress}:${ConsolePort}"

    if ($BindAddress -eq "0.0.0.0") {
        $lanIps = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" } |
            Select-Object -ExpandProperty IPAddress
        if ($lanIps) {
            Write-Host "LAN IPv4(s)  : $($lanIps -join ', ')" -ForegroundColor Green
            Write-Host "Workstation Laptop .env -> AGROSCAN_MINIO_ENDPOINT=$($lanIps[0]):${ApiPort}" -ForegroundColor Green
        }
        Write-Host "Firewall tip (Run as Admin if LAN laptop cannot connect):" -ForegroundColor Yellow
        Write-Host "  New-NetFirewallRule -DisplayName 'AgroScan MinIO' -Direction Inbound -Protocol TCP -LocalPort ${ApiPort},${ConsolePort} -Action Allow"
    }

    $argList = @("server", $DataDir, "--address", "${BindAddress}:${ApiPort}", "--console-address", "${BindAddress}:${ConsolePort}")
    $proc = Start-Process -FilePath $MinioExe -ArgumentList $argList -PassThru -WindowStyle Minimized
    Write-Host "Started MinIO PID $($proc.Id). Waiting for health endpoint..."

    $probeHost = if ($BindAddress -eq "0.0.0.0") { "127.0.0.1" } else { $BindAddress }
    $healthUrl = "http://${probeHost}:${ApiPort}/minio/health/live"
    $ready = $false
    for ($i = 0; $i -lt 30; $i++) {
        try {
            $resp = Invoke-WebRequest -Uri $healthUrl -UseBasicParsing -TimeoutSec 2
            if ($resp.StatusCode -eq 200) {
                $ready = $true
                break
            }
        } catch {
            Start-Sleep -Milliseconds 500
        }
    }
    if (-not $ready) {
        Write-Host "[ERROR] MinIO did not become healthy at $healthUrl within 15s." -ForegroundColor Red
        exit 1
    }
    Write-Host "MinIO is healthy at $healthUrl" -ForegroundColor Green
}

Write-Host "Initializing AgroScan bucket & versioning..."
$env:PYTHONPATH = Join-Path $RepoRoot "src"
& $PythonExe -m agroscan.services.minio_storage_service --init-bucket
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}
Write-Host "Bucket ready." -ForegroundColor Green
