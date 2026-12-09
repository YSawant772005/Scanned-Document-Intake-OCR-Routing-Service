param(
    [switch]$KeepDockerInfra
)

$ErrorActionPreference = "SilentlyContinue"
$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $ProjectDir

$PidFile = Join-Path $ProjectDir "tmp\lite_pids.json"
if (Test-Path $PidFile) {
    $pids = Get-Content $PidFile -Raw | ConvertFrom-Json
    foreach ($prop in @("api_pid", "cpu_pid", "beat_pid", "ocr_pid")) {
        $procId = $pids.$prop
        if ($procId) {
            # Kill process tree so child Python workers exit cleanly too
            taskkill /PID $procId /T /F *> $null
        }
    }
    Remove-Item $PidFile -Force
}

if (-not $KeepDockerInfra) {
    docker info *> $null
    if ($LASTEXITCODE -eq 0) {
        docker compose -f docker-compose.lite.yml down
    }
}

Write-Host "AP-0086 Terminal Lite processes stopped."
