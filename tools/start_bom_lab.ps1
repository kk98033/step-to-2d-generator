param(
    [int]$BomPort = 8010,
    [int]$DrawbridgePort = 8004,
    [string]$WorkspaceName = "exp_v4_sandbox"
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ParentDir = Split-Path -Parent $RepoRoot
$SandboxRoot = Join-Path $RepoRoot "web_app\backend\data\$WorkspaceName"
$BomAppDir = Join-Path $RepoRoot "bom_service_app"
$BomLibDir = Join-Path $SandboxRoot "bom_library"
$BomUpDir = Join-Path $SandboxRoot "bom_uploads"
$OutputDir = Join-Path $SandboxRoot "output"

New-Item -ItemType Directory -Force -Path $BomLibDir | Out-Null
New-Item -ItemType Directory -Force -Path $BomUpDir | Out-Null
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null

$PythonCandidates = @()
if (-not [string]::IsNullOrWhiteSpace($env:CAD_PYTHON_EXE)) {
    $PythonCandidates += $env:CAD_PYTHON_EXE
}
$PythonCandidates += (Join-Path $RepoRoot "pyoccenv\python.exe")
$PythonCandidates += (Join-Path $ParentDir "step-to-2d-generator\pyoccenv\python.exe")

$PythonExe = $null
foreach ($cand in $PythonCandidates) {
    if (-not [string]::IsNullOrWhiteSpace($cand) -and (Test-Path $cand)) {
        $PythonExe = (Resolve-Path $cand).Path
        break
    }
}
if (-not $PythonExe) {
    throw "Unable to locate pyoccenv\python.exe."
}

$env:DRAWBRIDGE_URL = "http://127.0.0.1:$DrawbridgePort"
$env:CAD_OUTPUT_DIR = $OutputDir
$env:BOM_LIBRARY_DIR = $BomLibDir
$env:BOM_UPLOADS_DIR = $BomUpDir
$env:PYTHONPATH = "$BomAppDir;$BomAppDir\lib"

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host " DrawBridge BOM Microservice (V5.5 Lab Integration)" -ForegroundColor Cyan
Write-Host " BOM URL        : http://127.0.0.1:$BomPort"
Write-Host " DrawBridge URL : $($env:DRAWBRIDGE_URL)"
Write-Host " BOM Library    : $BomLibDir (index=$(Test-Path (Join-Path $BomLibDir 'index.json')))"
Write-Host " Output Dir     : $OutputDir"
Write-Host "==========================================================" -ForegroundColor Cyan

Push-Location $BomAppDir
try {
    & $PythonExe -m uvicorn app:app --host 127.0.0.1 --port $BomPort --workers 1
} finally {
    Pop-Location
}
