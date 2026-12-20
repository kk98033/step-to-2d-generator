param(
    [int]$Port = 8004,
    [string]$WorkspaceName = "exp_v4_sandbox",
    [string]$ReferenceDxfDir = "",
    [string]$HistDbName = "",
    [switch]$ResetRuntime
)

$ErrorActionPreference = "Stop"

if ($Port -eq 8000) {
    throw "Port 8000 is reserved for the main production sandbox. Use -Port 8004 (or another isolated lab port)."
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ParentDir = Split-Path -Parent $RepoRoot
$SandboxRoot = Join-Path $RepoRoot "web_app\backend\data\$WorkspaceName"

$ModelsDir = Join-Path $SandboxRoot "models"
$OutputDir = Join-Path $SandboxRoot "output"
$IdentityDbPath = Join-Path $SandboxRoot "v4_lab_identity.db"
$IdentityDbUri = $IdentityDbPath.Replace("\", "/")
$PersonalDb = Join-Path $SandboxRoot "v4_personal_memory.db"
if (-not [string]::IsNullOrWhiteSpace($HistDbName)) {
    $HistDb = Join-Path $SandboxRoot $HistDbName
} elseif (Test-Path (Join-Path $SandboxRoot "v5_historical_tolerances.db")) {
    $HistDb = Join-Path $SandboxRoot "v5_historical_tolerances.db"
} else {
    $HistDb = Join-Path $SandboxRoot "v4_historical_tolerances.db"
}
$NotesStats = Join-Path $SandboxRoot "notes_corpus_stats.json"

if ($ResetRuntime) {
    Write-Host "[V4 Lab] Resetting runtime state inside: $SandboxRoot (preserving historical DB and notes stats)" -ForegroundColor Yellow
    foreach ($target in @($ModelsDir, $OutputDir)) {
        if (Test-Path $target) {
            Remove-Item -Recurse -Force $target
        }
    }
    foreach ($dbFile in @($IdentityDbPath, $PersonalDb)) {
        foreach ($suffix in @("", "-wal", "-shm", "-journal")) {
            $p = "$dbFile$suffix"
            if (Test-Path $p) {
                Remove-Item -Force $p
            }
        }
    }
}

New-Item -ItemType Directory -Force -Path $SandboxRoot | Out-Null
New-Item -ItemType Directory -Force -Path $ModelsDir | Out-Null
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null

# Auto-detect pyoccenv interpreter cleanly without hardcoded absolute paths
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
    throw "Unable to locate pyoccenv\python.exe. Set CAD_PYTHON_EXE or place pyoccenv in the worktree or sibling step-to-2d-generator repo."
}

# Strictly isolate all V4 Lab environment variables inside exp_v4_sandbox
$env:CAD_V4_LAB_MODE = "1"
$env:CAD_MODELS_DIR = $ModelsDir
$env:CAD_OUTPUT_DIR = $OutputDir
$env:CAD_DATABASE_URL = "sqlite:///$IdentityDbUri"
$env:CAD_V3_PERSONAL_DB = $PersonalDb
$env:CAD_V3_HISTORICAL_DB = $HistDb
$env:CAD_V4_HISTORICAL_DB = $HistDb
$env:CAD_V4_NOTES_STATS = $NotesStats

# Optional reference DXF directories (strictly via parameter or environment variable)
if (-not [string]::IsNullOrWhiteSpace($ReferenceDxfDir)) {
    $env:CAD_REFERENCE_DXF_DIRS = $ReferenceDxfDir
}
if (-not [string]::IsNullOrWhiteSpace($env:CAD_REFERENCE_DXF_DIRS)) {
    $ValidRefDirs = @()
    foreach ($entry in ($env:CAD_REFERENCE_DXF_DIRS -split ';')) {
        $trimmed = $entry.Trim()
        if ($trimmed -and (Test-Path $trimmed)) {
            $ValidRefDirs += (Resolve-Path $trimmed).Path
        }
    }
    if ($ValidRefDirs.Count -gt 0) {
        if ([string]::IsNullOrWhiteSpace($env:CAD_REFERENCE_DIR)) {
            $env:CAD_REFERENCE_DIR = $ValidRefDirs[0]
        }
        if ([string]::IsNullOrWhiteSpace($env:CAD_TOLERANCE_DXF_DIR)) {
            $env:CAD_TOLERANCE_DXF_DIR = $ValidRefDirs[0]
        }
        if ($ValidRefDirs.Count -gt 1 -and [string]::IsNullOrWhiteSpace($env:CAD_NEW_EXAMPLE_DIR)) {
            $env:CAD_NEW_EXAMPLE_DIR = $ValidRefDirs[1]
        }
    }
}

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host " STEP-to-2D Experimental V4 Lab Sandbox (Isolated)" -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host " URL           : http://127.0.0.1:$Port"
Write-Host " Lab Info API  : http://127.0.0.1:$Port/api/v4/lab-info"
Write-Host " Python Runtime: $PythonExe"
Write-Host " Sandbox Root  : $SandboxRoot"
Write-Host " Models Dir    : $ModelsDir"
Write-Host " Output Dir    : $OutputDir"
Write-Host " Identity DB   : $IdentityDbPath"
Write-Host " Personal DB   : $PersonalDb"
Write-Host " V4 Hist DB    : $HistDb (exists=$(Test-Path $HistDb))"
Write-Host " Notes Stats   : $NotesStats (exists=$(Test-Path $NotesStats))"
if (-not [string]::IsNullOrWhiteSpace($env:CAD_REFERENCE_DXF_DIRS)) {
    Write-Host " Ref DXF Dirs  : $env:CAD_REFERENCE_DXF_DIRS"
}
Write-Host "==========================================================" -ForegroundColor Cyan

Set-Location $RepoRoot
& $PythonExe -m uvicorn web_app.backend.server:app --host 127.0.0.1 --port $Port
