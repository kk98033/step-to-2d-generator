param(
    [string]$Image = "forcecon-step-to-2d:latest",
    [string]$ExportPath = ""
)

$ErrorActionPreference = "Stop"
$ProjectRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".."))
Get-Command docker -ErrorAction Stop | Out-Null
Push-Location $ProjectRoot
try {
    & docker info --format '{{.ServerVersion}}'
    if ($LASTEXITCODE -ne 0) { throw "Docker engine is unavailable" }
    & docker build --tag $Image --file Dockerfile .
    if ($LASTEXITCODE -ne 0) { throw "Docker build failed" }
    # Private models/databases are mounted separately and never baked into images.
    $Smoke = @'
import importlib.util
from pathlib import Path
import OCC.Core.TopoDS
import ezdxf
import psycopg
import web_app.backend.server
from experimental_lab.tolerance_extraction_audit.TOLERANCE_V1_EXPERIMENT.engine import NativeToleranceEngine
from experimental_lab.tolerance_extraction_audit.DRAWING_CURRENT_FINAL.experimental_main import analyse_step
p = Path('/app/experimental_lab/tolerance_extraction_audit/DRAWING_V2_EXPERIMENT/renderer.py')
spec = importlib.util.spec_from_file_location('docker_v2_smoke', p)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert Path('/app/web_app/frontend/dist/index.html').is_file()
assert not Path('/app/web_app/backend/data/forcecon_identity.db').exists()
print('Docker import and frontend smoke: PASS')
'@
    & docker run --rm --network none --entrypoint python $Image -c $Smoke
    if ($LASTEXITCODE -ne 0) { throw "Image smoke validation failed" }
    & docker image inspect --format '{{.Id}}' $Image
    if ($LASTEXITCODE -ne 0) { throw "Image inspection failed" }
    if ($ExportPath) {
        $ResolvedExport = [System.IO.Path]::GetFullPath($ExportPath)
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $ResolvedExport) | Out-Null
        & docker image save --output $ResolvedExport $Image
        if ($LASTEXITCODE -ne 0) { throw "Image export failed" }
        Get-FileHash -LiteralPath $ResolvedExport -Algorithm SHA256
    }
} finally {
    Pop-Location
}
