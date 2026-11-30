param(
    [string]$Manifest = '',
    [string]$SessionId = '',
    [string]$ReferenceAudio = '',
    [switch]$CheckOnly,
    [switch]$PlanOnly,
    [switch]$RefreshPerformance
)
$ErrorActionPreference = 'Stop'
if (-not $Manifest) {
    Write-Output 'Usage: ./start.ps1 -Manifest configs/<new-project>.local.json -ReferenceAudio <voice.wav> [-CheckOnly | -PlanOnly]'
    Write-Output 'Choose a new project_id and complete the creative brief before starting the next video.'
    return
}
if (-not [IO.Path]::IsPathRooted($Manifest)) { $Manifest = Join-Path $PSScriptRoot $Manifest }
if (-not (Test-Path -LiteralPath $Manifest -PathType Leaf)) { throw 'Project manifest is missing.' }
if (-not $SessionId) { $SessionId = 'session-' + (Get-Date -Format 'yyyyMMdd-HHmmss') }
& (Join-Path $PSScriptRoot 'scripts/start-local-speech.ps1') -Manifest $Manifest -SessionId $SessionId `
    -ReferenceAudio $ReferenceAudio -CheckOnly:$CheckOnly -PlanOnly:$PlanOnly -RefreshPerformance:$RefreshPerformance
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
