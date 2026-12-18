param(
    [int]$Port = 8000,
    [string]$WorkspaceName = "clean_prod_sandbox",
    [switch]$Reset
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$SandboxRoot = Join-Path $RepoRoot "web_app\backend\data\$WorkspaceName"

if ($Reset -and (Test-Path $SandboxRoot)) {
    Write-Host "[Clean Prod] Resetting sandbox folder: $SandboxRoot" -ForegroundColor Yellow
    Remove-Item -Recurse -Force $SandboxRoot
}

$ModelsDir = Join-Path $SandboxRoot "models"
$OutputDir = Join-Path $SandboxRoot "output"
$IdentityDb = (Join-Path $SandboxRoot "forcecon_identity.db").Replace("\", "/")
$PersonalDb = Join-Path $SandboxRoot "v3_personal_memory.db"
$HistDb = Join-Path $RepoRoot "web_app\backend\data\v3_historical_tolerances.db"

New-Item -ItemType Directory -Force -Path $ModelsDir | Out-Null
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null

$env:CAD_MODELS_DIR = $ModelsDir
$env:CAD_OUTPUT_DIR = $OutputDir
$env:CAD_DATABASE_URL = "sqlite:///$IdentityDb"
$env:CAD_V3_PERSONAL_DB = $PersonalDb
if (Test-Path $HistDb) {
    $env:CAD_V3_HISTORICAL_DB = $HistDb
}

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host " FORCECON STEP-to-2D Clean Production Instance (V3 AAG)" -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host " URL          : http://127.0.0.1:$Port"
Write-Host " Admin Page   : http://127.0.0.1:$Port/admin/stress-test"
Write-Host " Default Admin: admin@forcecon.com.tw / ForceconAdmin!2026"
Write-Host " Models Dir   : $ModelsDir (clean)"
Write-Host " Output Dir   : $OutputDir (clean)"
Write-Host " Identity DB  : $IdentityDb (clean)"
Write-Host " V3 Memory DB : $PersonalDb (clean)"
Write-Host " Company DB   : $HistDb (read-only 3,090 drawings)"
Write-Host "==========================================================" -ForegroundColor Cyan

Set-Location $RepoRoot
& "$RepoRoot\pyoccenv\python.exe" -m uvicorn web_app.backend.server:app --host 127.0.0.1 --port $Port
