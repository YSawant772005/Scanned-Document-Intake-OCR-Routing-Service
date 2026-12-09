param(
    [switch]$SkipDockerInfra,
    [int]$Port = 8088
)

$ErrorActionPreference = "Stop"
$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $ProjectDir

$VenvPy = Join-Path $ProjectDir ".venv\Scripts\python.exe"
$VenvUvicorn = Join-Path $ProjectDir ".venv\Scripts\uvicorn.exe"
$VenvCelery = Join-Path $ProjectDir ".venv\Scripts\celery.exe"
$VenvAlembic = Join-Path $ProjectDir ".venv\Scripts\alembic.exe"

if (-not (Test-Path $VenvPy)) {
    throw "Virtualenv not found at $VenvPy. Create .venv and install requirements.txt first."
}

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
}

New-Item -ItemType Directory -Force -Path (Join-Path $ProjectDir "tmp") | Out-Null

# Stop any prior lite processes if left over
$StopScript = Join-Path $PSScriptRoot "stop_terminal_lite.ps1"
if (Test-Path (Join-Path $ProjectDir "tmp\lite_pids.json")) {
    & $StopScript -KeepDockerInfra
}

function Test-DockerReady {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    docker info *> $null
    $ok = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $prev
    return $ok
}

if (-not $SkipDockerInfra) {
    if (-not (Test-DockerReady)) {
        Write-Host "Starting Docker Desktop for lightweight infra (Postgres, PgBouncer, Redis, MinIO)..."
        docker desktop start
        for ($i = 0; $i -lt 45; $i++) {
            if (Test-DockerReady) { break }
            Start-Sleep -Seconds 2
        }
        if (-not (Test-DockerReady)) {
            throw "Docker engine did not become ready in time."
        }
    }
    Write-Host "Starting docker-compose.lite.yml (4 lightweight data containers)..."
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    docker compose -f docker-compose.lite.yml up -d
    $composeExit = $LASTEXITCODE
    $ErrorActionPreference = $prev
    if ($composeExit -ne 0) { throw "docker compose -f docker-compose.lite.yml up -d failed" }

    # Fast TCP port check (avoids slow ICMP checks in Test-NetConnection)
    foreach ($p in @(15432, 16432, 6379, 9000)) {
        $ok = $false
        for ($i = 0; $i -lt 30; $i++) {
            try {
                $client = New-Object System.Net.Sockets.TcpClient
                $iar = $client.BeginConnect("127.0.0.1", $p, $null, $null)
                if ($iar.AsyncWaitHandle.WaitOne(300, $false)) {
                    $client.EndConnect($iar)
                    $client.Close()
                    $ok = $true
                    break
                }
                $client.Close()
            } catch {}
            Start-Sleep -Milliseconds 500
        }
        if (-not $ok) { throw "Port $p did not become ready in time." }
    }
}

# Export host-local endpoints for native terminal processes
$env:APP_ENV = "development"
$env:PYTHONPATH = $ProjectDir
$env:API_REPLICA_COUNT = "1"
$env:INTERNAL_API_BASE_URL = "http://127.0.0.1:$Port"
$env:DATABASE_URL = "postgresql+asyncpg://app_user:app_password@127.0.0.1:16432/ap0086"
$env:DATABASE_SYNC_URL = "postgresql+psycopg://app_user:app_password@127.0.0.1:16432/ap0086"
$env:DATABASE_DIRECT_URL = "postgresql+psycopg://app_user:app_password@127.0.0.1:15432/ap0086"
$env:REDIS_URL = "redis://app_user:app_redis_pass@127.0.0.1:6379/0"
$env:CELERY_BROKER_URL = "redis://app_user:app_redis_pass@127.0.0.1:6379/0"
$env:CELERY_RESULT_BACKEND = "redis://app_user:app_redis_pass@127.0.0.1:6379/1"
$env:STORAGE_BACKEND = "s3"
$env:S3_ENDPOINT_URL = "http://127.0.0.1:9000"
$env:S3_PUBLIC_ENDPOINT_URL = ""
$env:S3_ACCESS_KEY = "minioadmin"
$env:S3_SECRET_KEY = "minioadmin"
$env:S3_BUCKET = "ap0086-docs"
$env:S3_USE_SSL = "false"

Write-Host "Ensuring S3 bucket & running Alembic migrations..."
& $VenvPy -c "from app.core.config import get_settings; from app.storage import get_storage_backend; get_storage_backend(get_settings()).ensure_bucket()"
if ($LASTEXITCODE -ne 0) { throw "ensure_bucket failed" }
& $VenvAlembic upgrade head
if ($LASTEXITCODE -ne 0) { throw "alembic upgrade head failed" }

# 1. Start FastAPI API + 3D Workbench natively
$apiOut = Join-Path $ProjectDir "tmp\lite_api.out.log"
$apiErr = Join-Path $ProjectDir "tmp\lite_api.err.log"
$apiProc = Start-Process -FilePath $VenvUvicorn `
    -ArgumentList @("app.main:app", "--host", "127.0.0.1", "--port", "$Port") `
    -WorkingDirectory $ProjectDir `
    -RedirectStandardOutput $apiOut `
    -RedirectStandardError $apiErr `
    -WindowStyle Hidden -PassThru

# 2. Start Trusted CPU + Maintenance worker natively (--pool=threads for Windows; beat runs separately)
$env:CELERY_WORKER_ROLE = "all"
$env:WORKER_INCLUDE_MODULES = "app.workers.tasks_inspect,app.workers.tasks_cpu,app.workers.tasks_persist,app.workers.tasks_maintenance"
$cpuOut = Join-Path $ProjectDir "tmp\lite_cpu.out.log"
$cpuErr = Join-Path $ProjectDir "tmp\lite_cpu.err.log"
$cpuProc = Start-Process -FilePath $VenvCelery `
    -ArgumentList @("-A", "app.workers.celery_app", "worker", "--pool=threads", "-c", "2", "-Q", "q.inspect,q.cpu,q.persist,q.maintenance", "--loglevel=INFO") `
    -WorkingDirectory $ProjectDir `
    -RedirectStandardOutput $cpuOut `
    -RedirectStandardError $cpuErr `
    -WindowStyle Hidden -PassThru

# 2b. Start Celery Beat scheduler natively (Windows requires separate beat process)
$beatOut = Join-Path $ProjectDir "tmp\lite_beat.out.log"
$beatErr = Join-Path $ProjectDir "tmp\lite_beat.err.log"
$beatDb = Join-Path $ProjectDir "tmp\celerybeat-schedule"
$beatProc = Start-Process -FilePath $VenvCelery `
    -ArgumentList @("-A", "app.workers.celery_app", "beat", "-s", $beatDb, "--loglevel=INFO") `
    -WorkingDirectory $ProjectDir `
    -RedirectStandardOutput $beatOut `
    -RedirectStandardError $beatErr `
    -WindowStyle Hidden -PassThru

# 3. Start Isolated OCR Worker natively (Rule 3 & Rule 4: zero DB/S3 credentials!)
$ocrScript = @"
`$env:CELERY_WORKER_ROLE='gpu'
`$env:WORKER_INCLUDE_MODULES='app.workers.tasks_gpu'
`$env:OCR_PROVIDER='rapidocr'
`$env:OCR_USE_GPU='false'
`$env:DATABASE_URL=''
`$env:DATABASE_SYNC_URL=''
`$env:DATABASE_DIRECT_URL=''
`$env:S3_ACCESS_KEY=''
`$env:S3_SECRET_KEY=''
`$env:REDIS_URL='redis://gpu_worker:gpu_redis_pass@127.0.0.1:6379/0'
`$env:CELERY_BROKER_URL='redis://gpu_worker:gpu_redis_pass@127.0.0.1:6379/0'
`$env:CELERY_RESULT_BACKEND='redis://gpu_worker:gpu_redis_pass@127.0.0.1:6379/1'
& '$VenvCelery' -A app.workers.celery_app worker --pool=threads -c 1 -Q q.gpu_ocr --loglevel=INFO
"@
$ocrRunner = Join-Path $ProjectDir "tmp\run_ocr_lite.ps1"
$ocrScript | Set-Content -Path $ocrRunner -Encoding UTF8
$ocrOut = Join-Path $ProjectDir "tmp\lite_ocr.out.log"
$ocrErr = Join-Path $ProjectDir "tmp\lite_ocr.err.log"
$ocrProc = Start-Process -FilePath "powershell.exe" `
    -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $ocrRunner) `
    -WorkingDirectory $ProjectDir `
    -RedirectStandardOutput $ocrOut `
    -RedirectStandardError $ocrErr `
    -WindowStyle Hidden -PassThru

@{
    api_pid = $apiProc.Id
    cpu_pid = $cpuProc.Id
    beat_pid = $beatProc.Id
    ocr_pid = $ocrProc.Id
    port = $Port
} | ConvertTo-Json | Set-Content -Path (Join-Path $ProjectDir "tmp\lite_pids.json") -Encoding UTF8

# Wait for API /api/v1/ready
$readyOk = $false
for ($i = 0; $i -lt 30; $i++) {
    try {
        $r = Invoke-RestMethod "http://127.0.0.1:$Port/api/v1/ready" -TimeoutSec 2
        if ($r.status -eq "ready") { $readyOk = $true; break }
    } catch {}
    Start-Sleep -Seconds 1
}

if (-not $readyOk) {
    Write-Warning "API did not report ready within 30s. Check tmp\lite_api.err.log."
    exit 1
}

Write-Host ""
Write-Host "AP-0086 Terminal Lite Mode is READY!" -ForegroundColor Green
Write-Host "  3D Testing Workbench : http://127.0.0.1:$Port/workbench"
Write-Host "  Swagger OpenAPI UI   : http://127.0.0.1:$Port/docs"
Write-Host "  Bearer Token         : dev-token-ap0086"
Write-Host "  Logs                 : tmp\lite_api.*.log, tmp\lite_cpu.*.log, tmp\lite_ocr.*.log"
Write-Host "  Stop Command         : .\scripts\stop_terminal_lite.ps1"
