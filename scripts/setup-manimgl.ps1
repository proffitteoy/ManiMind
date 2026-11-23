<# Create an isolated optional ManimGL environment; do not activate it globally. #>
param(
    [string]$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path,
    [string]$Python = "python"
)
$ErrorActionPreference = 'Stop'
$environmentPath = Join-Path $Root 'manimgl_env'
$environmentPython = Join-Path $environmentPath 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $environmentPython)) {
    & $Python -m venv $environmentPath
    if ($LASTEXITCODE -ne 0) { throw 'Failed to create ManimGL environment.' }
}
& $environmentPython -m pip install -e "${Root}[render-gl]"
if ($LASTEXITCODE -ne 0) { throw 'Failed to install ManimGL dependencies.' }
Write-Host "ManimGL ready: $(Join-Path $environmentPath 'Scripts\manimgl.exe')"
Write-Host 'Set MANIMIND_MANIM_BACKEND=manimgl for this session. CE remains the default.'
